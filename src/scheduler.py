"""Community scheduler: hot / cold / deep-cold re-visit intervals with jitter, priority, one visit per community.

Policy:
  * last visit produced new items           -> COMMUNITY_INTERVAL_HOT_SEC        (hot)
  * last visit produced 0 new               -> COMMUNITY_INTERVAL_COLD_SEC       (cold)
  * COMMUNITY_DEEP_COLD_AFTER zero visits   -> COMMUNITY_INTERVAL_DEEP_COLD_SEC  (deep)
  * account/network failure                 -> community goes back as "due soon", its state is unchanged
  * among due communities: higher `priority` first, then earliest due, then more new items last time

All methods are synchronous and guarded by a threading.Lock, so they are safe from asyncio tasks and threads.
"""
from __future__ import annotations

import random
import threading
import time
from dataclasses import dataclass
from typing import Callable

from .models import CommunityTarget


@dataclass
class CommunityState:
    target: CommunityTarget
    last_fetch_ts: float = 0.0  # monotonic clock; 0 = never fetched
    last_new_count: int = 0
    next_due_ts: float = 0.0  # monotonic clock; 0 = due immediately
    in_flight: bool = False
    visits: int = 0
    zero_streak: int = 0
    tier: str = "new"  # new | hot | cold | deep

    @property
    def id(self) -> str:
        return self.target.id


class CommunityScheduler:
    def __init__(
        self,
        communities: list[CommunityTarget],
        hot_sec: float = 30.0,
        cold_sec: float = 120.0,
        jitter: float = 0.2,
        clock: Callable[[], float] = time.monotonic,
        rng: random.Random | None = None,
        deep_cold_sec: float = 600.0,
        deep_cold_after: int = 3,
    ):
        self._states: dict[str, CommunityState] = {c.id: CommunityState(target=c) for c in communities if c.enabled}
        self._hot = hot_sec
        self._cold = cold_sec
        self._deep = deep_cold_sec
        self._deep_after = deep_cold_after
        self._jitter = jitter
        self._clock = clock
        self._rng = rng or random.Random()
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self._states)

    def _interval(self, base: float) -> float:
        if self._jitter <= 0:
            return base
        return base * (1.0 + self._rng.uniform(-self._jitter, self._jitter))

    def acquire_next(self) -> CommunityTarget | None:
        """Best due community (lowest priority number, then longest overdue), marked in-flight. None if nothing is due."""
        with self._lock:
            now = self._clock()
            due = [s for s in self._states.values() if not s.in_flight and s.next_due_ts <= now]
            if not due:
                return None
            chosen = min(due, key=lambda s: (-s.target.priority, s.next_due_ts, -s.last_new_count))
            chosen.in_flight = True
            return chosen.target

    def seconds_until_due(self) -> float | None:
        """Seconds until the nearest not-in-flight community is due (0 = now). None if every community is in flight."""
        with self._lock:
            now = self._clock()
            waits = [max(0.0, s.next_due_ts - now) for s in self._states.values() if not s.in_flight]
            return min(waits) if waits else None

    def update(self, communities: list[CommunityTarget]) -> tuple[int, int]:
        """Hot reload. Known ids keep their timing, new ids are due now. Returns (added, removed)."""
        with self._lock:
            wanted = {c.id: c for c in communities if c.enabled}
            removed = [i for i in self._states if i not in wanted]
            for i in removed:
                del self._states[i]
            added = 0
            for i, target in wanted.items():
                if i in self._states:
                    self._states[i].target = target
                else:
                    self._states[i] = CommunityState(target=target)
                    added += 1
            return added, len(removed)

    def report(self, community_id: str, new_count: int) -> float:
        """Visit finished normally. Returns the delay until the next visit (see the policy above)."""
        with self._lock:
            state = self._states.get(community_id)
            if state is None:  # removed by a reload while in flight
                return 0.0
            now = self._clock()
            if new_count > 0:
                state.zero_streak, state.tier, base = 0, "hot", self._hot
            else:
                state.zero_streak += 1
                deep = self._deep_after > 0 and state.zero_streak >= self._deep_after
                state.tier, base = ("deep", self._deep) if deep else ("cold", self._cold)
            delay = self._interval(base)
            state.last_fetch_ts = now
            state.last_new_count = new_count
            state.next_due_ts = now + delay
            state.in_flight = False
            state.visits += 1
            return delay

    def retry_soon(self, community_id: str, delay: float = 3.0) -> None:
        """Visit failed because of the account/network: give the community back as due soon, keep its state."""
        with self._lock:
            state = self._states.get(community_id)
            if state is None:
                return
            state.next_due_ts = self._clock() + max(0.0, delay)
            state.in_flight = False

    def tier(self, community_id: str) -> str:
        with self._lock:
            state = self._states.get(community_id)
            return state.tier if state else "removed"

    def counts(self) -> dict[str, int]:
        with self._lock:
            now = self._clock()
            out = {"total": len(self._states), "due": 0, "in_flight": 0, "new": 0, "hot": 0, "cold": 0, "deep": 0}
            for s in self._states.values():
                out[s.tier] += 1
                if s.in_flight:
                    out["in_flight"] += 1
                elif s.next_due_ts <= now:
                    out["due"] += 1
            return out

    def snapshot(self) -> list[dict]:
        with self._lock:
            now = self._clock()
            return [
                {
                    "id": s.id,
                    "name": s.target.name or s.id,
                    "last_new_count": s.last_new_count,
                    "due_in": round(max(0.0, s.next_due_ts - now), 1),
                    "in_flight": s.in_flight,
                    "visits": s.visits,
                }
                for s in self._states.values()
            ]
