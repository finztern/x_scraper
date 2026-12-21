"""Offline tests for the login tool helpers (no browser, no network)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import profiles as P  # noqa: E402


def make_profile(root: Path) -> None:
    (root / "Default" / "Network").mkdir(parents=True)
    (root / "Default" / "Network" / "Cookies").write_bytes(b"c" * 100)
    (root / "Default" / "Local Storage").mkdir()
    (root / "Default" / "Local Storage" / "leveldb").write_bytes(b"l" * 50)
    (root / "Default" / "Preferences").write_text("{}")
    (root / "Default" / "Cache" / "Cache_Data").mkdir(parents=True)
    (root / "Default" / "Cache" / "Cache_Data" / "f_000001").write_bytes(b"x" * 5000)
    (root / "Default" / "Code Cache" / "js").mkdir(parents=True)
    (root / "Default" / "Code Cache" / "js" / "a").write_bytes(b"x" * 3000)
    (root / "Default" / "Service Worker" / "CacheStorage").mkdir(parents=True)
    (root / "Default" / "Service Worker" / "CacheStorage" / "b").write_bytes(b"x" * 2000)
    (root / "Default" / "Service Worker" / "Database").mkdir(parents=True)
    (root / "Default" / "Service Worker" / "Database" / "db").write_bytes(b"d" * 10)
    (root / "GrShaderCache").mkdir()
    (root / "GrShaderCache" / "s").write_bytes(b"x" * 4000)
    (root / "Crashpad" / "reports").mkdir(parents=True)
    (root / "Crashpad" / "reports" / "r").write_bytes(b"x" * 1000)


class AccountsFileTests(unittest.TestCase):
    def test_upsert_creates_and_preserves_other_fields_and_accounts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "accounts" / "accounts.json"
            self.assertTrue(P.upsert_account(path, "acc_001", {"cookies": [], "enabled": True}))
            P.upsert_account(path, "acc_002", {"proxy": "socks5://127.0.0.1:12001", "node_tag": "n1", "note": "keep"})
            self.assertFalse(P.upsert_account(path, "acc_002", {"user_agent": "UA", "enabled": True}))
            data = json.loads(path.read_text())
            self.assertEqual([a["id"] for a in data], ["acc_001", "acc_002"])
            second = data[1]
            self.assertEqual((second["proxy"], second["node_tag"], second["note"], second["user_agent"]),
                             ("socks5://127.0.0.1:12001", "n1", "keep", "UA"))  # sticky binding + unknown fields survive

    def test_account_id_validation_blocks_path_traversal(self):
        for bad in ("", "../x", "a/b", ".hidden", "a b", "x" * 80):
            with self.assertRaises(ValueError):
                P.validate_account_id(bad)
        self.assertEqual(P.validate_account_id("acc_003"), "acc_003")


class CookieAndMetaTests(unittest.TestCase):
    def test_filter_x_cookies_keeps_only_x_domains_and_dedups(self):
        raw = [
            {"name": "auth_token", "value": "A", "domain": ".x.com", "path": "/", "expires": 1.0, "secure": True, "httpOnly": True, "sameSite": "None"},
            {"name": "auth_token", "value": "OLD", "domain": ".twitter.com", "path": "/"},
            {"name": "ct0", "value": "C", "domain": ".x.com", "path": "/"},
            {"name": "evil", "value": "1", "domain": ".example.com", "path": "/"},
            {"name": "g", "value": "1", "domain": "api.x.com", "path": "/"},
            {"name": "notx", "value": "1", "domain": "notx.com", "path": "/"},
        ]
        out = P.filter_x_cookies(raw)
        self.assertEqual({c["name"] for c in out}, {"auth_token", "ct0", "g"})
        self.assertEqual(next(c for c in out if c["name"] == "auth_token")["value"], "A")
        self.assertNotIn("sameSite", out[0])
        self.assertTrue(P.has_login_cookies(out))
        self.assertFalse(P.has_login_cookies([c for c in out if c["name"] != "ct0"]))

    def test_accept_language(self):
        self.assertEqual(P.accept_language_from(["en-US", "en"]), "en-US,en;q=0.9")
        self.assertEqual(P.accept_language_from(["ru-RU", "ru", "en-US", "en"]), "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7")
        self.assertEqual(P.accept_language_from([]), "en-US,en;q=0.9")

    def test_pick_impersonate_matches_chrome_major(self):
        from curl_cffi.requests import BrowserType

        avail = [b.value for b in BrowserType]
        ua = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{}.0.0.0 Safari/537.36"
        self.assertEqual(P.pick_impersonate(ua.format(142), avail), "chrome142")
        self.assertEqual(P.pick_impersonate(ua.format(148), avail), "chrome146")  # highest known <= 148
        self.assertEqual(P.pick_impersonate(ua.format(98), avail), "chrome")  # nothing that old
        self.assertEqual(P.pick_impersonate("Mozilla/5.0 Firefox/130.0", avail), "chrome")

    def test_sanitize_fingerprint_allowlist_and_size(self):
        probe = {"userAgent": "u" * 1000, "cookieSecret": "x", "languages": ["en"] * 50,
                 "uaData": {"brands": [], "high": {"fullVersionList": [{"brand": "b" * 100}] * 20 * 5}}}
        fp = P.sanitize_fingerprint(probe)
        self.assertNotIn("cookieSecret", fp)
        self.assertEqual(len(fp["userAgent"]), 300)
        self.assertEqual(len(fp["languages"]), 20)


class ProfileCleanupTests(unittest.TestCase):
    def test_clean_removes_caches_keeps_login_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            prof = Path(tmp) / "acc_001"
            make_profile(prof)
            before = P.dir_size(prof)
            freed, removed = P.clean_profile(prof, dry_run=True)
            self.assertEqual(P.dir_size(prof), before)  # dry run deletes nothing
            self.assertGreater(freed, 14000)
            freed, removed = P.clean_profile(prof)
            self.assertEqual(P.dir_size(prof), before - freed)
            self.assertEqual(P.dir_size(prof), 100 + 50 + 2 + 10)  # Cookies + leveldb + Preferences + SW Database
            for gone in ("Default/Cache", "Default/Code Cache", "GrShaderCache", "Crashpad", "Default/Service Worker/CacheStorage"):
                self.assertFalse((prof / gone).exists(), gone)
            self.assertTrue((prof / "Default" / "Network" / "Cookies").exists())
            self.assertTrue((prof / "Default" / "Local Storage" / "leveldb").exists())
            self.assertEqual(P.clean_profile(prof), (0, []))  # idempotent

    def test_orphans_and_wipe(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("acc_001", "acc_gone"):
                make_profile(Path(tmp) / name)
            orphans = P.find_orphan_profiles(tmp, {"acc_001"})
            self.assertEqual([p.name for p in orphans], ["acc_gone"])
            self.assertGreater(P.wipe_profile(orphans[0]), 0)
            self.assertFalse(orphans[0].exists())
            self.assertTrue((Path(tmp) / "acc_001").exists())


class CliTests(unittest.TestCase):
    def run_cli(self, *args, cwd):
        env = {**os.environ, "ACCOUNTS_FILE": "", "ACCOUNT_STATE_FILE": ""}
        return subprocess.run([sys.executable, str(ROOT / "scripts" / args[0]), *args[1:]], cwd=cwd, env=env,
                              capture_output=True, text=True, timeout=60)

    def test_login_requires_proxy_or_direct_and_valid_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            acc = os.path.join(tmp, "accounts.json")
            Path(acc).write_text(json.dumps([{"id": "acc_001", "cookies": []}]))
            r = self.run_cli("login_account.py", "--id", "acc_001", "--accounts", acc, cwd=tmp)
            self.assertEqual(r.returncode, 2)
            self.assertIn("no proxy yet", r.stderr)
            r = self.run_cli("login_account.py", "--id", "../evil", "--accounts", acc, cwd=tmp)
            self.assertEqual(r.returncode, 2)
            self.assertIn("bad account id", r.stderr)

    def test_profiles_clean_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            acc = os.path.join(tmp, "accounts.json")
            Path(acc).write_text(json.dumps([{"id": "acc_001"}]))
            prof = Path(tmp) / "profiles"
            make_profile(prof / "acc_001")
            make_profile(prof / "acc_gone")
            r = self.run_cli("profiles_clean.py", "--accounts", acc, "--profiles-dir", str(prof), "--dry-run", cwd=tmp)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("ORPHAN", r.stdout)
            self.assertTrue((prof / "acc_001" / "Default" / "Cache").exists())  # dry run
            r = self.run_cli("profiles_clean.py", "--accounts", acc, "--profiles-dir", str(prof), "--prune-orphans", cwd=tmp)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertFalse((prof / "acc_gone").exists())
            self.assertFalse((prof / "acc_001" / "Default" / "Cache").exists())
            self.assertTrue((prof / "acc_001" / "Default" / "Network" / "Cookies").exists())


class LoginFlowWithFakeBrowserTests(unittest.TestCase):
    """login_account.main() against a fake Playwright: checks what gets written, no real browser."""

    UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"

    def run_main(self, tmp: str, argv: list[str]):
        import contextlib
        import importlib.util
        import io
        import types
        from unittest import mock

        launched: dict = {}
        probe = {"userAgent": self.UA, "languages": ["ru-RU", "ru"], "language": "ru-RU", "timezone": "Europe/Berlin",
                 "platform": "Linux x86_64", "hardwareConcurrency": 8, "screen": {"width": 1920, "height": 1080},
                 "viewport": {"width": 1280, "height": 720}, "secret_extra": "must not be saved"}
        cookies = [
            {"name": "auth_token", "value": "AT", "domain": ".x.com", "path": "/", "expires": 1.0, "secure": True, "httpOnly": True},
            {"name": "ct0", "value": "CT", "domain": ".x.com", "path": "/", "expires": 1.0, "secure": True, "httpOnly": False},
            {"name": "other", "value": "z", "domain": ".example.com", "path": "/"},
        ]

        class Page:
            url = "https://x.com/home"

            def goto(self, *a, **k): pass
            def wait_for_timeout(self, ms): pass
            def evaluate(self, js): return probe

        class Ctx:
            def __init__(self, user_data_dir):
                self.pages = [Page()]
                self.dir = Path(user_data_dir)

            def cookies(self, urls=None): return cookies

            def close(self):  # the browser leaves caches behind
                (self.dir / "Default" / "Cache").mkdir(parents=True, exist_ok=True)
                (self.dir / "Default" / "Cache" / "f").write_bytes(b"x" * 4096)
                (self.dir / "Default" / "Network").mkdir(parents=True, exist_ok=True)
                (self.dir / "Default" / "Network" / "Cookies").write_bytes(b"c" * 10)

        class Chromium:
            def launch_persistent_context(self, user_data_dir, **options):
                launched.update(options, user_data_dir=user_data_dir)
                return Ctx(user_data_dir)

        class PW:
            chromium = Chromium()
            def __enter__(self): return self
            def __exit__(self, *a): return False

        sync_api = types.ModuleType("playwright.sync_api")
        sync_api.sync_playwright = lambda: PW()
        sync_api.Error = type("Error", (Exception,), {})
        pkg = types.ModuleType("playwright")
        pkg.sync_api = sync_api
        spec = importlib.util.spec_from_file_location("login_account_under_test", ROOT / "scripts" / "login_account.py")
        mod = importlib.util.module_from_spec(spec)
        out = io.StringIO()
        env = {"ACCOUNT_STATE_FILE": "", "PROFILES_DIR": os.path.join(tmp, "profiles")}
        with mock.patch.dict(sys.modules, {"playwright": pkg, "playwright.sync_api": sync_api}), \
                mock.patch.dict(os.environ, env), mock.patch.object(sys, "argv", ["login_account.py", *argv]), \
                contextlib.redirect_stdout(out):
            spec.loader.exec_module(mod)
            code = mod.main()
        return code, launched, out.getvalue()

    def test_login_writes_cookies_metadata_keeps_binding_and_cleans_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            acc = os.path.join(tmp, "accounts.json")
            Path(acc).write_text(json.dumps([
                {"id": "acc_001", "proxy": "socks5://127.0.0.1:12001", "node_tag": "node-1", "cookies": [], "note": "keep"},
                {"id": "acc_002", "cookies": []},
            ]))
            code, launched, out = self.run_main(tmp, ["--id", "acc_001", "--accounts", acc])
            self.assertEqual(code, 0)
            self.assertEqual(launched["proxy"], {"server": "socks5://127.0.0.1:12001"})  # login IP = sticky scrape IP
            self.assertIn("--enable-automation", launched["ignore_default_args"])
            self.assertFalse(launched["headless"])
            data = json.loads(Path(acc).read_text())
            a1, a2 = data
            self.assertEqual((a1["proxy"], a1["node_tag"], a1["note"]), ("socks5://127.0.0.1:12001", "node-1", "keep"))
            self.assertEqual(a2, {"id": "acc_002", "cookies": []})  # other accounts untouched
            self.assertEqual({c["name"] for c in a1["cookies"]}, {"auth_token", "ct0"})  # example.com cookie dropped
            self.assertEqual(a1["user_agent"], self.UA)
            self.assertEqual(a1["accept_language"], "ru-RU,ru;q=0.9")
            self.assertEqual((a1["client_language"], a1["timezone"]), ("ru", "Europe/Berlin"))
            self.assertEqual(a1["impersonate"], "chrome142")
            self.assertNotIn("secret_extra", a1["fingerprint"])
            self.assertEqual(a1["fingerprint"]["screen"]["width"], 1920)
            self.assertTrue(a1["enabled"] and a1["login_at"].endswith("Z"))
            self.assertNotIn("AT", out)  # cookie values are never printed
            prof = Path(tmp) / "profiles" / "acc_001"
            self.assertFalse((prof / "Default" / "Cache").exists())  # caches removed
            self.assertTrue((prof / "Default" / "Network" / "Cookies").exists())  # login kept
            # second run reuses the saved viewport / timezone / locale
            code, launched, _ = self.run_main(tmp, ["--id", "acc_001", "--accounts", acc])
            self.assertEqual((launched["timezone_id"], launched["locale"]), ("Europe/Berlin", "ru-RU"))
            self.assertEqual(launched["viewport"], {"width": 1280, "height": 720})

    def test_wipe_after_removes_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            acc = os.path.join(tmp, "accounts.json")
            code, _, _ = self.run_main(tmp, ["--id", "acc_009", "--accounts", acc, "--direct", "--wipe-after"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(Path(acc).read_text())[0]["id"], "acc_009")  # created
            self.assertFalse((Path(tmp) / "profiles" / "acc_009").exists())


if __name__ == "__main__":
    unittest.main()
