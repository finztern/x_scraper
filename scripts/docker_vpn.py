#!/usr/bin/env python3
"""vpn container: subscription -> nodes file -> sing-box config -> supervised `sing-box run`.

The process never exits after a successful start: the parser shares this container's network namespace, so
sing-box is restarted in place (crash or changed node list) instead of restarting the container.
"""
from __future__ import annotations

import logging
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import Settings, load_settings  # noqa: E402
from src.proxy_sandbox import prepare_sandbox  # noqa: E402
from src.subscription import SubscriptionError, sync_nodes_file  # noqa: E402
from src.utils import safe_error  # noqa: E402

log = logging.getLogger("vpn")


def build(settings: Settings) -> bool:
    """(Re)build nodes file + config with the parser's own code. Returns True if the config changed."""
    sync_nodes_file(
        settings.vpn_subscription_url, settings.nodes_file, 30, settings.vpn_subscription_user_agent
    )
    state = prepare_sandbox(
        settings.nodes_file, settings.singbox_config, settings.node_ports_file, settings.proxy_base_port
    )
    return state.config_changed


def check(settings: Settings) -> bool:
    return subprocess.run(["sing-box", "check", "-c", settings.singbox_config]).returncode == 0


def start(settings: Settings) -> subprocess.Popen:
    log.info("starting sing-box")
    return subprocess.Popen(["sing-box", "run", "-c", settings.singbox_config])


def terminate(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=8)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = load_settings()
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())

    try:
        build(settings)
    except (SubscriptionError, RuntimeError, OSError, ValueError) as exc:
        log.error(
            "cannot start: %s. Set VPN_SUBSCRIPTION_URL in .env or put vless/hysteria2 links into ./%s",
            safe_error(exc, settings.vpn_subscription_url),
            settings.nodes_file,
        )
        stop.wait(10)  # do not spin in the docker restart loop
        return 1
    if not check(settings):
        log.error("sing-box rejected %s (see the message above)", settings.singbox_config)
        stop.wait(10)
        return 1

    proc = start(settings)
    refresh = settings.vpn_subscription_refresh_sec if settings.vpn_subscription_url else 0
    next_refresh = time.monotonic() + refresh
    while not stop.wait(1):
        if proc.poll() is not None:
            log.error("sing-box exited with code %s, restarting in 5s", proc.returncode)
            if stop.wait(5):
                break
            proc = start(settings)
        if refresh > 0 and time.monotonic() >= next_refresh:
            next_refresh = time.monotonic() + refresh
            try:
                if build(settings) and check(settings):
                    log.warning("node list changed: restarting sing-box")
                    terminate(proc)
                    proc = start(settings)
            except (SubscriptionError, RuntimeError, OSError, ValueError) as exc:
                log.warning("subscription refresh failed: %s", safe_error(exc, settings.vpn_subscription_url))
    terminate(proc)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
