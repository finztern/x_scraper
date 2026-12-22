"""Exorde network URL-dedup, checked before send (tz/MODULE_5_URL_DEDUP.md).

POST {URL_DEDUP_API}/v1/check {"urls": [...]} -> list of already known urls (same parsing as pipeline_exd collector).
Fails open: a timeout / HTTP error / unknown response never drops an item, it only counts `url_dedup_errors`.
The request never goes through an account's SOCKS proxy (only through URL_DEDUP_PROXY, if set).
"""
from __future__ import annotations

import logging
import time
from collections import OrderedDict
from typing import Any, Callable

import orjson
from curl_cffi.requests import AsyncSession

from .config import Settings
from .metrics import Metrics
from .utils import safe_error

log = logging.getLogger(__name__)

RESPONSE_KEYS = ("duplicates", "duplicate_urls", "duplicate", "urls", "data", "result")


def parse_duplicates(data: Any) -> set[str] | None:
    """Duplicate urls from the response; None = unknown response shape."""
    if isinstance(data, dict):
        for key in RESPONSE_KEYS:
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            return None
    if not isinstance(data, list):
        return None
    return {u for u in data if isinstance(u, str)}


class UrlDedup:
    def __init__(self, settings: Settings, metrics: Metrics, clock: Callable[[], float] = time.monotonic):
        self.mode = settings.url_dedup_mode
        self._api = settings.url_dedup_api.rstrip("/")
        self._batch = settings.url_dedup_batch
        self._timeout = settings.url_dedup_timeout_sec
        self._ttl = settings.url_dedup_ttl_sec
        self._cache_max = settings.url_dedup_cache_max
        self._proxy = settings.url_dedup_proxy
        self._metrics = metrics
        self._clock = clock
        self._known: OrderedDict[str, float] = OrderedDict()  # duplicate url -> time it was learned (LRU order)
        self._session: AsyncSession | None = None

    def _cached(self, url: str) -> bool:
        ts = self._known.get(url)
        if ts is None:
            return False
        if self._clock() - ts >= self._ttl:
            del self._known[url]
            return False
        self._known.move_to_end(url)
        return True

    def _remember(self, url: str) -> None:
        self._known[url] = self._clock()
        self._known.move_to_end(url)
        while len(self._known) > self._cache_max:
            self._known.popitem(last=False)

    async def find_duplicates(self, urls: list[str]) -> set[str]:
        """Subset of `urls` known to the network. Empty in mode=off. Never raises on API problems."""
        if self.mode == "off":
            return set()
        dups: set[str] = set()
        unknown: list[str] = []
        for url in dict.fromkeys(urls):
            if self._cached(url):
                dups.add(url)
                self._metrics.url_dedup_cache_hits += 1
            else:
                unknown.append(url)
        for start in range(0, len(unknown), self._batch):
            chunk = unknown[start : start + self._batch]
            found = await self._request(chunk)
            if found is None:
                continue
            self._metrics.url_dedup_checked += len(chunk)
            known = {u.rstrip("/") for u in found}
            for url in chunk:
                if url.rstrip("/") in known:
                    dups.add(url)
                    self._remember(url)
        self._metrics.url_dedup_dup += len(dups)
        return dups

    async def _request(self, urls: list[str]) -> set[str] | None:
        try:
            if self._session is None:
                self._session = AsyncSession()
            kwargs: dict[str, Any] = {}
            if self._proxy:
                kwargs["proxy"] = self._proxy
            resp = await self._session.post(
                f"{self._api}/v1/check",
                data=orjson.dumps({"urls": urls}),
                headers={"Content-Type": "application/json"},
                timeout=self._timeout,
                **kwargs,
            )
            if resp.status_code != 200:
                raise RuntimeError(f"HTTP {resp.status_code}")
            found = parse_duplicates(orjson.loads(resp.content))
            if found is None:
                raise ValueError("unexpected response shape")
            return found
        except Exception as exc:  # fail open
            self._metrics.url_dedup_errors += 1
            log.warning("url_dedup check failed, %d urls pass through: %s", len(urls), safe_error(exc, self._proxy))
            return None

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None
