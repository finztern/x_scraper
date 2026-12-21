#!/usr/bin/env python3
"""Log an X account in by hand in a real browser window; the tool then writes cookies + browser metadata to accounts.json.

Playwright is used ONLY here (optional dependency, requirements-login.txt). main.py / the scraper never import it and
keep working over plain HTTP (curl_cffi) with what this tool saved.

    pip install -r requirements-login.txt && playwright install chromium
    python scripts/login_account.py --id acc_003                # proxy = the account's sticky proxy from accounts.json
    python scripts/login_account.py --id acc_003 --proxy socks5://127.0.0.1:12003
    python scripts/login_account.py --id acc_003 --direct       # explicitly no proxy (not recommended)

You type the login / password / 2FA yourself (no credentials are stored or automated). When auth_token + ct0 appear the
window closes and accounts.json gets for that account: cookies (x.com / twitter.com only), user_agent, accept_language,
client_language, timezone, impersonate (curl_cffi TLS profile matching the browser's Chrome version) and `fingerprint`
(what the browser reported about itself, a few KB). Run it while main.py is STOPPED (the scraper keeps its own copy of
accounts.json in memory).

The browser profile (profiles/<id>/) keeps the login so a re-login is quick; caches are deleted after every run, so it
stays small. --wipe-after deletes the profile too (cookies are already in accounts.json).
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.config import load_settings  # noqa: E402
from src.profiles import (  # noqa: E402
    accept_language_from,
    clean_profile,
    dir_size,
    filter_x_cookies,
    find_account,
    fmt_size,
    has_login_cookies,
    load_accounts,
    pick_impersonate,
    sanitize_fingerprint,
    upsert_account,
    validate_account_id,
    wipe_profile,
)

LOGIN_URL = "https://x.com/i/flow/login"
HOME_URL = "https://x.com/home"

PROBE_JS = """
async () => {
  const n = navigator;
  const out = {
    userAgent: n.userAgent, languages: Array.from(n.languages || []), language: n.language, platform: n.platform,
    hardwareConcurrency: n.hardwareConcurrency, deviceMemory: n.deviceMemory ?? null,
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    screen: {width: screen.width, height: screen.height, availWidth: screen.availWidth, availHeight: screen.availHeight,
             colorDepth: screen.colorDepth, dpr: window.devicePixelRatio},
    viewport: {width: window.innerWidth, height: window.innerHeight},
  };
  try {
    const u = n.userAgentData;
    if (u) {
      out.uaData = {brands: u.brands, mobile: u.mobile, platform: u.platform};
      out.uaData.high = await u.getHighEntropyValues(['platformVersion', 'architecture', 'bitness', 'fullVersionList']);
    }
  } catch (e) {}
  try {
    const gl = document.createElement('canvas').getContext('webgl');
    const ext = gl && gl.getExtension('WEBGL_debug_renderer_info');
    if (ext) out.webgl = {vendor: gl.getParameter(ext.UNMASKED_VENDOR_WEBGL), renderer: gl.getParameter(ext.UNMASKED_RENDERER_WEBGL)};
  } catch (e) {}
  return out;
}
"""

# keeps the profile small while the browser runs (the rest is removed afterwards by clean_profile)
CHROMIUM_ARGS = [
    "--disk-cache-size=1",
    "--media-cache-size=1",
    "--disable-gpu-shader-disk-cache",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-blink-features=AutomationControlled",
]


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--id", required=True, help="account id in accounts.json (created if absent), e.g. acc_003")
    ap.add_argument("--accounts", help="accounts.json path (default: ACCOUNTS_FILE from .env)")
    ap.add_argument("--profiles-dir", help="browser profiles dir (default: PROFILES_DIR, 'profiles')")
    ap.add_argument("--proxy", help="override proxy, e.g. socks5://127.0.0.1:12003")
    ap.add_argument("--direct", action="store_true", help="log in without a proxy (the login IP then differs from the scrape IP)")
    ap.add_argument("--channel", help="use an installed browser instead of Playwright's Chromium: chrome, msedge")
    ap.add_argument("--locale", help="browser locale, e.g. en-US (default: saved for the account, else the system's)")
    ap.add_argument("--timezone", help="IANA timezone, e.g. Europe/Berlin (default: saved, else the system's). Match the proxy's country")
    ap.add_argument("--timeout", type=int, default=600, help="seconds to wait for the login (default 600)")
    ap.add_argument("--reset-profile", action="store_true", help="delete the browser profile first (fresh login)")
    ap.add_argument("--wipe-after", action="store_true", help="delete the browser profile after the cookies are saved")
    return ap.parse_args()


def die(msg: str, code: int = 2) -> None:
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


def available_impersonations() -> list[str]:
    try:
        from curl_cffi.requests import BrowserType

        return [b.value for b in BrowserType]
    except Exception:  # curl_cffi API differs between versions: fall back to "chrome"
        return []


def main() -> int:
    args = parse_args()
    settings = load_settings()
    try:
        account_id = validate_account_id(args.id)
    except ValueError as exc:
        die(str(exc))
    accounts_path = args.accounts or settings.accounts_file
    profiles_dir = Path(args.profiles_dir or settings.profiles_dir)
    profile = profiles_dir / account_id

    entry = find_account(load_accounts(accounts_path), account_id) or {}
    proxy = None if args.direct else (args.proxy or entry.get("proxy"))
    if not proxy and not args.direct:
        die(f"account {account_id} has no proxy yet. It is bound to a VPN node on the first `python main.py` start; "
            f"or pass --proxy socks5://127.0.0.1:<port>, or --direct to log in without a proxy.")
    if args.direct:
        print("warning: --direct: X will see the login from your own IP, later requests come through the proxy", file=sys.stderr)

    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ImportError:
        die("playwright is not installed: pip install -r requirements-login.txt && playwright install chromium")

    if args.reset_profile and profile.exists():
        print(f"profile reset: {fmt_size(wipe_profile(profile))} removed")
    profile.mkdir(parents=True, exist_ok=True)

    saved_fp = entry.get("fingerprint") if isinstance(entry.get("fingerprint"), dict) else {}
    options: dict = {
        "headless": False,
        "args": CHROMIUM_ARGS,
        "ignore_default_args": ["--enable-automation"],
    }
    if args.channel:
        options["channel"] = args.channel
    if proxy:
        options["proxy"] = {"server": proxy}
    locale = args.locale or (saved_fp.get("language") if saved_fp else None)
    tz = args.timezone or (saved_fp.get("timezone") if saved_fp else None) or entry.get("timezone")
    if locale:
        options["locale"] = locale
    if tz:
        options["timezone_id"] = tz
    if isinstance(saved_fp.get("viewport"), dict) and saved_fp["viewport"].get("width"):
        options["viewport"] = {"width": int(saved_fp["viewport"]["width"]), "height": int(saved_fp["viewport"]["height"])}

    print(f"account={account_id} proxy={proxy or 'DIRECT'} profile={profile}")
    print("A browser window opens. Log in to X there (login, password, 2FA). Waiting for auth_token + ct0 ...")

    cookies: list[dict] = []
    probe: dict = {}
    try:
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(str(profile), **options)
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto(LOGIN_URL, wait_until="domcontentloaded")
                deadline = time.time() + args.timeout
                while time.time() < deadline:
                    if has_login_cookies(ctx.cookies(["https://x.com"])):
                        break
                    page.wait_for_timeout(2000)
                else:
                    die(f"timeout: no login within {args.timeout}s, nothing saved", 1)
                page.wait_for_timeout(3000)  # let the session settle (ct0 rotation, extra cookies)
                if "/home" not in page.url:
                    page.goto(HOME_URL, wait_until="domcontentloaded")
                    page.wait_for_timeout(3000)
                cookies = filter_x_cookies(ctx.cookies(["https://x.com", "https://twitter.com"]))
                probe = page.evaluate(PROBE_JS)
            finally:
                ctx.close()
    except PlaywrightError as exc:
        die(f"browser error (window closed before the login finished?): {str(exc).splitlines()[0]}", 1)

    if not has_login_cookies(cookies):
        die("auth_token / ct0 missing after the login, nothing saved", 1)

    fp = sanitize_fingerprint(probe)
    ua = probe.get("userAgent") or ""
    languages = probe.get("languages") or []
    fields = {
        "cookies": cookies,
        "user_agent": ua,
        "accept_language": accept_language_from(languages),
        "client_language": (languages[0].split("-")[0].lower() if languages else "en"),
        "timezone": probe.get("timezone"),
        "impersonate": pick_impersonate(ua, available_impersonations()),
        "fingerprint": fp,
        "login_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "enabled": True,
    }
    created = upsert_account(accounts_path, account_id, fields)
    print(f"saved to {accounts_path}: account {account_id} ({'created' if created else 'updated'}), "
          f"{len(cookies)} cookies, user_agent={ua[:60]}..., impersonate={fields['impersonate']}")
    if "HeadlessChrome" in ua:
        print("warning: UA says HeadlessChrome; run without headless wrappers", file=sys.stderr)

    if args.wipe_after:
        print(f"profile wiped: {fmt_size(wipe_profile(profile))} freed")
    else:
        freed, _ = clean_profile(profile)
        size = dir_size(profile)
        print(f"profile cleaned: {fmt_size(freed)} freed, now {fmt_size(size)}")
        if size > settings.profile_max_mb * 1024 * 1024:
            print(f"warning: profile is still above {settings.profile_max_mb} MB; use --reset-profile or --wipe-after", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
