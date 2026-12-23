"""Offline smoke tests: no X access, no VPN. Run from the repo root:

    python -m unittest discover -s tests -v      (or: pytest tests -v)
"""
from __future__ import annotations

import asyncio
import base64
import dataclasses
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import main as main_module  # noqa: E402
from src import account_manager as am_module  # noqa: E402
from src import sender as sender_module  # noqa: E402
from src.account_manager import AccountManager  # noqa: E402
from src.client import (  # noqa: E402
    COMMUNITY_TIMELINE_URL,
    ProxyConnectionError,
    XAuthConfigError,
    XClient,
)
from src.collectors.community import parse_timeline  # noqa: E402
from src.config import Settings, load_app_config, load_settings  # noqa: E402
from src.mapper import Mapper  # noqa: E402
from src.models import Account  # noqa: E402
from src.proxy_sandbox import (  # noqa: E402
    SandboxState,
    assign_ports,
    build_singbox_config,
    parse_nodes,
)
from src.replay import load_har_community_responses  # noqa: E402
from src.sender import Sender  # noqa: E402
from src.subscription import decode_subscription, sync_nodes_file  # noqa: E402
from src.utils import mask_url  # noqa: E402

VLESS_WS = ("vless://11111111-2222-3333-4444-555555555555@a.example.com:443"
            "?security=tls&type=ws&path=%2Fws&host=a.example.com&sni=a.example.com&fp=chrome#node-001")
VLESS_REALITY = ("vless://11111111-2222-3333-4444-555555555555@b.example.com:443?security=reality&type=tcp"
                 "&flow=xtls-rprx-vision&pbk=PUBKEY&sid=ab12&sni=www.example.org&fp=chrome#node-002")
HY2 = "hysteria2://pa%24%24word@d.example.com:443?sni=d.example.com&insecure=1&obfs=salamander&obfs-password=xyz#node-003"
HY2_HOP = "hy2://pw@e.example.com:443,20000-30000?sni=e.example.com#node-004"
VLESS_XHTTP = "vless://u@f.example.com:443?security=tls&type=xhttp#unsupported"


def make_settings(**overrides) -> Settings:
    with mock.patch.dict(os.environ, {}, clear=False):
        base = load_settings(env_file=None)
    # tests run without gaps / cooldowns / state file unless a test asks for them explicitly
    defaults = dict(min_account_gap_sec=0.0, account_gap_jitter_sec=0.0, fail_cooldown_base_sec=0.0, account_state_file="",
                    url_dedup_mode="off")
    return dataclasses.replace(base, **{**defaults, **overrides})


class _Handler(BaseHTTPRequestHandler):
    routes: dict = {}
    received: list = []

    def log_message(self, *args):  # silence
        pass

    def _reply(self):
        status, body = self.routes.get(self.path.split("?")[0], (404, b""))
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._reply()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        self.received.append((self.path, self.headers.get("Content-Type"), self.rfile.read(length)))
        self._reply()


class LocalServer:
    def __enter__(self):
        handler = type("H", (_Handler,), {"routes": {}, "received": []})
        self.handler = handler
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


class UtilsTests(unittest.TestCase):
    def test_mask_url_hides_token(self):
        masked = mask_url("https://user:pw@sub.example.com/sub/AbCdEfGhIjKlMnOpQrSt?token=secret123&x=1")
        self.assertNotIn("secret123", masked)
        self.assertNotIn("AbCdEfGhIjKlMnOpQrSt", masked)
        self.assertNotIn("pw", masked.replace("sub.example.com", ""))
        self.assertIn("sub.example.com", masked)


class ProxySandboxTests(unittest.TestCase):
    def test_parse_and_singbox_config(self):
        nodes = parse_nodes([VLESS_WS, VLESS_REALITY, HY2, HY2_HOP, VLESS_XHTTP, HY2.replace("node-003", "node-001")])
        self.assertEqual([n.tag for n in nodes], ["node-001", "node-002", "node-003", "node-004", "node-001-2"])
        by_tag = {n.tag: n.outbound for n in nodes}
        self.assertEqual(by_tag["node-001"]["transport"], {"type": "ws", "path": "/ws", "headers": {"Host": "a.example.com"}})
        self.assertEqual(by_tag["node-002"]["tls"]["reality"]["public_key"], "PUBKEY")
        self.assertEqual(by_tag["node-003"]["password"], "pa$$word")
        self.assertEqual(by_tag["node-003"]["obfs"]["type"], "salamander")
        self.assertEqual(by_tag["node-004"]["server_port"], 443)
        self.assertEqual(by_tag["node-004"]["server_ports"], ["20000:30000"])

        ports = assign_ports([n.tag for n in nodes], {}, 12000)
        cfg = build_singbox_config(nodes, ports)
        self.assertEqual(len(cfg["inbounds"]), 5)
        self.assertEqual(cfg["inbounds"][0]["listen"], "127.0.0.1")
        self.assertEqual(cfg["inbounds"][0]["listen_port"], 12000)
        self.assertEqual(cfg["route"]["rules"][1], {"inbound": ["in-node-002"], "outbound": "node-002"})

    def test_ports_are_stable_when_subscription_reorders(self):
        first = assign_ports(["a", "b", "c"], {}, 12000)
        again = assign_ports(["c", "x", "a", "b"], dict(first), 12000)
        self.assertEqual({k: again[k] for k in "abc"}, first)
        self.assertEqual(again["x"], 12003)


class SubscriptionTests(unittest.TestCase):
    def test_decode_variants(self):
        text = "\n".join([VLESS_WS, "garbage", HY2, VLESS_WS])
        std = base64.b64encode(text.encode()).decode()
        url_safe = base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")
        for body in (std, url_safe, text):
            self.assertEqual(decode_subscription(body), [VLESS_WS, HY2])

    def test_sync_writes_nodes_and_falls_back(self):
        with LocalServer() as srv, tempfile.TemporaryDirectory() as tmp:
            nodes_file = os.path.join(tmp, "nodes.txt")
            body = base64.b64encode("\n".join([VLESS_WS, HY2]).encode())
            srv.handler.routes["/sub"] = (200, body)
            url = f"{srv.base}/sub?token=SUPERSECRETTOKEN"
            res = sync_nodes_file(url, nodes_file)
            self.assertEqual((res.status, res.count), ("updated", 2))
            self.assertEqual(sync_nodes_file(url, nodes_file).status, "unchanged")
            self.assertEqual(Path(nodes_file).read_text().split(), [VLESS_WS, HY2])

            srv.handler.routes["/sub"] = (500, b"boom")
            self.assertEqual(sync_nodes_file(url, nodes_file).status, "fallback")

            os.unlink(nodes_file)
            with self.assertRaises(Exception) as ctx:
                sync_nodes_file(url, nodes_file)
            self.assertNotIn("SUPERSECRETTOKEN", str(ctx.exception))

    def test_empty_url_requires_local_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            nodes_file = os.path.join(tmp, "nodes.txt")
            with self.assertRaises(Exception):
                sync_nodes_file("", nodes_file)
            Path(nodes_file).write_text(VLESS_WS + "\n")
            self.assertEqual(sync_nodes_file("", nodes_file).status, "skipped")


@unittest.skipUnless((ROOT / "HAR").is_dir(), "HAR/ not present")
class HarMappingTests(unittest.TestCase):
    def setUp(self):
        self.responses = load_har_community_responses(str(ROOT / "HAR"))
        self.config = load_app_config(str(ROOT / "config.yaml"))

    def test_har_responses_found(self):
        self.assertEqual({cid for cid, _ in self.responses}, {"1453877367030484992", "1699807431709041070"})

    def test_mapping_uses_only_response_values(self):
        mapper = Mapper(self.config.filters)
        total = 0
        for cid, data in self.responses:
            page = parse_timeline(data, cid)
            self.assertIsNotNone(page.cursor_bottom)
            rest_ids = {r.rest_id for r in page.tweets}
            for raw in page.tweets:
                item, reason = mapper.map(raw, ignore_age=True)
                if item is None:
                    self.assertIn(reason, {"short_text", "nsfw", "empty_text"})
                    continue
                total += 1
                self.assertIn(item["external_id"], rest_ids)
                self.assertEqual(item["url"], f"https://x.com/{item['username']}/status/{item['external_id']}")
                self.assertRegex(item["created_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
                self.assertTrue(item["content"].startswith(raw.text))
                self.assertNotIn("raw" + "_content", item)
                self.assertEqual(item["source"], f"community:{cid}")
                self.assertNotIn("language", item)
                self.assertEqual(item["author"], raw.user_rest_id or raw.screen_name)
                self.assertNotRegex(item["author"], r"^[0-9a-f]{40}$")
        self.assertGreater(total, 30)

    def test_author_falls_back_to_screen_name(self):
        cid, data = self.responses[0]
        raw = dataclasses.replace(parse_timeline(data, cid).tweets[0], user_rest_id=None)
        item, _ = Mapper(self.config.filters).map(raw, ignore_age=True)
        self.assertEqual(item["author"], raw.screen_name)

    def test_age_filter(self):
        cid, data = self.responses[0]
        raw = parse_timeline(data, cid).tweets[0]
        mapper = Mapper(self.config.filters)
        far_future = raw.created_at_ms + (self.config.filters.max_age_seconds + 1) * 1000
        self.assertEqual(mapper.map(raw, now_ms=far_future)[1], "too_old")
        self.assertIsNotNone(mapper.map(raw, now_ms=raw.created_at_ms + 1000)[0])

    def test_dry_run_replay_end_to_end_writes_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = make_settings(dry_run=True, out_dir=tmp, har_dir=str(ROOT / "HAR"),
                                     collector_url="http://127.0.0.1:1/never")
            manager = AccountManager.load(settings, path=os.path.join(tmp, "missing.json"))
            self.assertEqual(manager.usable_count(), 0)
            runner = main_module.Runner(settings, self.config, manager, asyncio.Event())
            rc = asyncio.run(main_module.run_replay(runner))
            self.assertEqual(rc, 0)
            files = sorted(Path(tmp).glob("dry_run_*.json"))
            self.assertEqual(len(files), 2)
            items = [i for f in files for i in json.loads(f.read_text())]
            self.assertGreater(len(items), 30)
            self.assertFalse(any("language" in item for item in items))
            for item in items:
                self.assertNotRegex(item["author"], r"^[0-9a-f]{40}$")

    def test_request_variables_match_har_byte_for_byte(self):
        har = json.loads((ROOT / "HAR" / "1453877367030484992").read_text())
        entry = next(e for e in har["log"]["entries"] if "communityTimelineQuery" in e["request"]["url"])
        har_vars = urllib.parse.parse_qs(urllib.parse.urlsplit(entry["request"]["url"]).query)["variables"][0]
        self.assertEqual(XClient.build_variables("1453877367030484992", None, 20), har_vars)
        self.assertTrue(entry["request"]["url"].startswith(COMMUNITY_TIMELINE_URL))


class AccountManagerTests(unittest.TestCase):
    def test_sticky_binding_persisted_and_unknown_fields_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "accounts.json")
            cookies = [{"name": "auth_token", "value": "a"}, {"name": "ct0", "value": "b"}]
            Path(path).write_text(json.dumps([
                {"id": "acc_001", "cookies": cookies, "user_agent": "UA", "note": "keep me", "enabled": True},
                {"id": "acc_002", "cookies": cookies, "user_agent": "UA", "enabled": True},
                {"id": "acc_003", "cookies": [{"name": "auth_token", "value": "..."}], "enabled": True},
            ]))
            nodes = parse_nodes([VLESS_WS, VLESS_REALITY, HY2])
            ports = assign_ports([n.tag for n in nodes], {}, 12000)
            sandbox = SandboxState(nodes=nodes, ports=ports, config_changed=False)
            settings = make_settings(singbox_enabled=True)

            async def all_alive(ports_list, *a, **kw):
                return set(ports_list)

            with mock.patch.object(am_module, "probe_ports", all_alive):
                manager = AccountManager.load(settings, path)
                self.assertEqual(manager.usable_count(), 2)  # acc_003 has placeholder cookies
                asyncio.run(manager.bind_proxies(sandbox))
                saved = json.loads(Path(path).read_text())
                self.assertEqual(saved[0]["proxy"], "socks5://127.0.0.1:12000")
                self.assertEqual(saved[0]["node_tag"], "node-001")
                self.assertEqual(saved[1]["node_tag"], "node-002")
                self.assertEqual(saved[0]["note"], "keep me")
                self.assertNotIn("proxy", saved[2])

                manager2 = AccountManager.load(settings, path)
                asyncio.run(manager2.bind_proxies(sandbox))
                self.assertEqual(json.loads(Path(path).read_text()), saved)  # nothing re-assigned

    def test_fail_count_disables_and_other_accounts_continue(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "accounts.json")
            cookies = [{"name": "auth_token", "value": "a"}, {"name": "ct0", "value": "b"}]
            Path(path).write_text(json.dumps([{"id": "a1", "cookies": cookies}, {"id": "a2", "cookies": cookies}]))
            settings = make_settings(max_fails_before_disable=2, account_cooldown_sec=0)
            manager = AccountManager.load(settings, path)
            dead, alive = manager.states

            async def scenario():
                for _ in range(2):
                    dead.in_use = True
                    manager.mark_fail(dead, "bad cookies")
                alive.in_use = True
                manager.mark_ok(alive)
                picked = []
                for _ in range(2):
                    state = await manager.acquire()
                    picked.append(state.id)
                    manager.mark_ok(state)
                return picked

            # the disabled account is never handed out again, the healthy one keeps rotating
            self.assertEqual(asyncio.run(scenario()), ["a2", "a2"])
            self.assertFalse(dead.enabled)
            self.assertTrue(alive.enabled)
            self.assertEqual(manager.usable_count(), 1)


class ClientTests(unittest.TestCase):
    def _account(self, **kw):
        base = dict(id="acc", cookies=[{"name": "auth_token", "value": "AT"}, {"name": "ct0", "value": "CSRF"}],
                    user_agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/159.0.0.0 Safari/537.36")
        base.update(kw)
        return Account(**base)

    def test_headers(self):
        client = XClient(make_settings(x_bearer_token="TOKEN"))
        h = client.build_headers(self._account())
        self.assertEqual(h["x-csrf-token"], "CSRF")
        self.assertEqual(h["cookie"], "auth_token=AT; ct0=CSRF")
        self.assertEqual(h["authorization"], "Bearer TOKEN")
        self.assertEqual(h["x-twitter-auth-type"], "OAuth2Session")
        self.assertEqual(len(h["x-client-transaction-id"]), 94)
        self.assertEqual(h["sec-ch-ua-platform"], '"Linux"')
        self.assertNotEqual(h["x-client-transaction-id"], client.build_headers(self._account())["x-client-transaction-id"])

    def test_missing_authorization_or_cookies(self):
        with self.assertRaises(XAuthConfigError):
            XClient(make_settings(x_bearer_token="")).build_headers(self._account())
        with self.assertRaises(XAuthConfigError):
            XClient(make_settings(x_bearer_token="T")).build_headers(self._account(cookies=[]))

    def test_dead_proxy_raises_proxy_error(self):
        settings = make_settings(x_bearer_token="T", request_timeout=5)
        client = XClient(settings)

        async def go():
            try:
                await client.fetch_community_timeline(self._account(proxy="socks5://127.0.0.1:1"), "1")
            finally:
                await client.close()

        with self.assertRaises(ProxyConnectionError):
            asyncio.run(go())


class SenderTests(unittest.TestCase):
    def test_posts_json_array_and_reports_errors(self):
        items = [{"external_id": "1"}, {"external_id": "2"}]
        with LocalServer() as srv, mock.patch.object(sender_module, "RETRY_DELAYS", (0.0, 0.0)):
            srv.handler.routes["/store_items"] = (200, b"{}")
            sender = Sender(make_settings(dry_run=False, collector_url=f"{srv.base}/store_items"))

            async def go():
                ok = await sender.send(items)
                srv.handler.routes["/store_items"] = (500, b"nope")
                bad = await sender.send(items)
                srv.handler.routes["/store_items"] = (400, b"bad")
                bad4 = await sender.send(items)
                await sender.close()
                return ok, bad, bad4

            ok, bad, bad4 = asyncio.run(go())
            self.assertTrue(ok.ok)
            self.assertEqual(ok.status, 200)
            path, ctype, body = srv.handler.received[0]
            self.assertEqual(path, "/store_items")
            self.assertEqual(ctype, "application/json")
            self.assertEqual(json.loads(body), items)
            self.assertFalse(bad.ok)
            self.assertEqual(bad.status, 500)
            self.assertEqual(len(srv.handler.received), 1 + 3 + 1)  # 5xx retried twice, 4xx not retried
            self.assertFalse(bad4.ok)


if __name__ == "__main__":
    unittest.main()
