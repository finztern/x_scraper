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
        target_items_per_sec=_env_float("TARGET_ITEMS_PER_SEC", 10),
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
