#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
TS="$(date -u +%Y%m%d-%H%M%S)"
OUT="${1:-$DIR/backups/waan-backup-$TS}"
mkdir -p "$OUT"
cp -a .env "$OUT/" 2>/dev/null || true
cp -a logs/learned.json logs/paper_trades.jsonl logs/resolutions.jsonl logs/verdicts.jsonl logs/window_profiles.jsonl logs/calibration.jsonl logs/candidates.jsonl logs/orders.jsonl logs/live_positions.jsonl logs/cashouts.jsonl "$OUT/" 2>/dev/null || true
echo "backup: $OUT"
