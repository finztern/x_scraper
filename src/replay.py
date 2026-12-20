"""Offline source for DRY_RUN without cookies: replays real communityTimelineQuery responses stored in HAR/.

The responses are X's own JSON captured in the browser, so mapped items carry real metadata. This is a
development/verification aid only — nothing is sent anywhere in this mode.
"""
from __future__ import annotations

import base64
import json
import logging
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

log = logging.getLogger(__name__)


def load_har_community_responses(har_dir: str) -> list[tuple[str, dict]]:
    """[(community_id, response_json)] for every HTTP 200 communityTimelineQuery found in har_dir."""
    found: list[tuple[str, dict]] = []
    root = Path(har_dir)
    if not root.is_dir():
        return found
    for path in sorted(p for p in root.iterdir() if p.is_file()):
        try:
            har = json.loads(path.read_text(encoding="utf-8"))
            entries = har["log"]["entries"]
        except (ValueError, KeyError, OSError):
            continue
        for entry in entries:
            url = entry.get("request", {}).get("url", "")
            if "communityTimelineQuery" not in url or entry.get("response", {}).get("status") != 200:
                continue
            content = entry["response"].get("content", {})
            text = content.get("text")
            if not text:
                continue
            if content.get("encoding") == "base64":
                text = base64.b64decode(text).decode("utf-8")
            try:
                variables = json.loads(parse_qs(urlsplit(url).query)["variables"][0])
                found.append((str(variables["communityId"]), json.loads(text)))
            except (KeyError, ValueError, IndexError):
                log.warning("HAR %s: unreadable communityTimelineQuery entry skipped", path.name)
    return found
