"""Offline tests for the fair account queue (tz/MODULE_2_ACCOUNTS.md): rotation, gap + jitter, rate-limit handling,
cooldowns, lease/lock, persistence, per-request headers.

    python -m unittest tests.test_account_rotation -v
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import sys
import tempfile
import time
import unittest
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.account_manager import AccountManager  # noqa: E402
from src.client import RateLimitInfo, XClient, parse_rate_limit  # noqa: E402
from src.models import Account  # noqa: E402
from tests.test_smoke import make_settings  # noqa: E402


class FakeClock:
    def __init__(self, now: float = 1_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


COOKIES = [{"name": "auth_token", "value": "a"}, {"name": "ct0", "value": "b"}]


def make_manager(tmp: str, n: int, clock=None, **settings) -> AccountManager:
    path = os.path.join(tmp, "accounts.json")
    Path(path).write_text(json.dumps([
        {"id": f"acc_{i + 1:03d}", "cookies": COOKIES, "user_agent": f"UA-{i + 1}"} for i in range(n)
    ]))
    base = dict(min_account_gap_sec=15.0, account_gap_jitter_sec=0.0, fail_cooldown_base_sec=60.0,
                fail_cooldown_max_sec=1800.0, max_fails_before_disable=8, rate_limit_backoff_sec=300.0)
    base.update(settings)
    return AccountManager.load(make_settings(**base), path, clock=clock or FakeClock(), rng=random.Random(7))


class FairQueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clock = FakeClock()

    def test_longest_idle_goes_first_and_account_goes_to_the_back(self):
        m = make_manager(self.tmp.name, 3, self.clock)
        order = []
        for _ in range(9):
            s, _ = m.try_acquire()
            self.assertIsNotNone(s)
            order.append(s.id)
            self.clock.now += 1
            m.mark_ok(s, RateLimitInfo(remaining=400))
            self.clock.now += 6  # 7 s per request, gap 15 s, 3 accounts -> always someone ready
        self.assertEqual(order, ["acc_001", "acc_002", "acc_003"] * 3)

    def test_never_same_account_twice_in_a_row_while_others_ready(self):
        m = make_manager(self.tmp.name, 5, self.clock, min_account_gap_sec=0.0)  # gap 0: only the queue order matters
        prev, seq = None, []
        for _ in range(25):
            s, _ = m.try_acquire()
            seq.append(s.id)
            self.assertNotEqual(s.id, prev)
            prev = s.id
            self.clock.now += 0.5
            m.mark_ok(s)
        self.assertEqual(set(Counter(seq).values()), {5})  # perfectly even

    def test_gap_is_enforced_with_jitter_bounds(self):
        m = make_manager(self.tmp.name, 1, self.clock, account_gap_jitter_sec=5.0)
        gaps = []
        for _ in range(30):
            s, _ = m.try_acquire()
            self.assertIsNotNone(s)
            t0 = self.clock.now
            info = m.mark_ok(s)
            gaps.append(info.gap_sec)
            self.assertTrue(15.0 <= info.gap_sec <= 20.0)
            nxt, wait = m.try_acquire()
            self.assertIsNone(nxt)  # right after the request: not eligible
            self.assertAlmostEqual(wait, info.gap_sec, places=3)
            self.clock.now = t0 + info.gap_sec - 0.01
            self.assertIsNone(m.try_acquire()[0])
            self.clock.now = t0 + info.gap_sec + 0.01
            m.states[0].in_use = False
        self.assertGreater(len(set(round(g, 3) for g in gaps)), 5)  # jitter really varies

    def test_lease_is_a_lock_between_workers(self):
        m = make_manager(self.tmp.name, 1, self.clock, min_account_gap_sec=0.0)
        first, _ = m.try_acquire()
        self.assertIsNotNone(first)
        self.assertIsNone(m.try_acquire()[0])  # second worker gets nothing while the first holds it
        m.mark_ok(first)
        self.assertIsNotNone(m.try_acquire()[0])

    def test_release_unused_restores_queue_position(self):
        m = make_manager(self.tmp.name, 2, self.clock)
        a, _ = m.try_acquire()
        m.release_unused(a)
        self.assertEqual((a.last_used_ts, a.next_eligible_ts, a.in_use), (0.0, 0.0, False))
        self.assertEqual(m.try_acquire()[0].id, a.id)  # still first in line

    def test_prefer_pins_one_account_but_keeps_the_gap(self):
        m = make_manager(self.tmp.name, 3, self.clock)
        a, _ = m.try_acquire()
        m.mark_ok(a)
        s, wait = m.try_acquire(prefer=a.id)
        self.assertIsNone(s)  # others are ready, but this page wants the same account
        self.assertGreater(wait, 0)
        self.clock.now += 16
        self.assertEqual(m.try_acquire(prefer=a.id)[0].id, a.id)

    def test_tie_break_prefers_higher_rl_remaining_then_fewer_fails(self):
        m = make_manager(self.tmp.name, 3, self.clock, min_account_gap_sec=0.0)
        a, b, c = m.states
        for s, rl in ((a, 100), (b, 400), (c, 400)):
            s.last_used_ts = 5.0
            s.rl_remaining = rl
        c.fail_count = 1
        self.assertEqual(m.try_acquire()[0].id, b.id)  # same idle time: rl 400 > 100; b has fewer fails than c


class RateLimitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clock = FakeClock()
        self.m = make_manager(self.tmp.name, 2, self.clock)

    def lease(self, idx=0):
        s = self.m.states[idx]
        s.in_use = True
        s.next_eligible_ts = 0.0  # test only: a real account is not re-acquired while it is cooling down
        return s

    def test_low_and_critical_remaining_increase_gap(self):
        self.assertEqual(self.m.mark_ok(self.lease(), RateLimitInfo(remaining=420)).gap_sec, 15.0)
        self.assertEqual(self.m.mark_ok(self.lease(), RateLimitInfo(remaining=49)).gap_sec, 60.0)
        self.assertEqual(self.m.mark_ok(self.lease(), RateLimitInfo(remaining=9)).gap_sec, 300.0)
        self.assertEqual(self.m.states[0].next_eligible_ts, self.clock.now + 300.0)

    def test_stale_remaining_after_window_reset_is_ignored(self):
        s = self.lease()
        self.m.mark_ok(s, RateLimitInfo(remaining=3, reset_ts=self.clock.now + 5))
        self.clock.now += 400
        self.assertIsNone(self.m._effective_rl(s, self.clock.now))
        info = self.m.mark_ok(self.lease(), RateLimitInfo())  # no headers at all: stale value must not slow it down
        self.assertEqual(info.gap_sec, 15.0)

    def test_remaining_zero_waits_until_reset(self):
        info = self.m.mark_ok(self.lease(), RateLimitInfo(remaining=0, reset_ts=self.clock.now + 600))
        self.assertAlmostEqual(info.gap_sec, 601.0)

    def test_429_uses_retry_after_then_reset_then_default_and_never_disables(self):
        s = self.lease()
        info = self.m.mark_fail(s, "429", kind="rate_limit", rl=RateLimitInfo(retry_after=200))
        self.assertEqual(info.gap_sec, 200.0)
        s = self.lease()
        info = self.m.mark_fail(s, "429", kind="rate_limit", rl=RateLimitInfo(reset_ts=self.clock.now + 500))
        self.assertEqual(info.gap_sec, 500.0)
        s = self.lease()
        info = self.m.mark_fail(s, "429", kind="rate_limit", rl=RateLimitInfo(reset_ts=self.clock.now + 30))
        self.assertEqual(info.gap_sec, 120.0)  # floor: max(2*base, 120)
        s = self.lease()
        info = self.m.mark_fail(s, "429", kind="rate_limit", rl=None)
        self.assertEqual(info.gap_sec, 300.0)  # no hint -> RATE_LIMIT_BACKOFF_SEC
        for _ in range(20):
            self.m.mark_fail(self.lease(), "429", kind="rate_limit")
        self.assertTrue(s.enabled)
        self.assertGreater(s.fail_count, 8)
        self.assertEqual(self.m.states[0].rl_remaining, 0)

    def test_429_cooldown_is_capped_to_one_window(self):
        info = self.m.mark_fail(self.lease(), "429", kind="rate_limit", rl=RateLimitInfo(reset_ts=self.clock.now + 86400))
        self.assertEqual(info.gap_sec, 900.0)

    def test_auth_failures_escalate_and_disable(self):
        s = self.lease()
        cooldowns = []
        for _ in range(7):
            cooldowns.append(self.m.mark_fail(s, "HTTP 403", kind="auth").gap_sec)
            s.next_eligible_ts = 0  # test only: let the same account be failed again immediately
            s.in_use = True
        self.assertEqual(cooldowns[:6], [120.0, 240.0, 480.0, 960.0, 1800.0, 1800.0])  # base*2**fails, capped by MAX
        self.assertTrue(s.enabled)
        self.m.mark_fail(s, "HTTP 403", kind="auth")  # 8th failure
        self.assertFalse(s.enabled)

    def test_fatal_error_code_disables_immediately(self):
        s = self.lease()
        self.m.mark_fail(s, "suspended", kind="auth", fatal=True)
        self.assertFalse(s.enabled)
        self.assertEqual(self.m.usable_count(), 1)

    def test_soft_failure_uses_base_cooldown_and_success_heals(self):
        s = self.lease()
        self.assertEqual(self.m.mark_fail(s, "HTTP 502").gap_sec, 60.0)
        self.assertEqual(s.fail_count, 1)
        s.next_eligible_ts = 0
        s.in_use = True
        self.m.mark_ok(s)
        self.assertEqual(s.fail_count, 0)

    def test_metrics_line(self):
        for s in self.m.states:
            s.in_use = True
        self.m.mark_ok(self.m.states[0], RateLimitInfo(remaining=420))
        self.m.mark_ok(self.m.states[1], RateLimitInfo(remaining=15))
        line = self.m.metrics_line()
        self.assertIn("enabled=2 disabled=0 ready=0 cooling=2 busy=0", line)
        self.assertIn("rl_min=15 rl_p50=420", line)
        self.assertIn("avg_gap_sec=", line)

    def test_gap_info_log_format(self):
        info = self.m.mark_ok(self.lease(), RateLimitInfo(remaining=420))
        self.assertEqual(info.fmt(), "rl_remaining=420 gap=15s next_in=15s queue_ready=1/2")


class PersistenceTests(unittest.TestCase):
    def test_cooldown_survives_restart_and_no_secrets_in_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_file = os.path.join(tmp, "state.json")
            clock = FakeClock()
            m = make_manager(tmp, 2, clock, account_state_file=state_file)
            s, _ = m.try_acquire()
            m.mark_fail(s, "429", kind="rate_limit", rl=RateLimitInfo(retry_after=400))
            m.flush()
            text = Path(state_file).read_text()
            self.assertNotIn("auth_token", text)
            self.assertNotIn("ct0", text)
            m2 = make_manager(tmp, 2, clock, account_state_file=state_file)
            self.assertEqual(m2.try_acquire()[0].id, "acc_002")  # acc_001 is still cooling down after a "restart"
            self.assertIsNone(m2.try_acquire()[0])  # acc_002 is leased, acc_001 cools down for ~400 s
            clock.now += 401
            self.assertEqual(m2.try_acquire()[0].id, "acc_001")


class AsyncRotationTests(unittest.TestCase):
    def test_five_accounts_alternate_and_respect_real_time_gap(self):
        gap = 0.2
        with tempfile.TemporaryDirectory() as tmp:
            m = make_manager(tmp, 5, clock=time.time, min_account_gap_sec=gap)
            log: list[tuple[str, float]] = []

            async def worker():
                for _ in range(6):
                    s = await m.acquire()
                    log.append((s.id, time.time()))
                    await asyncio.sleep(0.01)  # the "request"
                    m.mark_ok(s, RateLimitInfo(remaining=400))

            async def go():
                await asyncio.gather(worker(), worker())

            asyncio.run(go())
            ids = [a for a, _ in log]
            self.assertEqual(len(ids), 12)
            self.assertEqual(set(Counter(ids).values()), {2, 3})  # even spread over 5 accounts, no favourites
            for i in range(1, len(ids)):
                self.assertNotEqual(ids[i], ids[i - 1])  # others were ready: never the same account twice in a row
            last: dict[str, float] = {}
            for acc, ts in log:
                if acc in last:
                    self.assertGreaterEqual(ts - last[acc], gap - 0.01)  # MIN_ACCOUNT_GAP honoured per account
                last[acc] = ts
            self.assertTrue(all(not s.in_use for s in m.states))


class HeadersTests(unittest.TestCase):
    def acc(self, i: int, **kw) -> Account:
        return Account(id=f"acc_{i}", cookies=[{"name": "auth_token", "value": f"AT{i}"}, {"name": "ct0", "value": f"CT{i}"}],
                       user_agent=f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/{150 + i}.0.0.0 Safari/537.36", **kw)

    def test_per_account_headers_and_fresh_transaction_id(self):
        client = XClient(make_settings(x_bearer_token="TOKEN"))
        h1, h2 = client.build_headers(self.acc(1)), client.build_headers(self.acc(2, authorization="Bearer OWN",
                                                                                client_language="ru"))
        self.assertNotEqual(h1["user-agent"], h2["user-agent"])
        self.assertEqual((h1["x-csrf-token"], h2["x-csrf-token"]), ("CT1", "CT2"))
        self.assertEqual((h1["authorization"], h2["authorization"]), ("Bearer TOKEN", "Bearer OWN"))
        self.assertEqual((h1["x-twitter-client-language"], h2["x-twitter-client-language"]), ("en", "ru"))
        self.assertIn("auth_token=AT2", h2["cookie"])
        ids = {client.build_headers(self.acc(1))["x-client-transaction-id"] for _ in range(200)}
        self.assertEqual(len(ids), 200)  # new x-client-transaction-id on every request

    def test_parse_rate_limit_headers(self):
        rl = parse_rate_limit({"x-rate-limit-remaining": "420", "x-rate-limit-limit": "500",
                               "x-rate-limit-reset": "1766300000", "retry-after": "30"})
        self.assertEqual((rl.remaining, rl.limit, rl.reset_ts, rl.retry_after), (420, 500, 1766300000.0, 30.0))
        self.assertEqual(parse_rate_limit({}), RateLimitInfo())


if __name__ == "__main__":
    unittest.main()
