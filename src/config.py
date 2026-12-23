from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import yaml
from dotenv import load_dotenv

from .models import AppConfig


def _env_str(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_int(name: str, default: int) -> int:
    raw = _env_str(name)
    return int(raw) if raw else default


def _env_float(name: str, default: float) -> float:
    raw = _env_str(name)
    return float(raw) if raw else default


def _env_bool(name: str, default: bool) -> bool:
    raw = _env_str(name).lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    # collector
    collector_url: str
    request_timeout: float
    max_concurrency: int
    account_cooldown_sec: float
    max_fails_before_disable: int
    rate_limit_backoff_sec: float
    target_items_per_sec: float
    dry_run: bool
    log_level: str
    # X session
    x_bearer_token: str
    # files
    config_file: str
    accounts_file: str
    out_dir: str
    har_dir: str
    # vpn / sing-box
    vpn_subscription_url: str
    vpn_subscription_refresh_sec: int
    vpn_subscription_user_agent: str
    nodes_file: str
    singbox_config: str
    node_ports_file: str
    proxy_base_port: int
    singbox_enabled: bool
    rebind_on_dead_node: bool
    # module 2: pagination / workers / scheduling / metrics
    community_max_pages: int
    community_interval_hot_sec: float
    community_interval_cold_sec: float
    community_interval_jitter: float
    community_page_delay_sec: float
    community_retry_sec: float
    max_workers: int  # 0 = one worker per enabled account
    metrics_interval_sec: float
    # module 3: fair account queue / per-account rate limits (all have defaults: older Settings(...) calls keep working)
    min_account_gap_sec: float = 15.0
    account_gap_jitter_sec: float = 5.0
    rl_low_threshold: int = 50
    rl_critical_threshold: int = 10
    rl_low_gap_sec: float = 60.0
    rl_critical_gap_sec: float = 300.0
    fail_cooldown_base_sec: float = 60.0
    fail_cooldown_max_sec: float = 1800.0
    account_state_file: str = "accounts/state.json"  # empty = do not persist
    page_sticky_account: bool = False  # True: next cursor page waits for the SAME account (still honours the gap)
    profiles_dir: str = "profiles"  # browser profiles of scripts/login_account.py (git-ignored)
    profile_max_mb: int = 150  # warn threshold per profile
    # module 3: community throughput
    community_early_stop: bool = True
    force_regen_ua: bool = False  # True: assign user_agent / impersonate / accept_language of all accounts again
    community_interval_deep_cold_sec: float = 600.0
    community_deep_cold_after: int = 3  # visits in a row with new=0; 0 = deep cold off
    config_reload_sec: float = 60.0  # 0 = no hot reload
    seen_max_size: int = 500_000
    # module 5: Exorde URL-dedup before send (load_settings defaults to enforce)
    url_dedup_mode: str = "off"  # off | shadow | enforce
    url_dedup_api: str = "https://url-check.exorde.network"
    url_dedup_batch: int = 48
    url_dedup_timeout_sec: float = 5.0
    url_dedup_ttl_sec: float = 259_200.0
    url_dedup_cache_max: int = 200_000
    url_dedup_proxy: str = ""


def _env_dedup_mode() -> str:
    mode = _env_str("URL_DEDUP_MODE", "enforce").lower() or "enforce"
    if mode not in ("off", "shadow", "enforce"):
        raise ValueError(f"URL_DEDUP_MODE must be off, shadow or enforce, got {mode!r}")
    return mode


def load_settings(env_file: str | None = ".env") -> Settings:
    if env_file and Path(env_file).exists():
        load_dotenv(env_file, override=False)
    return Settings(
        collector_url=_env_str("COLLECTOR_URL", "http://127.0.0.1:9000/store_items"),
        request_timeout=_env_float("REQUEST_TIMEOUT", 20),
        max_concurrency=_env_int("MAX_CONCURRENCY", 20),
        account_cooldown_sec=_env_float("ACCOUNT_COOLDOWN_SEC", 8),
        max_fails_before_disable=_env_int("MAX_FAILS_BEFORE_DISABLE", 8),
        rate_limit_backoff_sec=_env_float("RATE_LIMIT_BACKOFF_SEC", 300),
        target_items_per_sec=_env_float("TARGET_ITEMS_PER_SEC", 15),
        dry_run=_env_bool("DRY_RUN", False),
        log_level=_env_str("LOG_LEVEL", "INFO").upper(),
        x_bearer_token=_env_str("X_BEARER_TOKEN"),
        config_file=_env_str("CONFIG_FILE", "config.yaml"),
        accounts_file=_env_str("ACCOUNTS_FILE", "accounts/accounts.json"),
        out_dir=_env_str("OUT_DIR", "out"),
        har_dir=_env_str("HAR_DIR", "HAR"),
        vpn_subscription_url=_env_str("VPN_SUBSCRIPTION_URL"),
        vpn_subscription_refresh_sec=_env_int("VPN_SUBSCRIPTION_REFRESH_SEC", 3600),
        vpn_subscription_user_agent=_env_str("VPN_SUBSCRIPTION_USER_AGENT"),
        nodes_file=_env_str("NODES_FILE", "nodes.txt"),
        singbox_config=_env_str("SINGBOX_CONFIG", "singbox-runtime.json"),
        node_ports_file=_env_str("NODE_PORTS_FILE", "node_ports.json"),
        proxy_base_port=_env_int("PROXY_BASE_PORT", 12000),
        singbox_enabled=_env_bool("SINGBOX_ENABLED", True),
        rebind_on_dead_node=_env_bool("REBIND_ON_DEAD_NODE", False),
        community_max_pages=max(1, _env_int("COMMUNITY_MAX_PAGES", 3)),
        community_interval_hot_sec=_env_float("COMMUNITY_INTERVAL_HOT_SEC", 25),
        community_interval_cold_sec=_env_float("COMMUNITY_INTERVAL_COLD_SEC", 120),
        community_interval_jitter=min(max(_env_float("COMMUNITY_INTERVAL_JITTER", 0.2), 0.0), 0.9),
        community_page_delay_sec=max(0.0, _env_float("COMMUNITY_PAGE_DELAY_SEC", 0.5)),
        community_retry_sec=max(0.0, _env_float("COMMUNITY_RETRY_SEC", 3)),
        max_workers=max(0, _env_int("MAX_WORKERS", 0)),
        metrics_interval_sec=max(1.0, _env_float("METRICS_INTERVAL_SEC", 60)),
        min_account_gap_sec=max(0.0, _env_float("MIN_ACCOUNT_GAP_SEC", 15)),
        account_gap_jitter_sec=max(0.0, _env_float("ACCOUNT_GAP_JITTER_SEC", 5)),
        rl_low_threshold=_env_int("RL_LOW_THRESHOLD", 50),
        rl_critical_threshold=_env_int("RL_CRITICAL_THRESHOLD", 10),
        rl_low_gap_sec=max(0.0, _env_float("RL_LOW_GAP_SEC", 60)),
        rl_critical_gap_sec=max(0.0, _env_float("RL_CRITICAL_GAP_SEC", 300)),
        fail_cooldown_base_sec=max(0.0, _env_float("FAIL_COOLDOWN_BASE_SEC", 60)),
        fail_cooldown_max_sec=max(0.0, _env_float("FAIL_COOLDOWN_MAX_SEC", 1800)),
        account_state_file=_env_str("ACCOUNT_STATE_FILE", "accounts/state.json"),
        page_sticky_account=_env_bool("PAGE_STICKY_ACCOUNT", False),
        force_regen_ua=_env_bool("FORCE_REGEN_UA", False),
        profiles_dir=_env_str("PROFILES_DIR", "profiles"),
        profile_max_mb=max(10, _env_int("PROFILE_MAX_MB", 150)),
        community_early_stop=_env_bool("COMMUNITY_EARLY_STOP", True),
        community_interval_deep_cold_sec=max(0.0, _env_float("COMMUNITY_INTERVAL_DEEP_COLD_SEC", 600)),
        community_deep_cold_after=max(0, _env_int("COMMUNITY_DEEP_COLD_AFTER", 3)),
        config_reload_sec=max(0.0, _env_float("CONFIG_RELOAD_SEC", 60)),
        seen_max_size=max(1000, _env_int("SEEN_MAX_SIZE", 500_000)),
        url_dedup_mode=_env_dedup_mode(),
        url_dedup_api=_env_str("URL_DEDUP_API") or "https://url-check.exorde.network",
        url_dedup_batch=max(1, _env_int("URL_DEDUP_BATCH", 48)),
        url_dedup_timeout_sec=max(0.1, _env_float("URL_DEDUP_TIMEOUT_SECONDS", 5)),
        url_dedup_ttl_sec=max(0.0, _env_float("URL_DEDUP_TTL_SECONDS", 259_200)),
        url_dedup_cache_max=max(1, _env_int("URL_DEDUP_CACHE_MAX", 200_000)),
        url_dedup_proxy=_env_str("URL_DEDUP_PROXY"),
    )


def load_app_config(path: str) -> AppConfig:
    """Read config.yaml (layout: targets.communities / filters / polling)."""
    with open(path, "r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}
    return AppConfig(
        communities=(raw.get("targets") or {}).get("communities") or [],
        filters=raw.get("filters") or {},
        polling=raw.get("polling") or {},
    )
