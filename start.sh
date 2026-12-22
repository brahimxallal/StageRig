#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
python3 setup.py --install
if ! lsof -iTCP:8765 -sTCP:LISTEN >/dev/null 2>&1; then
  nohup python3 server.py >/dev/null 2>&1 &
  sleep 1
fi
URL="http://127.0.0.1:8765/connect"
if command -v open >/dev/null 2>&1; then open "$URL"; elif command -v xdg-open >/dev/null 2>&1; then xdg-open "$URL"; else echo "Open $URL"; fi