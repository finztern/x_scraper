#!/usr/bin/env python3
"""Optional CLI: (re)build nodes.txt from the subscription and generate the sing-box config.

    python scripts/gen_singbox_config.py            # use VPN_SUBSCRIPTION_URL if set, else local nodes.txt
    python scripts/gen_singbox_config.py --no-fetch # only local nodes.txt
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import load_settings  # noqa: E402
from src.proxy_sandbox import prepare_sandbox  # noqa: E402
from src.subscription import sync_nodes_file  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--no-fetch", action="store_true", help="skip subscription download")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    settings = load_settings()
    url = "" if args.no_fetch else settings.vpn_subscription_url
    sync_nodes_file(url, settings.nodes_file, user_agent=settings.vpn_subscription_user_agent)
    state = prepare_sandbox(settings.nodes_file, settings.singbox_config, settings.node_ports_file, settings.proxy_base_port)
    ports = sorted(state.ports[t] for t in state.active_tags())
    print(f"nodes: {len(state.nodes)}, ports {ports[0]}..{ports[-1]}, config: {settings.singbox_config}")
    print(f"run: sing-box run -c {settings.singbox_config}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
