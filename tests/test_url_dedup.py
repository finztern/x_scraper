"""Offline tests for Module 5 (URL-dedup): the HTTP session is mocked."""
from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import orjson

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import main as main_module  # noqa: E402
from src.account_manager import AccountManager  # noqa: E402
from src.config import load_app_config, load_settings  # noqa: E402
from src.metrics import Metrics  # noqa: E402
from src.replay import load_har_community_responses  # noqa: E402
from src.sender import SendResult  # noqa: E402
from src.url_dedup import UrlDedup, parse_duplicates  # noqa: E402
from tests.test_smoke import make_settings  # noqa: E402

U1 = "https://x.com/a/status/1"
U2 = "https://x.com/b/status/2"


class FakeResponse:
    def __init__(self, status: int, body):
        self.status_code = status
        self.content = orjson.dumps(body)


class FakeSession:
    def __init__(self, reply):
        self.reply = reply  # callable(urls) -> FakeResponse, or raises
        self.calls: list[tuple[str, list[str]]] = []

    async def post(self, url, data=None, **kwargs):
        urls = orjson.loads(data)["urls"]
        self.calls.append((url, urls))
        return self.reply(urls)

    async def close(self):
        pass


def timeout(urls):
    raise TimeoutError("timed out")


def make(reply, clock=None, **overrides):
    overrides.setdefault("url_dedup_mode", "enforce")
    metrics = Metrics()
    dedup = UrlDedup(make_settings(**overrides), metrics, **({"clock": clock} if clock else {}))
    dedup._session = FakeSession(reply)
    return dedup, metrics


class ParseTests(unittest.TestCase):
    def test_known_shapes(self):
        for body in ([U1], {"duplicates": [U1]}, {"duplicate_urls": [U1]}, {"result": [U1, 5]}):
            self.assertEqual(parse_duplicates(body), {U1})
        self.assertEqual(parse_duplicates({"duplicates": []}), set())

    def test_unknown_shape(self):
        for body in ({"ok": True}, "x", None):
            self.assertIsNone(parse_duplicates(body))

    def test_default_mode_is_enforce(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            self.assertEqual(load_settings(env_file=None).url_dedup_mode, "enforce")


class ClientTests(unittest.TestCase):
    def test_off_does_not_call(self):
        dedup, _ = make(timeout, url_dedup_mode="off")
        self.assertEqual(asyncio.run(dedup.find_duplicates([U1])), set())
        self.assertEqual(dedup._session.calls, [])

    def test_batches_and_cache_hit(self):
        dedup, metrics = make(lambda urls: FakeResponse(200, {"duplicates": [U1 + "/"]}), url_dedup_batch=1)
        self.assertEqual(asyncio.run(dedup.find_duplicates([U1, U2])), {U1})
        self.assertEqual(len(dedup._session.calls), 2)
        self.assertTrue(dedup._session.calls[0][0].endswith("/v1/check"))
        self.assertEqual(asyncio.run(dedup.find_duplicates([U1])), {U1})
        self.assertEqual(len(dedup._session.calls), 2)
        self.assertEqual((metrics.url_dedup_checked, metrics.url_dedup_dup, metrics.url_dedup_cache_hits), (2, 2, 1))

    def test_cache_ttl(self):
        now = [0.0]
        dedup, _ = make(lambda urls: FakeResponse(200, [U1]), clock=lambda: now[0], url_dedup_ttl_sec=10)
        asyncio.run(dedup.find_duplicates([U1]))
        now[0] = 11.0
        asyncio.run(dedup.find_duplicates([U1]))
        self.assertEqual(len(dedup._session.calls), 2)

    def test_errors_fail_open(self):
        for reply in (timeout, lambda urls: FakeResponse(503, []), lambda urls: FakeResponse(200, {"x": 1})):
            dedup, metrics = make(reply)
            self.assertEqual(asyncio.run(dedup.find_duplicates([U1])), set())
            self.assertEqual((metrics.url_dedup_errors, metrics.url_dedup_checked), (1, 0))


class PipelineTests(unittest.TestCase):
    def run_page(self, mode, reply):
        with tempfile.TemporaryDirectory() as tmp:
            settings = make_settings(url_dedup_mode=mode, dry_run=True, out_dir=tmp, accounts_file=f"{tmp}/a.json")
            config = load_app_config(str(ROOT / "config.yaml"))
            wanted = {c.id: c for c in config.enabled_communities()}
            cid, data = next(r for r in load_har_community_responses(str(ROOT / "HAR")) if r[0] in wanted)

            async def go():
                runner = main_module.Runner(settings, config, AccountManager.load(settings), asyncio.Event())
                runner.url_dedup._session = FakeSession(reply)
                sent: list[dict] = []

                async def send(items, label="batch"):
                    sent.extend(items)
                    return SendResult(ok=True, count=len(items))

                runner.sender.send = send
                stats = await runner.process_page(None, wanted[cid], data, "har", None, ignore_age=True)
                return runner, stats, sent

            return asyncio.run(go())

    @staticmethod
    def first_is_dup(urls):
        return FakeResponse(200, {"duplicates": urls[:1]})

    def test_enforce_drops(self):
        runner, stats, sent = self.run_page("enforce", self.first_is_dup)
        self.assertEqual(len(sent), stats.new - 1)
        self.assertEqual(runner.metrics.drops_window()["url_dedup"], 1)
        self.assertEqual(len(runner.seen), stats.new)

    def test_shadow_sends_all(self):
        runner, stats, sent = self.run_page("shadow", self.first_is_dup)
        self.assertEqual(len(sent), stats.new)
        self.assertEqual(runner.metrics.url_dedup_dup, 1)
        self.assertNotIn("url_dedup", runner.metrics.drops_window())

    def test_off_and_timeout_send_all(self):
        for mode in ("off", "enforce"):
            _, stats, sent = self.run_page(mode, timeout)
            self.assertGreater(stats.new, 0)
            self.assertEqual(len(sent), stats.new)


if __name__ == "__main__":
    unittest.main()
