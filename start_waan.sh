#!/data/data/com.termux/files/usr/bin/bash
# WAAN standalone launcher (no AntiGem required). Runs with local Python.
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
mkdir -p logs
export FORCE_MICRO_LIVE=0
export PAPER_BANKROLL_USD="${PAPER_BANKROLL_USD:-11}"

if [ -f logs/app_server.pid ] && kill -0 "$(cat logs/app_server.pid)" 2>/dev/null; then
  echo "app_server already running (pid $(cat logs/app_server.pid))"
else
  nohup python3 app_server.py > logs/app_server.log 2>&1 < /dev/null &
  echo $! > logs/app_server.pid
  echo "app_server started (pid $!)"
fi

if [ -f logs/bot.pid ] && kill -0 "$(cat logs/bot.pid)" 2>/dev/null; then
  echo "bot already running (pid $(cat logs/bot.pid))"
else
  nohup python3 btc5m_bot.py > logs/bot.papermode.log 2>&1 < /dev/null &
  echo $! > logs/bot.pid
  echo "bot started (pid $!)"
fi
