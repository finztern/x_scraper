"""Runtime metrics (Module 2): lifetime counters + 60 s sliding windows (new items, drops, per-community new)."""
from __future__ import annotations

import time
from collections import Counter, deque
from typing import Callable

WINDOW_SEC = 60.0
DROP_ORDER = ("short_text", "too_old", "nsfw", "reply", "dup")


class Metrics:
    def __init__(self, clock: Callable[[], float] = time.monotonic, window: float = WINDOW_SEC):
        self._clock = clock
        self._window = window
        self.http: Counter[str] = Counter()
        self.fetch_ok = 0
        self.fetch_fail = 0
        self.sent_ok = 0
        self.sent_fail = 0
        self.url_dedup_checked = 0  # urls answered by the API
        self.url_dedup_dup = 0  # duplicates found (API + cache)
        self.url_dedup_errors = 0  # failed requests
        self.url_dedup_cache_hits = 0
        self._new: deque[tuple[float, str, int]] = deque()  # (ts, community name, count) — unique items found
        self._sent: deque[tuple[float, str, int]] = deque()  # (ts, "", count) — items accepted by the collector
        self._drops: deque[tuple[float, str, int]] = deque()  # (ts, reason, count)

    def _trim(self, events: deque, now: float) -> None:
        while events and now - events[0][0] > self._window:
            events.popleft()

    # ---------------------------------------------------------------- record

    def items_new(self, n: int, community: str = "?") -> None:
        if n > 0:
            self._new.append((self._clock(), community, n))

    def items_sent(self, n: int) -> None:
        if n > 0:
            self._sent.append((self._clock(), "", n))

    def drops(self, reasons: Counter | dict) -> None:
        now = self._clock()
        for reason, n in reasons.items():
            if n > 0:
                self._drops.append((now, str(reason), int(n)))

    # ---------------------------------------------------------------- queries

    def items_per_sec(self) -> float:
        now = self._clock()
        self._trim(self._new, now)
        return sum(n for _, _, n in self._new) / self._window

    def sent_per_sec(self) -> float:
        now = self._clock()
        self._trim(self._sent, now)
        return sum(n for _, _, n in self._sent) / self._window

    def new_by_community(self) -> Counter[str]:
        now = self._clock()
        self._trim(self._new, now)
        out: Counter[str] = Counter()
        for _, name, n in self._new:
            out[name] += n
        return out

    def drops_window(self) -> Counter[str]:
        now = self._clock()
        self._trim(self._drops, now)
        out: Counter[str] = Counter()
        for _, reason, n in self._drops:
            out[reason] += n
        return out

    # ------------------------------------------------------------------ text

    def url_dedup_line(self, mode: str) -> str:
        seen = self.url_dedup_checked + self.url_dedup_cache_hits
        rate = self.url_dedup_dup / seen if seen else 0.0
        return (
            f"url_dedup mode={mode} checked={self.url_dedup_checked} dup={self.url_dedup_dup} dup_rate={rate:.1%} "
            f"errors={self.url_dedup_errors} cache_hits={self.url_dedup_cache_hits}"
        )

    def format(self, target: float, accounts_enabled: int, accounts_total: int, top: int = 5) -> str:
        drops = self.drops_window()
        parts = [f"{k}={drops.get(k, 0)}" for k in DROP_ORDER]
        parts += [f"{k}={v}" for k, v in sorted(drops.items()) if k not in DROP_ORDER]
        top_list = ", ".join(f"{name}={n}" for name, n in self.new_by_community().most_common(top)) or "-"
        return (
            f"metrics: new/sec(60s)={self.items_per_sec():.2f} target={target:g} sent/sec(60s)={self.sent_per_sec():.2f} | "
            f"fetch_ok={self.fetch_ok} fetch_fail={self.fetch_fail} | "
            f"collector_ok={self.sent_ok} collector_fail={self.sent_fail} | http={dict(self.http) or '-'}\n"
            f"  drops(60s): {' '.join(parts)}\n"
            f"  top communities by new(60s): {top_list}\n"
            f"  accounts_enabled={accounts_enabled}/{accounts_total}"
        )
