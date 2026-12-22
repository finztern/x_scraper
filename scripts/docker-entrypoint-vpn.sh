#!/bin/sh
set -e
if [ "${SINGBOX_ENABLED:-true}" = "false" ]; then
    echo "SINGBOX_ENABLED=false: sing-box is not started, this container only holds the network"
    exec sleep infinity
fi
exec python scripts/docker_vpn.py
