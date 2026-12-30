#!/usr/bin/env bash
# Start the Harlow & Co. local server (booking + staff dashboards + landing page).
cd "$(dirname "$0")"
exec python3 server.py "${1:-8001}"
