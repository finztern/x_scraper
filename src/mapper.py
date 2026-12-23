"""RawTweet -> minimal Exorde-style item (Module 1). Every value comes from the X response, nothing is invented
(except collected_at, which is our own wall clock, and `source`, which names the community we queried)."""
from __future__ import annotations

import re
import time

from .models import FiltersConfig, RawTweet
from .utils import iso_from_ms, now_utc_z


class Mapper:
    def __init__(self, filters: FiltersConfig):
        self._filters = filters
        words = [re.escape(w.strip()) for w in filters.nsfw_keywords if w.strip()]
        self._nsfw = re.compile(r"(?<!\w)(?:" + "|".join(words) + r")(?!\w)", re.IGNORECASE) if words else None

    def map(self, raw: RawTweet, now_ms: int | None = None, ignore_age: bool = False) -> tuple[dict | None, str | None]:
        """Returns (item, None) or (None, drop_reason)."""
        f = self._filters
        text = raw.text.strip()
        if f.skip_empty_text and not text:
            return None, "empty_text"
        if len(text) < f.min_text_len:
            return None, "short_text"
        if not ignore_age:
            now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
            if now_ms - raw.created_at_ms > f.max_age_seconds * 1000:
                return None, "too_old"
        if self._nsfw and self._nsfw.search(text):
            return None, "nsfw"
        if f.drop_possibly_sensitive and raw.possibly_sensitive:
            return None, "possibly_sensitive"
        if raw.conversation_id and raw.conversation_id != raw.rest_id:
            # a reply: its real parent id is not in this response, and we do not guess it (Module 1 = top-level posts)
            return None, "reply"

        item = {
            "domain": "x.com",
            "url": f"https://x.com/{raw.screen_name}/status/{raw.rest_id}",
            "external_id": raw.rest_id,
            "external_parent_id": raw.rest_id,  # top-level post: self-reference
            "created_at": iso_from_ms(raw.created_at_ms),
            "username": raw.screen_name,
            "author": str(raw.user_rest_id or raw.screen_name),  # raw id: the collector hashes it
            "language": raw.lang or "und",
            "content": " -- ".join([raw.text, *raw.urls]),
            "title": None,
            "source": f"community:{raw.community_id}",
            "collected_at": now_utc_z(),
        }
        return item, None
