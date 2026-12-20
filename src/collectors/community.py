"""communityTimelineQuery response -> RawTweet list.

Path (verified against HAR/1453877367030484992 and HAR/1699807431709041070):
  data.community_results_by_rest_id.result.community_timeline.timeline.instructions[]
    TimelineAddEntries.entries[]   (items + cursors)
    TimelinePinEntry.entry         (pinned item)
  item:   content.itemContent.tweet_results.result   (__typename "Tweet")
  cursor: content.__typename == "TimelineTimelineCursor", cursor_type "Bottom" -> content.value
"""
from __future__ import annotations

import logging
from typing import Any

from ..models import RawTweet, TimelinePage

log = logging.getLogger(__name__)


class TimelineShapeError(ValueError):
    """Response does not look like a community timeline (community unavailable, X changed the schema, ...)."""


def _dig(obj: Any, *keys: str) -> Any:
    for key in keys:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def _collect_urls(result: dict, note: dict | None) -> list[str]:
    urls: list[str] = []

    def add(value: Any) -> None:
        if isinstance(value, str) and value and value not in urls:
            urls.append(value)

    if note is not None:
        # long posts: links are in the note's own entity set
        for ent in _dig(note, "entity_set", "urls") or []:
            add(ent.get("expanded_url") if isinstance(ent, dict) else None)
    else:
        for ent in result.get("url_entities") or []:
            add(ent.get("expanded_url") if isinstance(ent, dict) else None)
        for ent in _dig(result, "legacy", "entities", "urls") or []:
            add(ent.get("expanded_url") if isinstance(ent, dict) else None)
    for media in result.get("media_entities2") or []:
        add(media.get("media_url_https") if isinstance(media, dict) else None)
    return urls


def tweet_from_result(result: Any, community_id: str) -> RawTweet | None:
    if not isinstance(result, dict) or result.get("__typename") != "Tweet":
        return None
    rest_id = result.get("rest_id")
    details = result.get("details") or {}
    note = _dig(result, "note_tweet", "note_tweet_results", "result")
    # details.full_text is cut at ~280 chars for long posts; the complete text is in note_tweet
    text = note.get("text") if isinstance(note, dict) and note.get("text") else details.get("full_text")
    user = _dig(result, "core", "user_results", "result")
    screen_name = _dig(user, "core", "screen_name")
    try:
        created_at_ms = int(details.get("created_at_ms"))
    except (TypeError, ValueError):
        return None
    if not rest_id or not isinstance(text, str) or not screen_name:
        return None
    legacy = result.get("legacy") or {}
    return RawTweet(
        rest_id=str(rest_id),
        text=text,
        created_at_ms=created_at_ms,
        lang=legacy.get("lang"),
        conversation_id=legacy.get("conversation_id_str"),
        screen_name=screen_name,
        user_rest_id=(user or {}).get("rest_id"),
        urls=_collect_urls(result, note if isinstance(note, dict) else None),
        possibly_sensitive=bool(legacy.get("possibly_sensitive")),
        community_id=str(_dig(result, "community_results", "rest_id") or community_id),
    )


def parse_timeline(data: dict, community_id: str) -> TimelinePage:
    comm = _dig(data, "data", "community_results_by_rest_id", "result")
    instructions = _dig(comm, "community_timeline", "timeline", "instructions")
    if not isinstance(instructions, list):
        kind = comm.get("__typename") if isinstance(comm, dict) else None
        raise TimelineShapeError(f"no community_timeline.timeline.instructions (community result type: {kind})")

    entries: list[dict] = []
    for instruction in instructions:
        if not isinstance(instruction, dict):
            continue
        kind = instruction.get("__typename")
        if kind == "TimelineAddEntries":
            entries.extend(e for e in instruction.get("entries") or [] if isinstance(e, dict))
        elif kind == "TimelinePinEntry" and isinstance(instruction.get("entry"), dict):
            entries.append(instruction["entry"])

    tweets: list[RawTweet] = []
    cursor_bottom: str | None = None
    skipped = 0
    for entry in entries:
        content = entry.get("content") or {}
        ctype = content.get("__typename")
        if ctype == "TimelineTimelineCursor":
            if content.get("cursor_type") == "Bottom":
                cursor_bottom = content.get("value")
            continue
        if ctype != "TimelineTimelineItem":
            continue
        raw = tweet_from_result(_dig(content, "itemContent", "tweet_results", "result"), community_id)
        if raw is None:
            skipped += 1
            continue
        tweets.append(raw)
    return TimelinePage(tweets=tweets, cursor_bottom=cursor_bottom, entries_total=len(entries), skipped=skipped)
