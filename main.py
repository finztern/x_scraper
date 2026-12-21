#!/usr/bin/env python3
"""x_scraper Modules 1+2: community collector (communityTimelineQuery) with cursor pagination, multi-account
workers and a hot/cold scheduler -> COLLECTOR_URL /store_items."""
from __future__ import annotations

import asyncio
import logging
import signal
import sys
import time
from collections import Counter, OrderedDict
from dataclasses import dataclass

from src.account_manager import AccountManager, AccountState
from src.client import (
    ProxyConnectionError,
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
from src.utils import mask_url, safe_error

log = logging.getLogger("x_scraper")

MAX_RATE_LIMIT_BACKOFF_SEC = 900  # one X rate-limit window


class SeenCache:
    """In-memory dedup of external ids (reserve before send, release if the send failed)."""

    def __init__(self, maxsize: int = 200_000):
        self._items: OrderedDict[str, None] = OrderedDict()
        self._maxsize = maxsize

    def reserve(self, ids: list[str]) -> list[str]:
        fresh = []
        for i in ids:
            if i not in self._items:
                self._items[i] = None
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


class Runner:
    def __init__(self, settings: Settings, config: AppConfig, manager: AccountManager, stop: asyncio.Event):
        self.settings = settings
        self.config = config
        self.manager = manager
        self.stop = stop
        self.client = XClient(settings)
        self.sender = Sender(settings)
        self.mapper = Mapper(config.filters)
        self.seen = SeenCache()
        self.metrics = Metrics()
        self.scheduler = CommunityScheduler(
            config.enabled_communities(),
            hot_sec=settings.community_interval_hot_sec,
            cold_sec=settings.community_interval_cold_sec,
            jitter=settings.community_interval_jitter,
        )

    # ------------------------------------------------------------------ page

    async def process_page(self, state: AccountState | None, community: CommunityTarget, data: dict, http: int | str,
                           remaining: int | None, ignore_age: bool = False, page: int = 1, max_pages: int = 1) -> PageStats:
        """parse -> map -> dedup -> send. Returns page stats incl. the bottom cursor."""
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
        self.metrics.drops(drops)
        result = await self.sender.send(new_items, label=f"community_{community.id}")
        if new_items and not result.ok:
            self.seen.release([i["external_id"] for i in new_items])
            self.metrics.sent_fail += 1
        elif new_items:
            self.metrics.sent_ok += 1
            self.metrics.items_sent(len(new_items), community.name or community.id)
        target = result.path if result.path else result.status
        log.info(
            "acc=%s community=%s page=%d/%d cursor=%s fetched=%d kept=%d new=%d sent=%d http=%s collector=%s%s dropped=%s",
            state.id if state else "replay", community.id, page, max_pages, "yes" if parsed.cursor_bottom else "no",
            len(parsed.tweets), len(items), len(new_items), len(new_items) if result.ok else 0, http,
            target if new_items else "-", f" rl_remaining={remaining}" if remaining is not None else "",
            dict(drops) or "-",
        )
        return PageStats(cursor=parsed.cursor_bottom, fetched=len(parsed.tweets), kept=len(items), new=len(new_items),
                         send_ok=result.ok)

    async def fetch_page(self, state: AccountState, community: CommunityTarget, cursor: str | None, page: int,
                         max_pages: int) -> tuple[PageStats | None, str]:
        """One page with the leased account. Returns (stats, kind): kind is "ok", "account" (account/network problem,
        lease already given back via mark_fail) or "shape" (community/response problem, lease released neutrally)."""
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
            self.manager.mark_fail(state, f"api error: {exc}", fatal=exc.fatal_for_account)
            log.error("acc=%s community=%s api error: %s", state.id, community.id, exc)
            return None, "account"
        except XAuthConfigError as exc:
            self.metrics.fetch_fail += 1
            self.manager.mark_fail(state, str(exc), fatal=True)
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
        try:
            stats = await self.process_page(state, community, res.data, res.status, res.rate_limit_remaining,
                                            page=page, max_pages=max_pages)
        except TimelineShapeError as exc:
            self.metrics.fetch_fail += 1
            self.manager.release(state)  # not the account's fault
            log.error("acc=%s community=%s unexpected response shape: %s", state.id, community.id, exc)
            return None, "shape"
        self.metrics.fetch_ok += 1
        return stats, "ok"

    def _handle_http_error(self, state: AccountState, community: CommunityTarget, exc: XHttpError) -> None:
        log.error("acc=%s community=%s http=%s body=%s", state.id, community.id, exc.status, exc.body[:160].replace("\n", " "))
        if exc.status == 429:
            backoff = self.settings.rate_limit_backoff_sec
            if exc.rate_limit_reset:
                backoff = max(5.0, min(exc.rate_limit_reset - time.time(), MAX_RATE_LIMIT_BACKOFF_SEC))
            self.manager.mark_fail(state, "HTTP 429 rate limited", count=False, backoff=backoff)
        else:
            self.manager.mark_fail(state, f"HTTP {exc.status}", fatal=exc.fatal_for_account)

    # ----------------------------------------------------------------- visit

    async def visit(self, state: AccountState, community: CommunityTarget) -> int:
        """One community visit with one leased account: page 1 (cursor=null), then up to COMMUNITY_MAX_PAGES by the
        bottom cursor while pages bring new items. Always gives the account lease and the community back.
        Returns the number of new items."""
        max_pages = self.settings.community_max_pages
        cursor: str | None = None
        total_new = 0
        pages_ok = 0
        kind = "ok"
        for page in range(1, max_pages + 1):
            stats, kind = await self.fetch_page(state, community, cursor, page, max_pages)
            if stats is None:
                break  # account lease already given back inside fetch_page
            pages_ok += 1
            total_new += stats.new
            if stats.new == 0:
                if page < max_pages and stats.cursor:
                    log.info("community=%s early stop after page %d/%d: no new items", community.id, page, max_pages)
                break
            if not stats.cursor or page >= max_pages or self.stop.is_set():
                break
            cursor = stats.cursor
            await sleep_or_stop(self.stop, self.settings.community_page_delay_sec)
            if self.stop.is_set():
                break
        if kind == "ok":
            self.manager.mark_ok(state)
        if kind == "account" and pages_ok == 0:
            # the account failed, not the community: give it back as due soon, keep its hot/cold state
            self.scheduler.retry_soon(community.id, self.settings.community_retry_sec)
        else:
            delay = self.scheduler.report(community.id, total_new)
            log.info("community=%s visit done: pages=%d new=%d next in %.0fs (%s)", community.id, pages_ok, total_new,
                     delay, "hot" if total_new > 0 else "cold")
        return total_new

    async def worker(self, idx: int) -> None:
        while not self.stop.is_set():
            if self.manager.usable_count() == 0:
                log.critical("no enabled accounts left — stopping")
                self.stop.set()
                return
            state = await self.manager.acquire(self.stop)  # lease: never handed to two workers at once
            if state is None:
                return
            community = self.scheduler.acquire_next()
            if community is None:  # nothing due: give the account back untouched and wait for the nearest due time
                self.manager.release_unused(state)
                wait = self.scheduler.seconds_until_due()
                await sleep_or_stop(self.stop, 0.5 if wait is None else min(max(wait, 0.1), 5.0))
                continue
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

    async def run(self, extra: list[asyncio.Task]) -> None:
        usable = self.manager.usable_count()
        workers = max(1, min(self.settings.max_workers or min(usable, 8), usable))
        log.info("starting %d workers, %d accounts, max_pages=%d, hot=%.0fs cold=%.0fs, communities: %s", workers, usable,
                 self.settings.community_max_pages, self.settings.community_interval_hot_sec,
                 self.settings.community_interval_cold_sec, ", ".join(c.id for c in self.config.enabled_communities()))
        tasks = [asyncio.create_task(self.worker(i)) for i in range(workers)] + [asyncio.create_task(self.metrics_loop())] + extra
        await self.stop.wait()
        log.info("shutting down...")
        _, pending = await asyncio.wait(tasks, timeout=self.settings.request_timeout + 5)
        for task in pending:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def close(self) -> None:
        await self.client.close()
        await self.sender.close()


async def run_replay(runner: Runner) -> int:
    """DRY_RUN without cookies: push the real responses stored in HAR/ through parse -> map -> dry-run files."""
    wanted = {c.id: c for c in runner.config.enabled_communities()}
    responses = [(cid, data) for cid, data in load_har_community_responses(runner.settings.har_dir) if cid in wanted]
    if not responses:
        log.error("replay: no communityTimelineQuery responses for the enabled communities in %s/", runner.settings.har_dir)
        return 2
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
            return await run_replay(runner)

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
