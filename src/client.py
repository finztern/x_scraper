"""HTTP client for X GraphQL (curl_cffi only, no browser automation).

Everything here mirrors the browser request captured in HAR/1453877367030484992 (communityTimelineQuery):
query id, variables (incl. the __relay_internal__ flags), headers. The HAR request has NO `features` parameter,
so none is sent. The `authorization` header is stripped from HAR exports by DevTools — it comes from
X_BEARER_TOKEN / account["authorization"].
"""
from __future__ import annotations

import base64
import logging
import os
import re
from dataclasses import dataclass

import orjson
from curl_cffi.requests import AsyncSession

try:  # curl_cffi >= 0.7
    from curl_cffi.requests.exceptions import RequestException
except ImportError:  # curl_cffi 0.6.x
    from curl_cffi.requests.errors import RequestsError as RequestException  # type: ignore[no-redef]

from .config import Settings
from .models import Account
from .utils import safe_error

log = logging.getLogger(__name__)

COMMUNITY_TIMELINE_URL = "https://api.x.com/graphql/P78_SJOXwOx1vcm9KYoSKA/communityTimelineQuery"

# Copied from the HAR request (order preserved; the browser serialises variables compactly).
COMMUNITY_RELAY_VARIABLES: dict[str, bool] = {
    "__relay_internal__pv__xclientsfeaturesappviewerisloggedinrelayprovider": True,
    "__relay_internal__pv__xclientsfeaturestweetcomponentssupplementaryframeenabledrelayprovider": False,
    "__relay_internal__pv__replydownvoteenabledrelayprovider": False,
    "__relay_internal__pv__xclientsfeaturestweetcomponentspostctapostctafetchenabledrelayprovider": True,
    "__relay_internal__pv__xclientsfeaturestweetcomponentsgrokanalyzepostrelayprovider": True,
    "__relay_internal__pv__xclientsfeaturestranslationgroktranslatedpostenabledrelayprovider": True,
    "__relay_internal__pv__xclientsfeaturestranslationnoteautotranslationenabledrelayprovider": True,
    "__relay_internal__pv__brandpartnerlabelenabledrelayprovider": False,
    "__relay_internal__pv__brandpartnerreviewenabledrelayprovider": False,
    "__relay_internal__pv__xclientsfeaturestweetcomponentsmediavideochaptersfetchenabledrelayprovider": False,
    "__relay_internal__pv__composerv2enabledrelayprovider": True,
    "__relay_internal__pv__xclientsfeaturestweetliveeventpostcontextliveeventpostcontextenabledrelayprovider": True,
    "__relay_internal__pv__xclientsfeaturestweetsportspostcontextenabledrelayprovider": True,
    "__relay_internal__pv__timelineuserbioautotranslationrelayprovider": True,
}

# curl error codes meaning "the proxy (local sing-box socks port / VPN node) is not usable":
# 5 = couldn't resolve proxy, 7 = couldn't connect, 97 = proxy handshake error
PROXY_CURL_CODES = {5, 7, 97}

# X error codes after which the account itself is dead: 64 suspended (seen in HAR), 32/89 bad auth, 326 locked
FATAL_ACCOUNT_ERROR_CODES = {32, 64, 89, 326}

# X error code 88 = "Rate limit exceeded" (can come with HTTP 200 + body errors, not only as HTTP 429)
RATE_LIMIT_ERROR_CODES = {88}


@dataclass(frozen=True)
class RateLimitInfo:
    """Rate-limit data exactly as the response headers carry it (None = header absent)."""

    remaining: int | None = None  # x-rate-limit-remaining
    limit: int | None = None  # x-rate-limit-limit
    reset_ts: float | None = None  # x-rate-limit-reset (unix seconds)
    retry_after: float | None = None  # Retry-After (seconds)


def _int_header(headers, name: str) -> int | None:
    raw = headers.get(name)
    return int(raw) if raw and str(raw).strip().isdigit() else None


def parse_rate_limit(headers) -> RateLimitInfo:
    retry = headers.get("retry-after")
    try:
        retry_after = float(retry) if retry is not None else None
    except ValueError:  # HTTP-date form is not used by X; ignore
        retry_after = None
    reset = _int_header(headers, "x-rate-limit-reset")
    return RateLimitInfo(
        remaining=_int_header(headers, "x-rate-limit-remaining"),
        limit=_int_header(headers, "x-rate-limit-limit"),
        reset_ts=float(reset) if reset is not None else None,
        retry_after=retry_after,
    )


class XClientError(Exception):
    """Base class; main.py maps subclasses to AccountManager.mark_fail."""


class XAuthConfigError(XClientError):
    """Account/bearer configuration is incomplete (no request was made)."""


class ProxyConnectionError(XClientError):
    """Local socks port / VPN node unreachable."""


class XNetworkError(XClientError):
    """Timeout or other transport error (not attributable to the proxy)."""


class XHttpError(XClientError):
    def __init__(self, status: int, body: str, rate_limit_reset: int | None = None, error_codes: tuple[int, ...] = (),
                 rate_limit: RateLimitInfo | None = None):
        super().__init__(f"HTTP {status}: {body[:200]}")
        self.status = status
        self.body = body
        self.error_codes = error_codes
        if rate_limit is None and rate_limit_reset is not None:
            rate_limit = RateLimitInfo(reset_ts=float(rate_limit_reset))
        self.rate_limit = rate_limit

    @property
    def rate_limit_reset(self) -> int | None:
        return int(self.rate_limit.reset_ts) if self.rate_limit and self.rate_limit.reset_ts is not None else None

    @property
    def fatal_for_account(self) -> bool:
        return any(c in FATAL_ACCOUNT_ERROR_CODES for c in self.error_codes)


class XApiError(XClientError):
    """HTTP 200 but the body carries GraphQL errors or an unexpected shape."""

    def __init__(self, message: str, error_codes: tuple[int, ...] = (), rate_limit: RateLimitInfo | None = None):
        super().__init__(message)
        self.error_codes = error_codes
        self.rate_limit = rate_limit

    @property
    def fatal_for_account(self) -> bool:
        return any(c in FATAL_ACCOUNT_ERROR_CODES for c in self.error_codes)

    @property
    def rate_limited(self) -> bool:
        return any(c in RATE_LIMIT_ERROR_CODES for c in self.error_codes)


@dataclass
class FetchResult:
    data: dict
    status: int
    rate_limit_remaining: int | None = None
    rate_limit: RateLimitInfo | None = None


def new_transaction_id() -> str:
    """Random base64 string shaped like the HAR values (70 random bytes -> 94 chars, no padding)."""
    return base64.b64encode(os.urandom(70)).decode().rstrip("=")


def build_cookie_header(account: Account) -> str:
    return "; ".join(f"{c['name']}={c['value']}" for c in account.cookies if c.get("name") and c.get("value") is not None)


def curl_proxy_url(proxy: str | None) -> str | None:
    """socks5:// -> socks5h:// so DNS is resolved through the node, not locally."""
    if proxy and proxy.startswith("socks5://"):
        return "socks5h://" + proxy[len("socks5://"):]
    return proxy


def _sec_ch_ua(user_agent: str) -> dict[str, str]:
    headers: dict[str, str] = {}
    m = re.search(r"Chrome/(\d+)", user_agent)
    if m:
        v = m.group(1)
        headers["sec-ch-ua"] = f'"Google Chrome";v="{v}", "Not/A)Brand";v="8", "Chromium";v="{v}"'
        headers["sec-ch-ua-mobile"] = "?0"
        if "Windows" in user_agent:
            platform = "Windows"
        elif "Macintosh" in user_agent:
            platform = "macOS"
        elif "Linux" in user_agent:
            platform = "Linux"
        else:
            platform = ""
        if platform:
            headers["sec-ch-ua-platform"] = f'"{platform}"'
    return headers


class XClient:
    def __init__(self, settings: Settings):
        self._settings = settings
        self._sessions: dict[tuple[str, str | None], AsyncSession] = {}

    def _session(self, account: Account) -> AsyncSession:
        key = (account.id, account.proxy)
        session = self._sessions.get(key)
        if session is None:
            session = AsyncSession(
                impersonate=account.impersonate or "chrome",
                proxy=curl_proxy_url(account.proxy),
                timeout=self._settings.request_timeout,
            )
            self._sessions[key] = session
        return session

    def build_headers(self, account: Account) -> dict[str, str]:
        csrf = account.cookie_value("ct0")
        auth_token = account.cookie_value("auth_token")
        if not csrf or not auth_token:
            raise XAuthConfigError(f"account {account.id}: cookies auth_token and ct0 are required")
        authorization = account.authorization or self._settings.x_bearer_token
        if not authorization:
            raise XAuthConfigError(
                f"account {account.id}: no authorization header value (set X_BEARER_TOKEN or accounts.json 'authorization')"
            )
        if not authorization.lower().startswith("bearer "):
            authorization = f"Bearer {authorization}"
        headers = {
            "accept": "*/*",
            "accept-language": account.accept_language or "en-US,en;q=0.9",
            "authorization": authorization,
            "content-type": "application/json",
            "cookie": build_cookie_header(account),
            "origin": "https://x.com",
            "referer": "https://x.com/",
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-site",
            "user-agent": account.user_agent,
            "x-client-transaction-id": new_transaction_id(),
            "x-csrf-token": csrf,
            "x-twitter-active-user": "yes",
            "x-twitter-auth-type": "OAuth2Session",
            "x-twitter-client-language": account.client_language or "en",
        }
        if account.timezone:
            headers["timezone"] = account.timezone
        headers.update(_sec_ch_ua(account.user_agent))
        if not account.user_agent:
            headers.pop("user-agent")
        return headers

    @staticmethod
    def build_variables(community_id: str, cursor: str | None, count: int) -> str:
        variables = {"communityId": community_id, "count": count, "cursor": cursor, **COMMUNITY_RELAY_VARIABLES}
        return orjson.dumps(variables).decode()

    async def fetch_community_timeline(
        self, account: Account, community_id: str, cursor: str | None = None, count: int = 20
    ) -> FetchResult:
        headers = self.build_headers(account)
        params = {"variables": self.build_variables(community_id, cursor, count)}
        try:
            resp = await self._session(account).get(COMMUNITY_TIMELINE_URL, params=params, headers=headers)
        except RequestException as exc:
            code = getattr(exc, "code", None)
            msg = safe_error(exc)
            if code in PROXY_CURL_CODES:
                raise ProxyConnectionError(f"proxy {account.proxy} unusable (curl {code}): {msg}") from None
            raise XNetworkError(msg) from None

        status = resp.status_code
        body = resp.text
        rate_limit = parse_rate_limit(resp.headers)
        if status >= 400:
            raise XHttpError(status, body, error_codes=_error_codes(body), rate_limit=rate_limit)
        try:
            data = orjson.loads(resp.content)
        except orjson.JSONDecodeError:
            raise XApiError(f"HTTP {status} but body is not JSON: {body[:200]}", rate_limit=rate_limit) from None
        if not isinstance(data, dict):
            raise XApiError(f"unexpected JSON root type {type(data).__name__}", rate_limit=rate_limit)
        if data.get("errors") and not data.get("data"):
            codes = tuple(e.get("code") for e in data["errors"] if isinstance(e, dict) and isinstance(e.get("code"), int))
            raise XApiError(f"GraphQL errors: {str(data['errors'])[:300]}", error_codes=codes, rate_limit=rate_limit)
        return FetchResult(data=data, status=status, rate_limit_remaining=rate_limit.remaining, rate_limit=rate_limit)

    async def close(self) -> None:
        for session in self._sessions.values():
            try:
                await session.close()
            except Exception:  # best effort on shutdown
                log.debug("session close failed", exc_info=True)
        self._sessions.clear()


def _error_codes(body: str) -> tuple[int, ...]:
    try:
        data = orjson.loads(body)
    except orjson.JSONDecodeError:
        return ()
    errors = data.get("errors") if isinstance(data, dict) else None
    if not isinstance(errors, list):
        return ()
    return tuple(e["code"] for e in errors if isinstance(e, dict) and isinstance(e.get("code"), int))
