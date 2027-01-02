#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
for name in bot app_server; do
  if [ -f "logs/${name}.pid" ]; then
    pid="$(cat "logs/${name}.pid" 2>/dev/null || true)"
    if [ -n "${pid:-}" ] && kill -0 "$pid" 2>/dev/null; then
      kill "$pid" 2>/dev/null || true
      echo "stopped $name ($pid)"
    fi
    rm -f "logs/${name}.pid"
  fi
done
# also stop by pattern as fallback
pkill -f "python3 btc5m_bot.py" 2>/dev/null || true
pkill -f "python3 app_server.py" 2>/dev/null || true
echo "WAAN stopped"
