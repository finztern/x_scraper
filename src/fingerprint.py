"""Per-account browser fingerprint: desktop Chrome User-Agent, matching curl_cffi TLS profile, accept-language.

Assigned once when accounts are loaded (stable hash of account.id) and persisted to accounts.json, so it stays the
same between requests and restarts. FORCE_REGEN_UA=true assigns everything again.
"""
from __future__ import annotations

import hashlib
import re

from .profiles import pick_impersonate

_WIN = "Windows NT 10.0; Win64; x64"  # Chrome reports the same token on Windows 10 and 11
_MAC = "Macintosh; Intel Mac OS X 10_15_7"  # frozen by Chrome on every macOS version
_LINUX = "X11; Linux x86_64"

_POOL_SPEC = (
    (_WIN, 154), (_MAC, 154), (_LINUX, 154),
    (_WIN, 152), (_MAC, 152),
    (_WIN, 151), (_LINUX, 151),
    (_WIN, 150), (_MAC, 146), (_WIN, 146),
    (_LINUX, 145), (_WIN, 142), (_MAC, 136),
)


def _ua(os_token: str, major: int) -> str:
    return f"Mozilla/5.0 ({os_token}) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"


UA_POOL: tuple[str, ...] = tuple(_ua(os_token, major) for os_token, major in _POOL_SPEC)

# the placeholder of accounts.example.json: copied by hand into many accounts, so it counts as "not set"
DEFAULT_EXAMPLE_UAS = frozenset({_ua(_LINUX, 159)})

ACCEPT_LANGUAGE_POOL: tuple[str, ...] = (
    "en-US,en;q=0.9",
    "en-GB,en;q=0.9",
    "en-GB,en-US;q=0.9,en;q=0.8",
    "en-CA,en;q=0.9",
    "en-AU,en;q=0.9",
    "en-US,en;q=0.9,de;q=0.8",
)


def available_impersonations() -> list[str]:
    try:
        from curl_cffi.requests import BrowserType

        return [b.value for b in BrowserType]
    except Exception:  # curl_cffi API differs between versions: fall back to "chrome"
        return []


def _stable_hash(text: str) -> int:
    return int.from_bytes(hashlib.sha256(text.encode("utf-8")).digest()[:8], "big")


def impersonate_for(user_agent: str, available: list[str]) -> str:
    """TLS profile for the UA's Chrome major; the macOS variant of it for a macOS UA, when curl_cffi has one."""
    profile = pick_impersonate(user_agent, available)
    if "Macintosh" in user_agent and f"{profile}_macos" in available:
        return f"{profile}_macos"
    return profile


def pick_user_agent(account_id: str, taken: set[str], available: list[str]) -> str:
    """Start at hash(account_id) and take the first UA nobody else has. Only UAs whose exact Chrome major exists in
    curl_cffi are used (the whole pool if the installed version knows none of them)."""
    majors = {m.group(1) for name in available if (m := re.match(r"chrome(\d+)", name))}
    pool = [ua for ua in UA_POOL if re.search(r"Chrome/(\d+)", ua).group(1) in majors] or list(UA_POOL)
    start = _stable_hash(account_id) % len(pool)
    ordered = pool[start:] + pool[:start]
    return next((ua for ua in ordered if ua not in taken), ordered[0])


def assign_fingerprints(entries: list[tuple[str, dict]], force: bool = False) -> set[str]:
    """Fill user_agent / impersonate / accept_language of the raw account dicts in place.

    `entries`: (account id, raw dict). Returns the ids that were changed. A custom user_agent is never replaced
    (unless `force`); it only gets a matching impersonate when that is missing or the generic "chrome".
    """
    available = available_impersonations()

    def needs_ua(raw: dict) -> bool:
        ua = (raw.get("user_agent") or "").strip()
        return force or not ua or ua in DEFAULT_EXAMPLE_UAS

    taken = {raw.get("user_agent") for _, raw in entries if not needs_ua(raw)}
    changed: set[str] = set()
    for account_id, raw in entries:
        before = dict(raw)
        new_ua = needs_ua(raw)
        if new_ua:
            raw["user_agent"] = pick_user_agent(account_id, taken, available)
            taken.add(raw["user_agent"])
        if new_ua or raw.get("impersonate") in (None, "", "chrome"):
            profile = impersonate_for(raw["user_agent"], available)
            if new_ua or profile != "chrome":
                raw["impersonate"] = profile
        if force or not raw.get("accept_language"):
            index = _stable_hash("lang:" + account_id) % len(ACCEPT_LANGUAGE_POOL)
            raw["accept_language"] = ACCEPT_LANGUAGE_POOL[index]
            raw["client_language"] = "en"
        if raw != before:
            changed.add(account_id)
    return changed
