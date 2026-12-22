#!/usr/bin/env python3
"""Exit 0 when sing-box listens on a local SOCKS port of the generated config.

Without --timeout: one check (compose healthcheck). With --timeout N: retry for N seconds (parser start).
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import time

SINGBOX_CONFIG = os.environ.get("SINGBOX_CONFIG") or "state/singbox-runtime.json"


def listening() -> bool:
    try:
        with open(SINGBOX_CONFIG, encoding="utf-8") as fh:
            port = json.load(fh)["inbounds"][0]["listen_port"]
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except (OSError, ValueError, KeyError, IndexError):
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", type=float, default=0)
    args = parser.parse_args()
    if os.environ.get("SINGBOX_ENABLED", "").strip().lower() in ("0", "false", "no", "off"):
        return 0
    deadline = time.monotonic() + args.timeout
    attempt = 0
    while True:
        if listening():
            return 0
        if time.monotonic() >= deadline:
            print(f"sing-box SOCKS is not listening (config: {SINGBOX_CONFIG})", flush=True)
            return 1
        attempt += 1
        if attempt % 5 == 1:
            print("waiting for sing-box SOCKS...", flush=True)
        time.sleep(1)


if __name__ == "__main__":
    raise SystemExit(main())
