#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
for name in bot app_server; do
  if [ -f "logs/${name}.pid" ] && kill -0 "$(cat "logs/${name}.pid")" 2>/dev/null; then
    echo "$name: running (pid $(cat logs/${name}.pid))"
  else
    echo "$name: not running"
  fi
done
curl -s http://127.0.0.1:8765/api/health 2>/dev/null || echo "api: unreachable"
