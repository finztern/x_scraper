from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlsplit, urlunsplit

_TOKENISH = re.compile(r"^[A-Za-z0-9_\-=.]{16,}$")


def mask_url(url: str) -> str:
    """Return the URL with secrets hidden: no userinfo, query values and long token-like path segments -> ***."""
    if not url:
        return ""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if parts.port:
            host += f":{parts.port}"
    except ValueError:
        return "<unparseable-url>"
    path = "/".join("***" if _TOKENISH.match(seg) else seg for seg in parts.path.split("/"))
    query = "&".join(f"{k}=***" for k, _ in parse_qsl(parts.query, keep_blank_values=True))
    return urlunsplit((parts.scheme, host, path, query, ""))


def safe_error(exc: BaseException, *urls: str) -> str:
    """str(exc) with every given URL replaced by its masked form (exceptions often embed the full URL)."""
    text = f"{type(exc).__name__}: {exc}"
    for url in urls:
        if url:
            text = text.replace(url, mask_url(url))
    return text


def iso_from_ms(ms: int) -> str:
    """UTC ISO-8601 with Z suffix, second precision: 2026-12-20T12:34:56Z."""
    return datetime.fromtimestamp(ms // 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_utc_z() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha1_hex(value: str) -> str:
    return hashlib.sha1(value.encode("utf-8")).hexdigest()
