"""POST item batches to COLLECTOR_URL (/store_items). DRY_RUN=true writes batches to out/ instead."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import orjson
from curl_cffi.requests import AsyncSession

try:  # curl_cffi >= 0.7
    from curl_cffi.requests.exceptions import RequestException
except ImportError:  # curl_cffi 0.6.x
    from curl_cffi.requests.errors import RequestsError as RequestException  # type: ignore[no-redef]

from .config import Settings

log = logging.getLogger(__name__)

RETRY_DELAYS = (1.0, 3.0)  # two retries after the first attempt


@dataclass
class SendResult:
    ok: bool
    count: int
    status: int | None = None  # collector HTTP status (None in dry run / transport failure)
    path: str | None = None  # dry-run file


class Sender:
    def __init__(self, settings: Settings):
        self._settings = settings
        self._session: AsyncSession | None = None
        self._seq = 0

    async def send(self, items: list[dict], label: str = "batch") -> SendResult:
        if not items:
            return SendResult(ok=True, count=0)
        if self._settings.dry_run:
            return self._write_dry_run(items, label)
        return await self._post(items)

    def _write_dry_run(self, items: list[dict], label: str) -> SendResult:
        self._seq += 1
        out_dir = Path(self._settings.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        safe_label = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in label)
        path = out_dir / f"dry_run_{stamp}_{self._seq:04d}_{safe_label}.json"
        path.write_bytes(orjson.dumps(items, option=orjson.OPT_INDENT_2))
        return SendResult(ok=True, count=len(items), path=str(path))

    async def _post(self, items: list[dict]) -> SendResult:
        if self._session is None:
            self._session = AsyncSession(timeout=self._settings.request_timeout)  # direct, no proxy
        payload = orjson.dumps(items)
        headers = {"Content-Type": "application/json"}
        status: int | None = None
        for attempt in range(len(RETRY_DELAYS) + 1):
            try:
                resp = await self._session.post(self._settings.collector_url, data=payload, headers=headers)
                status = resp.status_code
                if 200 <= status < 300:
                    return SendResult(ok=True, count=len(items), status=status)
                log.error("collector HTTP %s for %d items: %s", status, len(items), resp.text[:300])
                if status < 500:  # 4xx: retrying the same payload will not help
                    break
            except RequestException as exc:
                log.error("collector request failed (%d items): %s", len(items), exc)
            if attempt < len(RETRY_DELAYS):
                await asyncio.sleep(RETRY_DELAYS[attempt])
        return SendResult(ok=False, count=len(items), status=status)

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None
