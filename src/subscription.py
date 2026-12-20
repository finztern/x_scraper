"""VPN subscription (base64) -> local nodes file.

The subscription URL contains a secret token: it is never logged in full (see utils.mask_url).
"""
from __future__ import annotations

import base64
import logging
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from curl_cffi import requests as curl_requests

from .utils import mask_url, safe_error

log = logging.getLogger(__name__)

NODE_PREFIXES = ("vless://", "hysteria2://", "hy2://")


class SubscriptionError(RuntimeError):
    pass


def _b64decode_loose(data: str) -> bytes:
    compact = re.sub(r"\s+", "", data)
    compact += "=" * (-len(compact) % 4)
    if "-" in compact or "_" in compact:
        return base64.urlsafe_b64decode(compact)
    return base64.b64decode(compact)


def filter_node_links(text: str) -> list[str]:
    links: list[str] = []
    seen: set[str] = set()
    for line in text.splitlines():
        line = line.strip()
        if line.lower().startswith(NODE_PREFIXES) and line not in seen:
            seen.add(line)
            links.append(line)
    return links


def decode_subscription(body: str | bytes) -> list[str]:
    """Standard subscription = base64 of newline-separated links. Plain-text bodies are tolerated too."""
    text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else body
    try:
        decoded = _b64decode_loose(text).decode("utf-8", errors="replace")
        links = filter_node_links(decoded)
        if links:
            return links
    except Exception:  # not base64 -> try plain text below
        pass
    return filter_node_links(text)


def fetch_subscription(url: str, timeout: float = 30, user_agent: str = "") -> list[str]:
    headers = {"User-Agent": user_agent} if user_agent else None
    try:
        # plain HTTP, no proxy (per TZ)
        resp = curl_requests.get(url, timeout=timeout, headers=headers, allow_redirects=True)
    except Exception as exc:  # never leak the tokenised URL through the exception text
        raise SubscriptionError(safe_error(exc, url)) from None
    if resp.status_code != 200:
        raise SubscriptionError(f"subscription HTTP {resp.status_code} from {mask_url(url)}")
    links = decode_subscription(resp.content)
    if not links:
        raise SubscriptionError(f"no vless/hysteria2 links in subscription response from {mask_url(url)}")
    return links


def write_nodes_file(path: str, links: list[str]) -> bool:
    """Atomic write (temp file + rename). Returns True if the content changed."""
    content = "\n".join(links) + "\n"
    target = Path(path)
    if target.exists() and target.read_text(encoding="utf-8") == content:
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent or "."), prefix=target.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp, target)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return True


@dataclass
class SyncResult:
    status: str  # "updated" | "unchanged" | "skipped" | "fallback"
    count: int = 0


def _count_existing(path: str) -> int:
    p = Path(path)
    if not p.exists():
        return 0
    return sum(1 for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip().lower().startswith(NODE_PREFIXES))


def sync_nodes_file(url: str, nodes_file: str, timeout: float = 30, user_agent: str = "") -> SyncResult:
    """Download the subscription into nodes_file.

    - empty URL: only the local nodes file is used (must exist);
    - download failed: keep the old nodes file with a warning; no file at all -> SubscriptionError (fail fast).
    """
    if not url:
        existing = _count_existing(nodes_file)
        if existing == 0:
            raise SubscriptionError(
                f"VPN_SUBSCRIPTION_URL is empty and {nodes_file} has no vless/hysteria2 links"
            )
        return SyncResult("skipped", existing)
    try:
        links = fetch_subscription(url, timeout=timeout, user_agent=user_agent)
    except SubscriptionError as exc:
        existing = _count_existing(nodes_file)
        if existing == 0:
            raise SubscriptionError(f"subscription download failed and no {nodes_file} to fall back to: {exc}") from None
        log.warning("subscription download failed (%s); using existing %s (%d nodes)", exc, nodes_file, existing)
        return SyncResult("fallback", existing)
    changed = write_nodes_file(nodes_file, links)
    log.info("subscription %s: %d nodes -> %s (%s)", mask_url(url), len(links), nodes_file, "updated" if changed else "unchanged")
    return SyncResult("updated" if changed else "unchanged", len(links))
