"""Accounts: loading, LRU rotation with cooldown, fail counting, sticky account -> VPN node binding.

accounts.json is the source of truth for the binding: `proxy` and `node_tag` are written there once and then
reused forever. The rest of each account object is preserved as-is when the file is rewritten.
Runtime state (fail_count, disabled-by-failures, cooldowns) is intentionally NOT persisted.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from .config import Settings
from .models import Account
from .proxy_sandbox import SandboxState, probe_ports

log = logging.getLogger(__name__)


@dataclass
class AccountState:
    account: Account
    raw: dict  # the dict inside the accounts list; kept to write the file back without losing unknown fields
    enabled: bool = True
    fail_count: int = 0
    in_use: bool = False
    last_used: float = 0.0
    available_at: float = 0.0
    disabled_reason: str = ""

    @property
    def id(self) -> str:
        return self.account.id


class AccountManager:
    def __init__(self, settings: Settings, path: str, raw_list: list, states: list[AccountState]):
        self._settings = settings
        self._path = path
        self._raw_list = raw_list
        self.states = states
        self._lock = asyncio.Lock()
        self._sandbox: SandboxState | None = None

    # ------------------------------------------------------------------ load

    @classmethod
    def load(cls, settings: Settings, path: str | None = None) -> "AccountManager":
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
        return cls(settings, path, raw_list, states)

    def usable_count(self) -> int:
        return sum(1 for s in self.states if s.enabled)

    def stats(self) -> tuple[int, int]:
        return self.usable_count(), len(self.states)

    # ---------------------------------------------------------------- binding

    def _save(self) -> None:
        target = Path(self._path)
        target.parent.mkdir(parents=True, exist_ok=True)
        content = json.dumps(self._raw_list, indent=2, ensure_ascii=False) + "\n"
        fd, tmp = tempfile.mkstemp(dir=str(target.parent or "."), prefix=target.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(content)
            os.replace(tmp, target)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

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

    async def acquire(self, stop: asyncio.Event | None = None) -> AccountState | None:
        """Least-recently-used enabled account whose cooldown has elapsed. None: no enabled accounts or stop requested."""
        while True:
            if stop is not None and stop.is_set():
                return None
            wait = 0.5
            async with self._lock:
                if not any(s.enabled for s in self.states):
                    return None
                now = time.monotonic()
                idle = [s for s in self.states if s.enabled and not s.in_use]
                ready = [s for s in idle if s.available_at <= now]
                if ready:
                    chosen = min(ready, key=lambda s: s.last_used)
                    chosen.in_use = True
                    chosen.last_used = now
                    return chosen
                if idle:
                    wait = max(0.05, min(min(s.available_at for s in idle) - now, 1.0))
            await asyncio.sleep(wait)

    def _release(self, state: AccountState, cooldown: float) -> None:
        state.in_use = False
        state.available_at = time.monotonic() + cooldown

    def release_unused(self, state: AccountState) -> None:
        """Give the lease back without a request being made (e.g. no community is due): no cooldown, no fail counting."""
        state.in_use = False

    def mark_ok(self, state: AccountState) -> None:
        state.fail_count = 0
        self._release(state, self._settings.account_cooldown_sec)

    def release(self, state: AccountState) -> None:
        """Neutral release (problem not attributable to the account): cooldown, no fail counting."""
        self._release(state, self._settings.account_cooldown_sec)

    def mark_fail(
        self,
        state: AccountState,
        reason: str,
        *,
        count: bool = True,
        backoff: float | None = None,
        fatal: bool = False,
    ) -> None:
        """count=False + backoff: rate limiting (429) — wait, do not move towards disabling."""
        if count:
            state.fail_count += 1
        log.warning("account %s fail (%d/%d): %s", state.id, state.fail_count, self._settings.max_fails_before_disable, reason)
        self._release(state, backoff if backoff is not None else self._settings.account_cooldown_sec)
        if fatal:
            self._disable(state, reason)
        elif state.fail_count >= self._settings.max_fails_before_disable:
            self._disable(state, f"{state.fail_count} consecutive failures, last: {reason}")

    async def on_dead_node(self, state: AccountState) -> None:
        if self._settings.rebind_on_dead_node:
            await self._rebind(state)
