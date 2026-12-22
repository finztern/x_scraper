#!/bin/sh
set -e
# wait for sing-box only when the scraper itself is started (tests and other commands run right away)
if [ "$*" = "python main.py" ]; then
    python scripts/docker_wait_socks.py --timeout 120
fi
exec "$@"
