from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


# ---------------------------------------------------------------- config.yaml


class CommunityTarget(BaseModel):
    id: str
    name: str = ""
    enabled: bool = True
    priority: int = 0  # higher = visited first among due communities

    @field_validator("id", mode="before")
    @classmethod
    def _id_to_str(cls, value: Any) -> Any:
        return str(value) if isinstance(value, int) else value  # unquoted id in YAML


class FiltersConfig(BaseModel):
    max_age_seconds: int = 86400
    min_text_len: int = 7
    skip_empty_text: bool = True
    drop_possibly_sensitive: bool = False
    nsfw_keywords: list[str] = Field(default_factory=list)


class PollingConfig(BaseModel):
    pages_per_poll: int = 1
    page_size: int = 20


class AppConfig(BaseModel):
    communities: list[CommunityTarget] = Field(default_factory=list)
    filters: FiltersConfig = Field(default_factory=FiltersConfig)
    polling: PollingConfig = Field(default_factory=PollingConfig)

    def enabled_communities(self) -> list[CommunityTarget]:
        return sorted((c for c in self.communities if c.enabled), key=lambda c: -c.priority)


# ------------------------------------------------------------------- accounts


class Account(BaseModel):
    """Account as stored in accounts.json. Unknown fields are kept (extra=allow)."""

    model_config = ConfigDict(extra="allow")

    id: str
    username: str | None = None
    cookies: list[dict[str, Any]] = Field(default_factory=list)
    user_agent: str = ""
    authorization: str | None = None
    timezone: str | None = None
    accept_language: str | None = None
    client_language: str | None = None  # x-twitter-client-language, default "en"
    impersonate: str | None = None  # curl_cffi TLS profile matching user_agent (set by scripts/login_account.py)
    proxy: str | None = None
    node_tag: str | None = None
    enabled: bool = True

    def cookie_value(self, name: str) -> str | None:
        for c in self.cookies:
            if c.get("name") == name:
                value = c.get("value")
                return value if isinstance(value, str) else None
        return None

    def has_usable_cookies(self) -> bool:
        """auth_token + ct0 present and not the placeholder "..." from the example file."""
        for name in ("auth_token", "ct0"):
            value = self.cookie_value(name)
            if not value or value.strip() in ("", "..."):
                return False
        return True


# ------------------------------------------------------------ parsed X objects


@dataclass
class RawTweet:
    """Fields taken verbatim from the X response (nothing is invented)."""

    rest_id: str
    text: str
    created_at_ms: int
    lang: str | None
    conversation_id: str | None
    screen_name: str
    user_rest_id: str | None
    urls: list[str] = field(default_factory=list)
    possibly_sensitive: bool = False
    community_id: str = ""


@dataclass
class TimelinePage:
    tweets: list[RawTweet]
    cursor_bottom: str | None
    entries_total: int = 0
    skipped: int = 0
