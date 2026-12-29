#!/usr/bin/env bash
# Keeps app_server + bot running in background until manually stopped (STOP file or /api/bot/stop).
set -u
BASE="$(cd "$(dirname "$0")" && pwd)"
cd "$BASE"
PY="/data/user/0/ai.antigem/files/usr/bin/python3"
LOG="$BASE/logs/watchdog.out"
mkdir -p "$BASE/logs"

log(){ echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $*" >> "$LOG"; }

# prevent duplicate watchdogs
if [ -f "$BASE/logs/watchdog.pid" ]; then
  old=$(cat "$BASE/logs/watchdog.pid" 2>/dev/null || true)
  if [ -n "$old" ] && kill -0 "$old" 2>/dev/null && [ "$old" != "$$" ]; then
    echo "watchdog already running pid=$old"
    exit 0
  fi
fi
echo $$ > "$BASE/logs/watchdog.pid"
log "watchdog started pid=$$"

while true; do
  # app_server
  if ! curl -s -m 3 http://127.0.0.1:8765/api/status >/dev/null 2>&1; then
    log "app_server down; restarting"
    nohup "$PY" -u app_server.py >> "$BASE/logs/app_server.out" 2>&1 &
    echo $! > "$BASE/logs/app_server.pid"
    sleep 3
  fi

  # bot (only if not manually stopped)
  if [ ! -f "$BASE/STOP" ]; then
    running=$(curl -s -m 3 -X GET http://127.0.0.1:8765/api/status 2>/dev/null | "$PY" -c "import sys,json; d=json.load(sys.stdin); print('1' if d.get('bot',{}).get('running') else '0')" 2>/dev/null || echo "0")
    if [ "$running" != "1" ]; then
      log "bot not running; starting"
      curl -s -m 5 -X POST http://127.0.0.1:8765/api/bot/start >> "$LOG" 2>&1 || true
    fi
  fi
  sleep 30
done
