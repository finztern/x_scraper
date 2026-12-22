"""Offline tests for Module 2: scheduler, metrics, cursor pagination, parallel workers, resilience.

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import random
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import main as main_module  # noqa: E402
from src.account_manager import AccountManager  # noqa: E402
from src.client import FetchResult, XHttpError  # noqa: E402
from src.collectors.community import parse_timeline  # noqa: E402
from src.config import load_app_config  # noqa: E402
from src.metrics import Metrics  # noqa: E402
from src.models import CommunityTarget  # noqa: E402
from src.replay import load_har_community_responses  # noqa: E402
from src.scheduler import CommunityScheduler  # noqa: E402
from tests.test_smoke import make_settings  # noqa: E402


class FakeClock:
    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


def targets(*specs) -> list[CommunityTarget]:
    return [CommunityTarget(id=i, name=n, priority=p) for i, n, p in specs]


class SchedulerTests(unittest.TestCase):
    def make(self, specs, **kw):
        clock = FakeClock()
        sched = CommunityScheduler(targets(*specs), hot_sec=30, cold_sec=120, jitter=0, clock=clock, **kw)
        return sched, clock

    def test_priority_order_and_lease(self):
        sched, _ = self.make([("b", "B", 2), ("a", "A", 3), ("c", "C", 1)])
        self.assertEqual([sched.acquire_next().id for _ in range(3)], ["a", "b", "c"])
        self.assertIsNone(sched.acquire_next())  # all in flight: nobody gets the same community twice
        self.assertIsNone(sched.seconds_until_due())

    def test_hot_then_cold_then_hot_again(self):
        sched, clock = self.make([("a", "A", 1)])
        self.assertEqual(sched.acquire_next().id, "a")
        self.assertEqual(sched.report("a", new_count=5), 30)  # new items -> hot
        self.assertIsNone(sched.acquire_next())
        clock.now += 29
        self.assertIsNone(sched.acquire_next())
        clock.now += 1.5
        self.assertEqual(sched.acquire_next().id, "a")
        self.assertEqual(sched.report("a", new_count=0), 120)  # drained -> cold
        clock.now += 119
        self.assertIsNone(sched.acquire_next())
        clock.now += 2
        self.assertEqual(sched.acquire_next().id, "a")
        self.assertEqual(sched.report("a", new_count=3), 30)  # new items again -> hot
        snap = sched.snapshot()[0]
        self.assertEqual((snap["visits"], snap["last_new_count"]), (3, 3))

    def test_retry_soon_keeps_hot_cold_state(self):
        sched, clock = self.make([("a", "A", 1)])
        sched.acquire_next()
        sched.report("a", 7)
        clock.now += 31
        sched.acquire_next()
        sched.retry_soon("a", delay=3)  # account was banned: not the community's fault
        self.assertEqual(sched.snapshot()[0]["last_new_count"], 7)
        self.assertIsNone(sched.acquire_next())
        clock.now += 3.1
        self.assertEqual(sched.acquire_next().id, "a")

    def test_overdue_community_beats_same_priority_one(self):
        sched, clock = self.make([("a", "A", 1), ("b", "B", 1)])
        sched.acquire_next(), sched.acquire_next()
        sched.report("b", 0)
        clock.now += 10
        sched.report("a", 0)
        clock.now += 500
        self.assertEqual(sched.acquire_next().id, "b")  # due earlier

    def test_disabled_communities_skipped_and_jitter_bounds(self):
        specs = [CommunityTarget(id="x", enabled=False), CommunityTarget(id="y")]
        clock = FakeClock()
        sched = CommunityScheduler(specs, hot_sec=100, cold_sec=100, jitter=0.2, clock=clock, rng=random.Random(1))
        self.assertEqual(len(sched), 1)
        for _ in range(20):
            sched.acquire_next()
            delay = sched.report("y", 1)
            self.assertTrue(80 <= delay <= 120)
            clock.now += 200


class ThroughputTests(unittest.TestCase):
    def test_deep_cold_after_k_empty_visits_and_reset(self):
        clock = FakeClock()
        sched = CommunityScheduler(targets(("a", "A", 0)), hot_sec=25, cold_sec=120, jitter=0, clock=clock,
                                   deep_cold_sec=600, deep_cold_after=3)
        self.assertEqual([sched.report("a", 0) for _ in range(3)], [120, 120, 600])
        self.assertEqual(sched.counts()["deep"], 1)
        self.assertEqual(sched.report("a", 1), 25)
        self.assertEqual(sched.report("a", 0), 120)

    def test_reload_500_communities_and_removal_in_flight(self):
        sched = CommunityScheduler([CommunityTarget(id="0")], jitter=0)
        sched.acquire_next()
        many = [CommunityTarget(id=i) for i in range(1, 501)]  # int ids, as unquoted YAML gives
        self.assertEqual(sched.update(many), (500, 1))
        sched.report("0", 3)  # removed while in flight: ignored
        sched.retry_soon("0")
        self.assertEqual((len(sched), sched.counts()["due"]), (500, 500))

    def test_seen_cache_expires(self):
        clock = FakeClock()
        seen = main_module.SeenCache(maxsize=2, ttl=10, clock=clock)
        self.assertEqual(seen.reserve(["1", "1", "2", "3"]), ["1", "2", "3"])
        self.assertEqual(len(seen), 2)
        clock.now += 11
        self.assertEqual(seen.reserve(["3"]), ["3"])
        self.assertEqual(len(seen), 1)


class MetricsTests(unittest.TestCase):
    def test_windows_and_format(self):
        clock = FakeClock(0)
        m = Metrics(clock=clock)
        m.items_new(12, "Design Sphere")
        m.items_new(5, "SE")
        m.items_sent(17)
        m.drops(Counter({"short_text": 2, "dup": 3, "reply": 1}))
        m.fetch_ok, m.fetch_fail, m.sent_ok, m.sent_fail = 4, 1, 3, 0
        self.assertAlmostEqual(m.items_per_sec(), 17 / 60)
        self.assertAlmostEqual(m.sent_per_sec(), 17 / 60)
        text = m.format(target=15, accounts_enabled=2, accounts_total=3)
        self.assertIn("new/sec(60s)=0.28 target=15", text)
        self.assertIn("fetch_ok=4 fetch_fail=1", text)
        self.assertIn("collector_ok=3 collector_fail=0", text)
        self.assertIn("short_text=2 too_old=0 nsfw=0 reply=1 dup=3", text)
        self.assertIn("top communities by new(60s): Design Sphere=12, SE=5", text)
        self.assertIn("accounts_enabled=2/3", text)
        clock.now += 61  # everything leaves the window
        self.assertEqual(m.items_per_sec(), 0.0)
        self.assertEqual(m.drops_window(), Counter())


# ------------------------------------------------------------------ pagination


def _shift_ids(data: dict, community_id: str, suffix: str) -> dict:
    """Copy of a recorded response with every tweet id replaced by id+suffix (ids stay self-consistent:
    rest_id == conversation_id_str), i.e. 'a different page' for the dedup. Test fixture only."""
    page = parse_timeline(data, community_id)
    text = json.dumps(data)
    for raw in sorted(page.tweets, key=lambda r: -len(r.rest_id)):
        text = text.replace(raw.rest_id, raw.rest_id + suffix)
    return json.loads(text)


def _with_cursor(data: dict, value: str | None) -> dict:
    data = copy.deepcopy(data)
    comm = data["data"]["community_results_by_rest_id"]["result"]
    for ins in comm["community_timeline"]["timeline"]["instructions"]:
        for entry in ins.get("entries") or []:
            content = entry.get("content") or {}
            if content.get("__typename") == "TimelineTimelineCursor" and content.get("cursor_type") == "Bottom":
                content["value"] = value
    return data


class FakeClient:
    """Stands in for XClient: serves queued pages per community and records (account, cursor)."""

    def __init__(self, pages: dict[str, list]):
        self.pages = {k: list(v) for k, v in pages.items()}
        self.calls: list[tuple[str, str, str | None]] = []
        self.gate: asyncio.Event | None = None
        self.concurrent_accounts: set[str] = set()
        self.overlaps: list[str] = []

    async def fetch_community_timeline(self, account, community_id, cursor=None, count=20):
        if account.id in self.concurrent_accounts:
            self.overlaps.append(account.id)
        self.concurrent_accounts.add(account.id)
        try:
            self.calls.append((account.id, community_id, cursor))
            await asyncio.sleep(0.01)
            queue = self.pages[community_id]
            item = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(item, Exception):
                raise item
            return FetchResult(data=item, status=200, rate_limit_remaining=99)
        finally:
            self.concurrent_accounts.discard(account.id)

    async def close(self):
        pass


@unittest.skipUnless((ROOT / "HAR").is_dir(), "HAR/ not present")
class PaginationAndWorkersTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.responses = dict(load_har_community_responses(str(ROOT / "HAR")))
        config = load_app_config(str(ROOT / "config.yaml"))
        config.filters = config.filters.model_copy(update={"max_age_seconds": 10**10})  # HAR tweets are old
        self.config = config
        self.cid = "1453877367030484992"

    def accounts(self, n: int) -> AccountManager:
        path = os.path.join(self.tmp.name, "accounts.json")
        cookies = [{"name": "auth_token", "value": "a"}, {"name": "ct0", "value": "b"}]
        Path(path).write_text(json.dumps([{"id": f"acc_{i + 1:03d}", "cookies": cookies} for i in range(n)]))
        return AccountManager.load(make_settings(account_cooldown_sec=0), path)

    def runner(self, n_accounts: int, fake: FakeClient, **settings) -> main_module.Runner:
        base = dict(dry_run=True, out_dir=self.tmp.name, account_cooldown_sec=0, community_page_delay_sec=0.0,
                    community_max_pages=3, community_interval_jitter=0.0)
        base.update(settings)
        runner = main_module.Runner(make_settings(**base), self.config, self.accounts(n_accounts), asyncio.Event())
        runner.client = fake
        return runner

    def test_cursor_pagination_follows_bottom_cursor_and_stops_early(self):
        p1 = _with_cursor(self.responses[self.cid], "CURSOR_1")
        p2 = _with_cursor(_shift_ids(self.responses[self.cid], self.cid, "7"), "CURSOR_2")
        p3 = _with_cursor(self.responses[self.cid], "CURSOR_3")  # same ids as page 1 -> 0 new -> early stop
        p4 = _with_cursor(_shift_ids(self.responses[self.cid], self.cid, "8"), "CURSOR_4")  # must never be requested
        fake = FakeClient({self.cid: [p1, p2, p3, p4]})
        runner = self.runner(1, fake, community_max_pages=5)

        async def go():
            state = await runner.manager.acquire()
            return await runner.visit(state, CommunityTarget(id=self.cid, name="Design Sphere"))

        with self.assertLogs("x_scraper", level="INFO") as logs:
            new = asyncio.run(go())
        self.assertEqual([c[2] for c in fake.calls], [None, "CURSOR_1", "CURSOR_2"])  # cursor goes into variables
        self.assertGreater(new, 30)
        joined = "\n".join(logs.output)
        self.assertIn("page=1/5 cursor=yes", joined)
        self.assertIn("page=2/5 cursor=yes", joined)
        self.assertIn("page=3/5", joined)
        self.assertIn("early stop after page 3/5", joined)
        self.assertEqual(runner.manager.states[0].in_use, False)

    def test_each_page_is_its_own_lease_and_rotates_accounts(self):
        pages = [_with_cursor(_shift_ids(self.responses[self.cid], self.cid, str(i)), f"C{i}") for i in range(1, 6)]
        for sticky in (False, True):
            fake = FakeClient({self.cid: list(pages)})
            runner = self.runner(3, fake, community_max_pages=3, page_sticky_account=sticky)

            async def go():
                state = await runner.manager.acquire()
                await runner.visit(state, CommunityTarget(id=self.cid))

            asyncio.run(go())
            used = [c[0] for c in fake.calls]
            self.assertEqual(len(used), 3)
            if sticky:
                self.assertEqual(len(set(used)), 1)  # PAGE_STICKY_ACCOUNT: the same account paginates
            else:
                self.assertEqual(used, ["acc_001", "acc_002", "acc_003"])  # fair queue: next page, next account
            self.assertTrue(all(not s.in_use for s in runner.manager.states))

    def test_max_pages_limit_and_no_cursor_stop(self):
        pages = [_with_cursor(_shift_ids(self.responses[self.cid], self.cid, str(i)), f"C{i}") for i in range(1, 6)]
        fake = FakeClient({self.cid: pages})
        runner = self.runner(1, fake, community_max_pages=2)

        async def go():
            state = await runner.manager.acquire()
            await runner.visit(state, CommunityTarget(id=self.cid))

        asyncio.run(go())
        self.assertEqual(len(fake.calls), 2)

        fake2 = FakeClient({self.cid: [_with_cursor(self.responses[self.cid], None)]})
        runner2 = self.runner(1, fake2)

        async def go2():
            state = await runner2.manager.acquire()
            await runner2.visit(state, CommunityTarget(id=self.cid))

        asyncio.run(go2())
        self.assertEqual(len(fake2.calls), 1)  # no bottom cursor -> single page

    def test_parallel_workers_use_distinct_accounts_and_scheduler_goes_cold(self):
        cid2 = "1699807431709041070"
        fake = FakeClient({
            self.cid: [self.responses[self.cid]],  # same ids forever: first visit new, then drained
            cid2: [self.responses[cid2]],
        })
        runner = self.runner(3, fake, community_max_pages=1, community_interval_hot_sec=0.05, community_interval_cold_sec=0.4)

        async def go():
            tasks = [asyncio.create_task(runner.worker(i)) for i in range(3)]
            await asyncio.sleep(0.8)
            runner.stop.set()
            await asyncio.gather(*tasks)

        with self.assertLogs("x_scraper", level="INFO") as logs:
            asyncio.run(go())
        self.assertEqual(fake.overlaps, [])  # no account ever used by two workers at once
        used = {c[0] for c in fake.calls}
        self.assertGreaterEqual(len(used), 2)
        joined = "\n".join(logs.output)
        self.assertIn("(hot)", joined)
        self.assertIn("(cold)", joined)  # after the community was drained the interval became cold
        self.assertTrue(all(not s.in_use for s in runner.manager.states))
        # cold interval 0.4 s: a drained community is visited far less often than a free-running loop would
        per_community = Counter(c[1] for c in fake.calls)
        self.assertLessEqual(max(per_community.values()), 4)

    def test_account_error_returns_community_soon_without_penalty(self):
        err = XHttpError(429, "Rate limit exceeded", rate_limit_reset=None)
        fake = FakeClient({self.cid: [err]})
        runner = self.runner(1, fake, community_retry_sec=0.0, rate_limit_backoff_sec=60)
        state = runner.manager.states[0]

        async def go():
            s = await runner.manager.acquire()
            return await runner.visit(s, CommunityTarget(id=self.cid))

        with self.assertLogs("x_scraper", level="WARNING"):
            self.assertEqual(asyncio.run(go()), 0)
        snap = runner.scheduler.snapshot()[0]
        self.assertEqual((snap["visits"], snap["in_flight"]), (0, False))  # community not penalised, due again
        self.assertEqual(state.fail_count, 1)  # 429 counts, but a rate-limited account is never disabled for it
        self.assertFalse(state.in_use)
        self.assertGreater(state.next_eligible_ts, state.last_used_ts + 100)  # long cooldown (>= 120 s), no hammering
        self.assertTrue(state.enabled)
        self.assertEqual(runner.metrics.fetch_fail, 1)

    def test_dry_run_writes_files_not_collector(self):
        fake = FakeClient({self.cid: [self.responses[self.cid]]})
        runner = self.runner(1, fake, community_max_pages=1, collector_url="http://127.0.0.1:1/never")

        async def go():
            s = await runner.manager.acquire()
            await runner.visit(s, CommunityTarget(id=self.cid))

        asyncio.run(go())
        files = list(Path(self.tmp.name).glob("dry_run_*.json"))
        self.assertEqual(len(files), 1)
        self.assertEqual(runner.metrics.sent_ok, 1)


if __name__ == "__main__":
    unittest.main()
