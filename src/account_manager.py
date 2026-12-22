"""Accounts: loading, fair-queue rotation, per-account rate-limit state, cooldowns, sticky account -> VPN node binding.

accounts.json is the source of truth for the binding: `proxy` and `node_tag` are written there once and then
reused forever. The rest of each account object is preserved as-is when the file is rewritten.

Module 3 (tz/MODULE_2_ACCOUNTS.md) — fair queue:
  * acquire(): among enabled, not leased accounts with `now >= next_eligible_ts` the one that has been idle the
    longest wins (tie -> higher x-rate-limit-remaining, then fewer fails). The lease (`in_use`) is the lock between
    workers: a leased account is never handed out twice. Selection is synchronous (no await inside), so under asyncio
    it is atomic.
  * after EVERY response the account goes to the back of the queue: next_eligible_ts = now + gap
    (MIN_ACCOUNT_GAP_SEC + jitter, longer when x-rate-limit-remaining is low, long cooldown after 429/401/403).
  * runtime state (last_used_ts, next_eligible_ts, rl_*, fail_count) is persisted to ACCOUNT_STATE_FILE (git-ignored)
    so a restart does not hammer accounts that were just rate limited. "disabled" is NOT persisted.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import tempfile
import time
from collections import Counter, deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .client import RateLimitInfo
from .config import Settings
from .fingerprint import assign_fingerprints
from .models import Account
from .proxy_sandbox import SandboxState, probe_ports

log = logging.getLogger(__name__)

MAX_RATE_LIMIT_BACKOFF_SEC = 900.0  # one X rate-limit window: a longer 429 wait is never useful
RECOVER_AFTER_OK = 3  # this many successes in a row clear fail_count completely
STATE_PERSIST_EVERY_SEC = 5.0
_UNKNOWN_RL = 10**9  # sort key for "rl_remaining unknown" (fresh account): preferred over a known, partly used one


def _atomic_write(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent or "."), prefix=target.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp, target)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


@dataclass
class AccountState:
    account: Account
    raw: dict  # the dict inside the accounts list; kept to write the file back without losing unknown fields
    enabled: bool = True
    fail_count: int = 0
    in_use: bool = False  # lease / lock between workers
    last_used_ts: float = 0.0  # unix; set after every request
    next_eligible_ts: float = 0.0  # unix; the account must not be taken before this
    rl_remaining: int | None = None  # x-rate-limit-remaining of the last response
    rl_limit: int | None = None  # x-rate-limit-limit
    rl_reset_ts: float | None = None  # x-rate-limit-reset (unix)
    consecutive_ok: int = 0
    cooldown_sec: float = 0.0  # last applied gap / cooldown (for logs)
    disabled_reason: str = ""
    lease_prev: tuple[float, float] | None = None  # (last_used_ts, next_eligible_ts) before acquire, for release_unused

    @property
    def id(self) -> str:
        return self.account.id


@dataclass(frozen=True)
class GapInfo:
    """What the manager decided after a response; goes into the per-fetch log line."""

    account_id: str
    gap_sec: float
    rl_remaining: int | None
    ready: int  # enabled accounts that can be taken right now (after this release)
    total: int  # enabled accounts

    def fmt(self) -> str:
        rl = f"rl_remaining={self.rl_remaining} " if self.rl_remaining is not None else ""
        return f"{rl}gap={self.gap_sec:.0f}s next_in={self.gap_sec:.0f}s queue_ready={self.ready}/{self.total}"


class AccountManager:
    def __init__(
        self,
        settings: Settings,
        path: str,
        raw_list: list,
        states: list[AccountState],
        clock: Callable[[], float] = time.time,
        rng: random.Random | None = None,
    ):
        self._settings = settings
        self._path = path
        self._raw_list = raw_list
        self.states = states
        self._clock = clock
        self._rng = rng or random.Random()
        self._sandbox: SandboxState | None = None
        self._gaps: deque[float] = deque(maxlen=200)  # applied gaps after successes (metrics)
        self._waits_ms: deque[float] = deque(maxlen=200)  # time spent waiting inside acquire() (metrics)
        self._state_path = Path(settings.account_state_file) if settings.account_state_file else None
        self._last_persist = 0.0
        self._load_runtime_state()

    # ------------------------------------------------------------------ load

    @classmethod
    def load(cls, settings: Settings, path: str | None = None, **kwargs) -> "AccountManager":
        path = path or settings.accounts_file
        raw_list: list = []
        states: list[AccountState] = []
        p = Path(path)
        if p.exists():
            raw_list = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(raw_list, list):
                raise ValueError(f"{path}: expected a JSON array of accounts")
        seen_ids: set[str] = set()
        for raw in raw_list:
            try:
                account = Account.model_validate(raw)
            except Exception as exc:
                log.warning("accounts: skipping invalid entry (%s)", str(exc).splitlines()[0])
                continue
            if account.id in seen_ids:
                log.warning("accounts: duplicate id %s skipped", account.id)
                continue
            seen_ids.add(account.id)
            state = AccountState(account=account, raw=raw, enabled=account.enabled)
            if state.enabled and not account.has_usable_cookies():
                state.enabled = False
                state.disabled_reason = "no usable cookies (auth_token/ct0 missing or placeholder)"
                log.warning("account %s disabled: %s", account.id, state.disabled_reason)
            elif not account.enabled:
                state.disabled_reason = "enabled=false in accounts.json"
            states.append(state)
        changed = assign_fingerprints([(s.id, s.raw) for s in states], force=settings.force_regen_ua)
        for s in states:
            if s.id in changed:
                for field in ("user_agent", "impersonate", "accept_language", "client_language"):
                    setattr(s.account, field, s.raw.get(field))
                log.debug("account %s fingerprint: %s | %s | %s", s.id, s.account.user_agent,
                          s.account.impersonate, s.account.accept_language)
        _warn_headers_hygiene(states)
        manager = cls(settings, path, raw_list, states, **kwargs)
        if changed:
            try:
                manager._save()
            except OSError as exc:  # same values are derived again next start (stable hash)
                log.warning("cannot save fingerprints to %s: %s", path, exc)
        if states:
            log.info("fingerprint: %d accounts, %d unique user_agents (updated %d)", len(states),
                     len({s.account.user_agent for s in states}), len(changed))
        return manager

    def usable_count(self) -> int:
        return sum(1 for s in self.states if s.enabled)

    def stats(self) -> tuple[int, int]:
        return self.usable_count(), len(self.states)

    # ---------------------------------------------------------------- binding

    def _save(self) -> None:
        _atomic_write(Path(self._path), json.dumps(self._raw_list, indent=2, ensure_ascii=False) + "\n")

    def _disable(self, state: AccountState, reason: str) -> None:
        state.enabled = False
        state.disabled_reason = reason
        log.error("account %s disabled: %s", state.id, reason)

    async def bind_proxies(self, sandbox: SandboxState | None) -> None:
        """Give every enabled account without a proxy a free live node, forever (persisted in accounts.json)."""
        self._sandbox = sandbox
        if not self._settings.singbox_enabled or sandbox is None:
            for s in self.states:
                if s.enabled and not s.account.proxy:
                    log.warning("account %s has no proxy and SINGBOX_ENABLED=false: requests go DIRECT", s.id)
            return

        for s in self.states:
            tag = s.account.node_tag
            if s.enabled and tag and tag not in sandbox.ports:
                log.warning("account %s is bound to node %s which is not in the node list (kept: sticky)", s.id, tag)
            elif s.enabled and tag and s.account.proxy and s.account.proxy != sandbox.proxy_url(tag):
                log.warning("account %s: proxy %s differs from sing-box port of %s (%s); kept as is",
                            s.id, s.account.proxy, tag, sandbox.proxy_url(tag))

        need = [s for s in self.states if s.enabled and not s.account.proxy]
        if not need:
            return
        alive = await probe_ports(list(sandbox.ports.values()))
        taken = {s.account.node_tag for s in self.states if s.account.node_tag}
        free = [t for t in sandbox.active_tags() if sandbox.ports[t] in alive and t not in taken]
        changed = False
        for s in need:
            if not free:
                self._disable(s, "no free live VPN node to bind")
                continue
            tag = free.pop(0)
            self._set_binding(s, tag, sandbox.proxy_url(tag))
            changed = True
            log.info("account %s bound to node %s (%s) permanently", s.id, tag, s.account.proxy)
        if changed:
            self._save()

    def _set_binding(self, state: AccountState, tag: str, proxy: str) -> None:
        state.account.proxy = proxy
        state.account.node_tag = tag
        state.raw["proxy"] = proxy
        state.raw["node_tag"] = tag

    async def _rebind(self, state: AccountState) -> None:
        """Only when REBIND_ON_DEAD_NODE=true: move the account to another free live node."""
        sandbox = self._sandbox
        if sandbox is None or not self._settings.singbox_enabled:
            return
        alive = await probe_ports(list(sandbox.ports.values()))
        taken = {s.account.node_tag for s in self.states if s.account.node_tag}
        free = [t for t in sandbox.active_tags() if sandbox.ports[t] in alive and t not in taken]
        if not free:
            log.error("account %s: node dead and no free live node to rebind", state.id)
            return
        old = state.account.node_tag
        self._set_binding(state, free[0], sandbox.proxy_url(free[0]))
        self._save()
        log.warning("account %s REBOUND %s -> %s (REBIND_ON_DEAD_NODE=true)", state.id, old, free[0])

    # --------------------------------------------------------------- rotation

    def _effective_rl(self, state: AccountState, now: float) -> int | None:
        """rl_remaining, or None when unknown or when its window has already reset."""
        if state.rl_remaining is None:
            return None
        if state.rl_reset_ts is not None and now >= state.rl_reset_ts:
            return None
        return state.rl_remaining

    def _fair_key(self, state: AccountState, now: float) -> tuple:
        rl = self._effective_rl(state, now)
        return (state.last_used_ts, -(rl if rl is not None else _UNKNOWN_RL), state.fail_count, state.id)

    def try_acquire(self, prefer: str | None = None) -> tuple[AccountState | None, float]:
        """One synchronous fair-queue pick. Returns (leased account, 0) or (None, seconds until something may be ready).

        `prefer` (PAGE_STICKY_ACCOUNT): only that account is considered, as long as it is enabled.
        """
        now = self._clock()
        candidates = [s for s in self.states if s.enabled and not s.in_use]
        if prefer is not None:
            pinned = next((s for s in self.states if s.id == prefer and s.enabled), None)
            if pinned is not None:
                candidates = [pinned] if not pinned.in_use else []
                if not candidates:
                    return None, 0.5  # leased by someone else right now: poll
        ready = [s for s in candidates if s.next_eligible_ts <= now]
        if not ready:
            if not candidates:
                return None, 0.5  # everybody is leased: poll
            return None, max(0.05, min(s.next_eligible_ts for s in candidates) - now)
        chosen = min(ready, key=lambda s: self._fair_key(s, now))
        chosen.in_use = True
        chosen.lease_prev = (chosen.last_used_ts, chosen.next_eligible_ts)
        # provisional: even if the worker dies without releasing, the account is not hammered afterwards
        chosen.next_eligible_ts = max(chosen.next_eligible_ts, now + self._settings.min_account_gap_sec)
        return chosen, 0.0

    async def acquire(self, stop: asyncio.Event | None = None, prefer: str | None = None) -> AccountState | None:
        """Fair queue: the longest-idle ready account, leased until mark_ok / mark_fail / release / release_unused.
        Waits (sleeps <= 1 s, never spins) while nobody is ready. None: stop requested or no enabled accounts."""
        t0 = time.monotonic()
        while True:
            if stop is not None and stop.is_set():
                return None
            if not any(s.enabled for s in self.states):
                return None
            state, wait = self.try_acquire(prefer)
            if state is not None:
                self._waits_ms.append((time.monotonic() - t0) * 1000.0)
                return state
            await asyncio.sleep(min(max(wait, 0.05), 1.0))

    # ------------------------------------------------------------- release

    def _gap(self) -> float:
        s = self._settings
        return s.min_account_gap_sec + (self._rng.uniform(0.0, s.account_gap_jitter_sec) if s.account_gap_jitter_sec > 0 else 0.0)

    def _apply_rl(self, state: AccountState, rl: RateLimitInfo | None) -> None:
        if rl is None:
            return
        if rl.remaining is not None:
            state.rl_remaining = rl.remaining
        if rl.limit is not None:
            state.rl_limit = rl.limit
        if rl.reset_ts is not None:
            state.rl_reset_ts = rl.reset_ts

    def _finish(self, state: AccountState, now: float, cooldown: float) -> GapInfo:
        """Lease back + account goes to the back of the queue: never earlier than the provisional gap."""
        state.in_use = False
        state.lease_prev = None
        state.last_used_ts = now
        state.next_eligible_ts = max(state.next_eligible_ts, now + cooldown)
        state.cooldown_sec = max(0.0, state.next_eligible_ts - now)
        info = self._info(state, now)
        self._maybe_persist(now)
        return info

    def _info(self, state: AccountState, now: float) -> GapInfo:
        enabled = [s for s in self.states if s.enabled]
        ready = sum(1 for s in enabled if not s.in_use and s.next_eligible_ts <= now)
        return GapInfo(state.id, state.cooldown_sec, self._effective_rl(state, now), ready, len(enabled))

    def release_unused(self, state: AccountState) -> None:
        """Lease back without a request: no gap, no fail counting, queue position as before the acquire."""
        state.in_use = False
        if state.lease_prev is not None:
            state.last_used_ts, state.next_eligible_ts = state.lease_prev
            state.lease_prev = None

    def release(self, state: AccountState) -> GapInfo:
        """Neutral release after a request (problem not attributable to the account): normal gap, no fail counting."""
        now = self._clock()
        return self._finish(state, now, self._gap())

    def mark_ok(self, state: AccountState, rl: RateLimitInfo | None = None) -> GapInfo:
        """2xx: gap = MIN + jitter; longer when x-rate-limit-remaining is low / critical, until reset when it is 0."""
        s = self._settings
        now = self._clock()
        self._apply_rl(state, rl)
        remaining = self._effective_rl(state, now)
        gap = self._gap()
        if remaining is not None and remaining < s.rl_low_threshold:
            gap = max(gap, s.rl_low_gap_sec)
        if remaining is not None and remaining < s.rl_critical_threshold:
            gap = max(gap, s.rl_critical_gap_sec)
        if remaining is not None and remaining <= 0 and state.rl_reset_ts is not None and state.rl_reset_ts > now:
            gap = max(gap, state.rl_reset_ts + 1.0 - now)
        state.consecutive_ok += 1
        state.fail_count = 0 if state.consecutive_ok >= RECOVER_AFTER_OK else max(0, state.fail_count - 1)
        self._gaps.append(gap)
        return self._finish(state, now, gap)

    def mark_fail(
        self,
        state: AccountState,
        reason: str,
        *,
        kind: str = "soft",
        rl: RateLimitInfo | None = None,
        fatal: bool = False,
    ) -> GapInfo:
        """kind: "rate_limit" (429 / code 88), "auth" (401/403), "soft" (5xx / network / proxy / api error).

        rate_limit: cooldown = max(2*FAIL_COOLDOWN_BASE_SEC, until Retry-After / x-rate-limit-reset, 120); fail_count
        grows but a rate-limited account is never disabled because of it.
        auth: min(FAIL_COOLDOWN_MAX_SEC, FAIL_COOLDOWN_BASE_SEC * 2**min(fail_count, 5)).
        soft: FAIL_COOLDOWN_BASE_SEC.
        """
        s = self._settings
        now = self._clock()
        self._apply_rl(state, rl)
        state.consecutive_ok = 0
        state.fail_count += 1
        if kind == "rate_limit":
            until: float | None = None
            if rl is not None and rl.retry_after is not None:
                until = rl.retry_after
            elif rl is not None and rl.reset_ts is not None:
                until = rl.reset_ts - now
            if until is None:
                until = s.rate_limit_backoff_sec  # no hint from X: legacy RATE_LIMIT_BACKOFF_SEC
            until = min(max(until, 0.0), MAX_RATE_LIMIT_BACKOFF_SEC)
            cooldown = max(s.fail_cooldown_base_sec * 2, 120.0, until)
            state.rl_remaining = 0
        elif kind == "auth":
            cooldown = min(s.fail_cooldown_max_sec, s.fail_cooldown_base_sec * 2 ** min(state.fail_count, 5))
        else:
            cooldown = s.fail_cooldown_base_sec
        info = self._finish(state, now, cooldown)
        log.warning("account %s fail (%d/%d, %s): %s | cooldown=%.0fs", state.id, state.fail_count,
                    s.max_fails_before_disable, kind, reason, info.gap_sec)
        if fatal:
            self._disable(state, reason)
        elif kind != "rate_limit" and state.fail_count >= s.max_fails_before_disable:
            self._disable(state, f"{state.fail_count} consecutive failures, last: {reason}")
        return info

    async def on_dead_node(self, state: AccountState) -> None:
        if self._settings.rebind_on_dead_node:
            await self._rebind(state)

    # ------------------------------------------------------------- metrics

    def metrics_line(self) -> str:
        now = self._clock()
        enabled = [s for s in self.states if s.enabled]
        busy = sum(1 for s in enabled if s.in_use)
        ready = sum(1 for s in enabled if not s.in_use and s.next_eligible_ts <= now)
        cooling = sum(1 for s in enabled if not s.in_use and s.next_eligible_ts > now)
        rls = sorted(r for r in (self._effective_rl(s, now) for s in enabled) if r is not None)
        rl_min = str(rls[0]) if rls else "-"
        rl_p50 = str(rls[len(rls) // 2]) if rls else "-"
        avg_gap = f"{sum(self._gaps) / len(self._gaps):.0f}" if self._gaps else "-"
        avg_wait = f"{sum(self._waits_ms) / len(self._waits_ms):.0f}" if self._waits_ms else "-"
        return (
            f"accounts: enabled={len(enabled)} disabled={len(self.states) - len(enabled)} ready={ready} "
            f"cooling={cooling} busy={busy}\n"
            f"  avg_gap_sec={avg_gap}  rl_min={rl_min} rl_p50={rl_p50}\n"
            f"  acquire_wait_ms_avg={avg_wait}"
        )

    # --------------------------------------------------------- persistence

    def _load_runtime_state(self) -> None:
        if self._state_path is None or not self._state_path.exists():
            return
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("account state %s unreadable, starting fresh (%s)", self._state_path, exc)
            return
        if not isinstance(data, dict):
            return
        loaded = 0
        for s in self.states:
            saved = data.get(s.id)
            if not isinstance(saved, dict):
                continue
            try:
                s.last_used_ts = float(saved.get("last_used_ts", 0.0))
                s.next_eligible_ts = float(saved.get("next_eligible_ts", 0.0))
                s.fail_count = int(saved.get("fail_count", 0))
                s.cooldown_sec = float(saved.get("cooldown_sec", 0.0))
                rl = saved.get("rl_remaining")
                s.rl_remaining = int(rl) if rl is not None else None
                reset = saved.get("rl_reset_ts")
                s.rl_reset_ts = float(reset) if reset is not None else None
                limit = saved.get("rl_limit")
                s.rl_limit = int(limit) if limit is not None else None
                loaded += 1
            except (TypeError, ValueError):
                log.warning("account %s: bad saved state ignored", s.id)
        if loaded:
            log.info("account state restored for %d account(s) from %s", loaded, self._state_path)

    def _maybe_persist(self, now: float) -> None:
        if self._state_path is not None and now - self._last_persist >= STATE_PERSIST_EVERY_SEC:
            self.flush()

    def flush(self) -> None:
        """Write runtime state (timings / rate limits / fail_count). Never contains cookies or tokens."""
        if self._state_path is None:
            return
        self._last_persist = self._clock()
        payload = {
            s.id: {
                "last_used_ts": round(s.last_used_ts, 3),
                "next_eligible_ts": round(s.next_eligible_ts, 3),
                "fail_count": s.fail_count,
                "cooldown_sec": round(s.cooldown_sec, 3),
                "rl_remaining": s.rl_remaining,
                "rl_limit": s.rl_limit,
                "rl_reset_ts": s.rl_reset_ts,
            }
            for s in self.states
        }
        try:
            _atomic_write(self._state_path, json.dumps(payload, indent=2) + "\n")
        except OSError as exc:  # best effort: state is an optimisation, not a requirement
            log.warning("cannot write account state %s: %s", self._state_path, exc)


def _warn_headers_hygiene(states: list[AccountState]) -> None:
    enabled = [s for s in states if s.enabled]
    for s in enabled:
        if not s.account.user_agent:
            log.warning("account %s has no user_agent: set a unique browser UA per account (tz/MODULE_2_ACCOUNTS.md §5)", s.id)
    counts = Counter(s.account.user_agent for s in enabled if s.account.user_agent)
    for ua, n in counts.items():
        if n > 1:
            ids = ", ".join(s.id for s in enabled if s.account.user_agent == ua)
            log.warning("%d accounts share one user_agent (%s): give every account its own", n, ids)
