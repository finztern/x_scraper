#!/usr/bin/env python3
"""x_scraper Modules 1+2: community collector (communityTimelineQuery) with cursor pagination, multi-account
workers and a hot/cold/deep-cold scheduler -> COLLECTOR_URL /store_items."""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
import time
from collections import Counter, OrderedDict
from dataclasses import dataclass

from src.account_manager import AccountManager, AccountState, GapInfo
from src.client import (
    ProxyConnectionError,
    RateLimitInfo,
    XApiError,
    XAuthConfigError,
    XClient,
    XClientError,
    XHttpError,
    XNetworkError,
)
from src.collectors.community import TimelineShapeError, parse_timeline
from src.config import Settings, load_app_config, load_settings
from src.mapper import Mapper
from src.metrics import Metrics
from src.models import AppConfig, CommunityTarget
from src.proxy_sandbox import SandboxState, prepare_sandbox, probe_ports
from src.replay import load_har_community_responses
from src.scheduler import CommunityScheduler
from src.sender import Sender
from src.subscription import SubscriptionError, sync_nodes_file
from src.url_dedup import UrlDedup
from src.utils import mask_url, safe_error

log = logging.getLogger("x_scraper")


class SeenCache:
    """In-memory dedup of external ids (reserve before send, release if the send failed), bounded by size and TTL.
    The TTL must exceed filters.max_age_seconds: an expired id is then too old to be sent again anyway."""

    def __init__(self, maxsize: int = 500_000, ttl: float = 90_000.0, clock=time.monotonic):
        self._items: OrderedDict[str, float] = OrderedDict()  # id -> first seen; insertion order = age order
        self._maxsize = maxsize
        self._ttl = ttl
        self._clock = clock

    def __len__(self) -> int:
        return len(self._items)

    def reserve(self, ids: list[str]) -> list[str]:
        now = self._clock()
        while self._items and now - next(iter(self._items.values())) > self._ttl:
            self._items.popitem(last=False)
        fresh = []
        for i in ids:
            if i not in self._items:
                self._items[i] = now
                fresh.append(i)
        while len(self._items) > self._maxsize:
            self._items.popitem(last=False)
        return fresh

    def release(self, ids: list[str]) -> None:
        for i in ids:
            self._items.pop(i, None)


async def sleep_or_stop(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass


def setup_logging(level: str) -> None:
    logging.basicConfig(level=getattr(logging, level, logging.INFO), format="%(asctime)s %(levelname)s %(name)s: %(message)s")


# --------------------------------------------------------------------- sandbox


async def start_sandbox(settings: Settings) -> SandboxState:
    """Subscription -> nodes.txt -> sing-box config + ports. Fails fast if nothing usable."""
    await asyncio.to_thread(
        sync_nodes_file,
        settings.vpn_subscription_url,
        settings.nodes_file,
        30,
        settings.vpn_subscription_user_agent,
    )
    state = await asyncio.to_thread(
        prepare_sandbox, settings.nodes_file, settings.singbox_config, settings.node_ports_file, settings.proxy_base_port
    )
    alive = await probe_ports([state.ports[t] for t in state.active_tags()])
    log.info("sing-box sandbox: %d nodes, %d local socks ports listening", len(state.nodes), len(alive))
    if not alive:
        raise RuntimeError(
            f"no local socks listeners on {settings.proxy_base_port}+ — start sing-box first: "
            f"sing-box run -c {settings.singbox_config} (or set SINGBOX_ENABLED=false and put proxy into accounts.json)"
        )
    return state


async def subscription_refresh_loop(settings: Settings, stop: asyncio.Event) -> None:
    while not stop.is_set():
        await sleep_or_stop(stop, settings.vpn_subscription_refresh_sec)
        if stop.is_set():
            return
        try:
            await asyncio.to_thread(
                sync_nodes_file, settings.vpn_subscription_url, settings.nodes_file, 30, settings.vpn_subscription_user_agent
            )
            state = await asyncio.to_thread(
                prepare_sandbox, settings.nodes_file, settings.singbox_config, settings.node_ports_file, settings.proxy_base_port
            )
            if state.config_changed:
                log.warning("node list changed: %s regenerated — restart sing-box to apply (existing account bindings stay valid)",
                            settings.singbox_config)
        except (SubscriptionError, RuntimeError, OSError) as exc:
            log.warning("subscription refresh failed: %s", safe_error(exc, settings.vpn_subscription_url))


# ------------------------------------------------------------------ collector


@dataclass
class PageStats:
    cursor: str | None
    fetched: int
    kept: int
    new: int
    send_ok: bool = True
    dup: int = 0


class Runner:
    def __init__(self, settings: Settings, config: AppConfig, manager: AccountManager, stop: asyncio.Event):
        self.settings = settings
        self.config = config
        self.manager = manager
        self.stop = stop
        self.client = XClient(settings)
        self.sender = Sender(settings)
        self.mapper = Mapper(config.filters)
        self.seen = SeenCache(settings.seen_max_size, ttl=config.filters.max_age_seconds + 3600)
        self.metrics = Metrics()
        self.url_dedup = UrlDedup(settings, self.metrics)
        self.scheduler = CommunityScheduler(
            config.enabled_communities(),
            hot_sec=settings.community_interval_hot_sec,
            cold_sec=settings.community_interval_cold_sec,
            jitter=settings.community_interval_jitter,
            deep_cold_sec=settings.community_interval_deep_cold_sec,
            deep_cold_after=settings.community_deep_cold_after,
        )

    # ------------------------------------------------------------------ page

    async def process_page(self, state: AccountState | None, community: CommunityTarget, data: dict, http: int | str,
                           remaining: int | None, ignore_age: bool = False, page: int = 1, max_pages: int = 1,
                           info: GapInfo | None = None) -> PageStats:
        """parse -> map -> local dedup -> network URL-dedup -> send. Returns page stats incl. the bottom cursor."""
        parsed = parse_timeline(data, community.id)
        items: list[dict] = []
        drops: Counter[str] = Counter()
        for raw in parsed.tweets:
            item, reason = self.mapper.map(raw, ignore_age=ignore_age)
            if item is None:
                drops[reason or "?"] += 1
            else:
                items.append(item)
        fresh_ids = set(self.seen.reserve([i["external_id"] for i in items]))
        new_items = [i for i in items if i["external_id"] in fresh_ids]
        if len(items) > len(new_items):
            drops["dup"] += len(items) - len(new_items)
        dup_urls = await self.url_dedup.find_duplicates([i["url"] for i in new_items])
        url_dups = sum(i["url"] in dup_urls for i in new_items)
        to_send = new_items
        if self.url_dedup.mode == "enforce" and url_dups:
            # dropped ids stay reserved in SeenCache: the network already has them
            to_send = [i for i in new_items if i["url"] not in dup_urls]
            drops["url_dedup"] += url_dups
        self.metrics.drops(drops)
        self.metrics.items_new(len(to_send), community.name or community.id)
        result = await self.sender.send(to_send, label=f"community_{community.id}")
        if to_send and not result.ok:
            self.seen.release([i["external_id"] for i in to_send])
            self.metrics.sent_fail += 1
        elif to_send:
            self.metrics.sent_ok += 1
            self.metrics.items_sent(len(to_send))
        target = result.path if result.path else result.status
        if info is not None:
            tail = " " + info.fmt()  # rl_remaining gap next_in queue_ready
        else:
            tail = f" rl_remaining={remaining}" if remaining is not None else ""
        if self.url_dedup.mode != "off":
            tail = f" url_dup={url_dups}" + tail
        log.info(
            "acc=%s community=%s page=%d/%d cursor=%s fetched=%d kept=%d new=%d sent=%d http=%s collector=%s%s dropped=%s",
            state.id if state else "replay", community.id, page, max_pages, "yes" if parsed.cursor_bottom else "no",
            len(parsed.tweets), len(items), len(new_items), len(to_send) if result.ok else 0, http,
            target if to_send else "-", tail, dict(drops) or "-",
        )
        return PageStats(cursor=parsed.cursor_bottom, fetched=len(parsed.tweets), kept=len(items), new=len(new_items),
                         send_ok=result.ok, dup=len(items) - len(new_items))

    async def fetch_page(self, state: AccountState, community: CommunityTarget, cursor: str | None, page: int,
                         max_pages: int) -> tuple[PageStats | None, str]:
        """One page = one request = one lease. The account is ALWAYS given back before this returns (mark_ok /
        mark_fail / release), so it goes to the back of the fair queue after every request.
        Returns (stats, kind): "ok", "account" (account/network problem) or "shape" (unexpected response shape)."""
        try:
            res = await self.client.fetch_community_timeline(
                state.account, community.id, cursor=cursor, count=self.config.polling.page_size
            )
        except XHttpError as exc:
            self.metrics.http[str(exc.status)] += 1
            self.metrics.fetch_fail += 1
            self._handle_http_error(state, community, exc)
            return None, "account"
        except XApiError as exc:
            self.metrics.fetch_fail += 1
            kind = "rate_limit" if exc.rate_limited else "soft"
            self.manager.mark_fail(state, f"api error: {exc}", kind=kind, rl=exc.rate_limit, fatal=exc.fatal_for_account)
            log.error("acc=%s community=%s api error: %s", state.id, community.id, exc)
            return None, "account"
        except XAuthConfigError as exc:
            self.metrics.fetch_fail += 1
            self.manager.mark_fail(state, str(exc), kind="auth", fatal=True)
            return None, "account"
        except ProxyConnectionError as exc:
            self.metrics.fetch_fail += 1
            self.metrics.http["proxy"] += 1
            self.manager.mark_fail(state, str(exc))
            log.error("acc=%s community=%s %s", state.id, community.id, exc)
            await self.manager.on_dead_node(state)
            return None, "account"
        except XNetworkError as exc:
            self.metrics.fetch_fail += 1
            self.metrics.http["network"] += 1
            self.manager.mark_fail(state, f"network: {exc}")  # soft: counts towards MAX_FAILS_BEFORE_DISABLE only
            log.error("acc=%s community=%s network error: %s", state.id, community.id, exc)
            return None, "account"

        self.metrics.http[str(res.status)] += 1
        # lease goes back right after the response (before parse/send): rl headers -> gap -> back of the queue
        info = self.manager.mark_ok(state, res.rate_limit or RateLimitInfo(remaining=res.rate_limit_remaining))
        try:
            stats = await self.process_page(state, community, res.data, res.status, res.rate_limit_remaining,
                                            page=page, max_pages=max_pages, info=info)
        except TimelineShapeError as exc:
            self.metrics.fetch_fail += 1
            log.error("acc=%s community=%s unexpected response shape: %s", state.id, community.id, exc)
            return None, "shape"
        self.metrics.fetch_ok += 1
        return stats, "ok"

    def _handle_http_error(self, state: AccountState, community: CommunityTarget, exc: XHttpError) -> None:
        log.error("acc=%s community=%s http=%s body=%s", state.id, community.id, exc.status, exc.body[:160].replace("\n", " "))
        if exc.status == 429 or any(c == 88 for c in exc.error_codes):
            self.manager.mark_fail(state, "HTTP 429 rate limited", kind="rate_limit", rl=exc.rate_limit)
        elif exc.status in (401, 403):
            self.manager.mark_fail(state, f"HTTP {exc.status}", kind="auth", rl=exc.rate_limit, fatal=exc.fatal_for_account)
        else:
            self.manager.mark_fail(state, f"HTTP {exc.status}", kind="soft", rl=exc.rate_limit, fatal=exc.fatal_for_account)

    # ----------------------------------------------------------------- visit

    async def visit(self, state: AccountState, community: CommunityTarget) -> int:
        """One community visit: page 1 (cursor=null) with the leased `state`, then up to COMMUNITY_MAX_PAGES by the
        bottom cursor while pages bring new items. Every page is its own request and its own lease: after a page the
        account goes to the back of the fair queue and the next page takes the next ready account
        (PAGE_STICKY_ACCOUNT=true: the next page waits for the same account instead, still honouring the gap).
        Always gives the community back. Returns the number of new items."""
        max_pages = self.settings.community_max_pages
        cursor: str | None = None
        total_new = 0
        total_dup = 0
        pages_ok = 0
        kind = "ok"
        current: AccountState | None = state
        last_id = state.id
        for page in range(1, max_pages + 1):
            if current is None:
                prefer = last_id if self.settings.page_sticky_account else None
                current = await self.manager.acquire(self.stop, prefer=prefer)
                if current is None:  # stop requested / no enabled accounts left
                    break
            last_id = current.id
            stats, kind = await self.fetch_page(current, community, cursor, page, max_pages)
            current = None  # lease already given back inside fetch_page
            if stats is None:
                break
            pages_ok += 1
            total_new += stats.new
            total_dup += stats.dup
            if stats.new == 0 and self.settings.community_early_stop:
                if page < max_pages and stats.cursor:
                    log.info("community=%s early stop after page %d/%d: no new items", community.id, page, max_pages)
                break
            if not stats.cursor or page >= max_pages or self.stop.is_set():
                break
            cursor = stats.cursor
            await sleep_or_stop(self.stop, self.settings.community_page_delay_sec)
            if self.stop.is_set():
                break
        if kind == "account" and pages_ok == 0:
            # the account failed, not the community: give it back as due soon, keep its hot/cold state
            self.scheduler.retry_soon(community.id, self.settings.community_retry_sec)
        else:
            delay = self.scheduler.report(community.id, total_new)
            log.info("community=%s visit done: pages=%d new=%d dup=%d next in %.0fs (%s)", community.id, pages_ok,
                     total_new, total_dup, delay, self.scheduler.tier(community.id))
        return total_new

    async def worker(self, idx: int) -> None:
        while not self.stop.is_set():
            if self.manager.usable_count() == 0:
                log.critical("no enabled accounts left — stopping")
                self.stop.set()
                return
            community = self.scheduler.acquire_next()
            if community is None:  # nothing due: wait for the nearest due time
                wait = self.scheduler.seconds_until_due()
                await sleep_or_stop(self.stop, 0.5 if wait is None else min(max(wait, 0.1), 1.0))
                continue
            # the community is due, but the account gap is an extra brake: wait for a ready account (fair queue + lock)
            state = await self.manager.acquire(self.stop)
            if state is None:
                self.scheduler.retry_soon(community.id, 0.0)
                continue  # stop requested, or no accounts left (checked at the top of the loop)
            try:
                await self.visit(state, community)
            except Exception:  # a bug must not kill the worker or leave leases behind
                log.exception("worker %d: visit of community %s crashed", idx, community.id)
                if state.in_use:
                    self.manager.release(state)
                self.scheduler.retry_soon(community.id, self.settings.community_retry_sec)

    async def metrics_loop(self) -> None:
        while not self.stop.is_set():
            await sleep_or_stop(self.stop, self.settings.metrics_interval_sec)
            if self.stop.is_set():
                return
            enabled, total = self.manager.stats()
            log.info(self.metrics.format(self.settings.target_items_per_sec, enabled, total))
            if self.url_dedup.mode != "off":
                log.info(self.metrics.url_dedup_line(self.url_dedup.mode))
            log.info(self.manager.metrics_line())
            c = self.scheduler.counts()
            log.info("communities: total=%d due=%d in_flight=%d hot=%d cold=%d deep=%d unvisited=%d seen_ids=%d",
                     c["total"], c["due"], c["in_flight"], c["hot"], c["cold"], c["deep"], c["new"], len(self.seen))

    def reload_communities(self) -> None:
        """Re-read the communities from config.yaml; a broken or empty file keeps the current list."""
        try:
            config = load_app_config(self.settings.config_file)
        except Exception as exc:  # half-saved file, YAML / validation error
            log.warning("config reload failed, keeping the current list: %s", exc)
            return
        enabled = config.enabled_communities()
        if not enabled:
            log.warning("config reload: no enabled communities, keeping the current list")
            return
        added, removed = self.scheduler.update(enabled)
        self.config.communities = config.communities
        if added or removed:
            log.info("config reloaded: +%d -%d communities, total=%d", added, removed, len(self.scheduler))

    async def reload_loop(self) -> None:
        while not self.stop.is_set():
            await sleep_or_stop(self.stop, self.settings.config_reload_sec)
            if not self.stop.is_set():
                self.reload_communities()

    async def run(self, extra: list[asyncio.Task]) -> None:
        usable = self.manager.usable_count()
        workers = max(1, min(self.settings.max_workers or usable, usable))
        s = self.settings
        log.info("starting %d workers, %d accounts, %d communities, max_pages=%d, early_stop=%s, hot=%.0fs cold=%.0fs "
                 "deep=%.0fs(after %d)", workers, usable, len(self.scheduler), s.community_max_pages,
                 s.community_early_stop, s.community_interval_hot_sec, s.community_interval_cold_sec,
                 s.community_interval_deep_cold_sec, s.community_deep_cold_after)
        log.info("account fair queue: gap=%.0fs+jitter(0..%.0fs) rl_low<%d->%.0fs rl_critical<%d->%.0fs sticky_pages=%s",
                 self.settings.min_account_gap_sec, self.settings.account_gap_jitter_sec, self.settings.rl_low_threshold,
                 self.settings.rl_low_gap_sec, self.settings.rl_critical_threshold, self.settings.rl_critical_gap_sec,
                 self.settings.page_sticky_account)
        tasks = [asyncio.create_task(self.worker(i)) for i in range(workers)] + [asyncio.create_task(self.metrics_loop())] + extra
        if self.settings.config_reload_sec > 0:
            tasks.append(asyncio.create_task(self.reload_loop()))
        await self.stop.wait()
        log.info("shutting down...")
        _, pending = await asyncio.wait(tasks, timeout=self.settings.request_timeout + 5)
        for task in pending:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def close(self) -> None:
        self.manager.flush()
        await self.client.close()
        await self.sender.close()
        await self.url_dedup.close()


async def run_replay(runner: Runner) -> int:
    """DRY_RUN without cookies: push the real responses stored in HAR/ through parse -> map -> dry-run files."""
    wanted = {c.id: c for c in runner.config.enabled_communities()}
    responses = [(cid, data) for cid, data in load_har_community_responses(runner.settings.har_dir) if cid in wanted]
    if not responses:
        log.error("replay: no communityTimelineQuery responses for the enabled communities in %s/", runner.settings.har_dir)
        return 2
    runner.url_dedup.mode = "off"  # replay is fully offline
    log.warning("DRY_RUN replay mode: no usable accounts -> replaying %d recorded response(s) from %s/ (age filter off)",
                len(responses), runner.settings.har_dir)
    for cid, data in responses:
        await runner.process_page(None, wanted[cid], data, "har", None, ignore_age=True)
    return 0


# ------------------------------------------------------------------------ main


async def amain() -> int:
    settings = load_settings()
    setup_logging(settings.log_level)
    config = load_app_config(settings.config_file)
    if not config.enabled_communities():
        log.error("no enabled communities in %s", settings.config_file)
        return 2

    manager = AccountManager.load(settings)
    replay = settings.dry_run and manager.usable_count() == 0
    if not replay and manager.usable_count() == 0:
        log.error("no usable accounts in %s (need cookies auth_token + ct0). Copy accounts/accounts.example.json to "
                  "accounts/accounts.json and fill it, or run with DRY_RUN=true to replay HAR responses offline.",
                  settings.accounts_file)
        return 2

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))

    runner = Runner(settings, config, manager, stop)
    try:
        if replay:
            code = await run_replay(runner)
            if code == 0 and os.environ.get("REPLAY_HOLD", "").strip().lower() == "true":
                # Docker: a clean exit would be restarted and replay the HAR files over and over
                log.info("replay done; idling until stopped (add accounts and restart the parser)")
                await stop.wait()
            return code

        if not settings.x_bearer_token and any(not s.account.authorization for s in manager.states if s.enabled):
            log.error("X_BEARER_TOKEN is empty and some accounts have no 'authorization' — "
                      "copy the `authorization` request header value from DevTools (it is not in the HAR files)")
            return 2

        extra: list[asyncio.Task] = []
        if settings.singbox_enabled:
            sandbox = await start_sandbox(settings)
            await manager.bind_proxies(sandbox)
            if settings.vpn_subscription_url:
                log.info("subscription refresh every %ds (%s)", settings.vpn_subscription_refresh_sec,
                         mask_url(settings.vpn_subscription_url))
                extra.append(asyncio.create_task(subscription_refresh_loop(settings, stop)))
        else:
            await manager.bind_proxies(None)
        if manager.usable_count() == 0:
            log.error("no account left after proxy binding")
            return 2
        if settings.dry_run:
            log.warning("DRY_RUN=true: real requests to X, batches go to %s/ (nothing is sent to the collector)", settings.out_dir)
        log.info("url_dedup mode=%s api=%s", settings.url_dedup_mode, settings.url_dedup_api)
        await runner.run(extra)
        return 0
    except (SubscriptionError, RuntimeError, FileNotFoundError) as exc:
        log.error("startup failed: %s", safe_error(exc, settings.vpn_subscription_url))
        return 2
    finally:
        await runner.close()


def main() -> None:
    sys.exit(asyncio.run(amain()))


if __name__ == "__main__":
    main()
