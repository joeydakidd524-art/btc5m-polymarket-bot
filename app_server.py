#!/usr/bin/env python3
"""Mobile web app (PWA) server for the BTC 5m paper bot.

Stdlib only. Serves mobile/ statically and a small JSON API:
  GET  /api/status   live window (BRTI vs priceToBeat, bid/ask, fair %,
                     signals, chart series) + paper stats + bot state
  GET  /api/report   settled paper trades per strategy
  POST /api/bot/start  start the paper loop (removes STOP, spawns bot)
  POST /api/bot/stop   write STOP (kill switch) and stop the loop

Binds to 127.0.0.1 by default: open it on this phone. There is NO live
trading control here — the bot stays dry-run/paper unless the operator
sets POLYMARKET_LIVE_TRADING=1 themselves in a shell (see README).
"""
import json
import os
import signal
import subprocess
import sys
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

BASE = Path(__file__).resolve().parent
MOBILE = BASE / "mobile"
LOGS = BASE / "logs"
PID_FILE = LOGS / "bot.pid"
BOT_OUT = LOGS / "bot.out"
sys.path.insert(0, str(BASE))
import btc5m_bot as bot  # noqa: E402

HOST = os.environ.get("BOT_APP_HOST", "127.0.0.1")
PORT = int(os.environ.get("BOT_APP_PORT", "8765"))
CACHE_SECONDS = 4

_cache = {"ts": 0.0, "data": None}
_lock = threading.Lock()


def pid_alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    try:  # reap zombie children we spawned (kill(pid,0) succeeds for zombies)
        wpid, _ = os.waitpid(pid, os.WNOHANG)
        if wpid == pid:
            return False
    except ChildProcessError:
        pass  # not our child: fall through to /proc check
    proc = Path(f"/proc/{pid}")
    try:
        cmdline = (proc / "cmdline").read_bytes()
        if b"btc5m_bot.py" not in cmdline:
            return False
        if (proc / "status").read_text().splitlines()[2].endswith("Z"):
            return False
        return True
    except OSError:
        return False


def bot_state():
    pid = None
    if PID_FILE.exists():
        try:
            pid = int(PID_FILE.read_text().strip())
        except (ValueError, OSError):
            pid = None
    running = bool(pid and pid_alive(pid))
    return {"running": running, "pid": pid if running else None,
            "stopped_by_kill_switch": bot.STOP_FILE.exists()}


def start_bot():
    st = bot_state()
    if st["running"]:
        return {**st, "started": False, "note": "already running"}
    bot.STOP_FILE.unlink(missing_ok=True)
    LOGS.mkdir(parents=True, exist_ok=True)
    out = open(BOT_OUT, "ab")
    proc = subprocess.Popen(
        [sys.executable, "-u", str(BASE / "btc5m_bot.py")],
        stdout=out, stderr=subprocess.STDOUT, start_new_session=True,
        cwd=str(BASE))
    PID_FILE.write_text(str(proc.pid))
    return {"running": True, "pid": proc.pid, "started": True}


def stop_bot(timeout_s=10):
    bot.STOP_FILE.touch(exist_ok=True)  # bot loop exits on next poll
    st = bot_state()
    pid = st["pid"]
    if pid:
        deadline = time.time() + timeout_s
        while time.time() < deadline and pid_alive(pid):
            time.sleep(0.25)
        if pid_alive(pid):  # paper loop should have exited; be polite, then firm
            os.kill(pid, signal.SIGTERM)
            time.sleep(1)
            if pid_alive(pid):
                os.kill(pid, signal.SIGKILL)
    st = bot_state()
    return {**st, "started": False, "stopped": True}


def paper_summary():
    trades = bot._load_jsonl(LOGS / "paper_trades.jsonl")
    res_rows = bot._load_jsonl(LOGS / "resolutions.jsonl")
    res = {r["market_slug"]: (r["priceToBeat"], r["settlementPrice"]) for r in res_rows}
    settled = [t for t in bot.settle_paper_trades(trades, res)
               if t["outcome"] != "unresolved"]
    per = {}
    for t in settled:
        s = per.setdefault(t["strategy"], {"trades": 0, "wins": 0, "pnl_net": 0.0,
                                           "pnl_gross_fee": 0.0, "stake": 0.0})
        s["trades"] += 1
        s["wins"] += 1 if t["outcome"] == "won" else 0
        s["pnl_net"] += t["pnl_net_of_rebate"]
        s["pnl_gross_fee"] += t["pnl_gross_fee"]
        s["stake"] += t["contracts"] * t["paid_price"]
    for s in per.values():
        s["win_rate"] = round(s["wins"] / s["trades"], 4) if s["trades"] else 0.0
    recent = sorted(settled, key=lambda t: t.get("ts", ""), reverse=True)[:10]
    return {"total_logged": len(trades), "resolved": len(settled),
            "per_strategy": per, "recent": recent}


def verdict_summary():
    """Per-window locked verdicts (BUY_UP/BUY_DOWN/NO_TRADE) with outcomes."""
    rows = bot._load_jsonl(LOGS / "verdicts.jsonl")
    res = {r["market_slug"]: (r["priceToBeat"], r["settlementPrice"])
           for r in bot._load_jsonl(LOGS / "resolutions.jsonl")}
    out, trades, wins, resolved_trades = [], 0, 0, 0
    for v in reversed(rows):
        r = res.get(v["market_slug"])
        outcome = "pending"
        if r:
            ptb, settle = r
            up_wins = settle >= ptb - 1e-9
            v = {**v, "would_up": bool(up_wins)}
            if v["action"] == "BUY_UP":
                outcome = "won" if up_wins else "lost"
            elif v["action"] == "BUY_DOWN":
                outcome = "lost" if up_wins else "won"
            else:
                outcome = "no_trade"
        if v["action"] in ("BUY_UP", "BUY_DOWN"):
            trades += 1
            if outcome in ("won", "lost"):
                resolved_trades += 1
                wins += 1 if outcome == "won" else 0
        out.append({**v, "outcome": outcome})
    return {"total": len(rows), "trade_signals": trades,
            "trade_wins": wins, "resolved_trade_signals": resolved_trades,
            "trade_win_rate": round(wins / resolved_trades, 4) if resolved_trades else 0.0,
            "no_trade": len(rows) - trades,
            "recent": out[:12]}


def calibration_summary():
    """How exact the BRTI candle series is vs Polymarket's published stamps."""
    rows = bot._load_jsonl(LOGS / "calibration.jsonl")
    if not rows:
        return {"windows": 0, "mae_diff_usd": None, "mae_ptb_usd": None}
    n = len(rows)
    return {"windows": n,
            "mae_diff_usd": round(sum(abs(r["err_diff"]) for r in rows) / n, 2),
            "mae_ptb_usd": round(sum(abs(r["err_ptb"]) for r in rows) / n, 2),
            "mae_settle_usd": round(sum(abs(r["err_settle"]) for r in rows) / n, 2)}


def live_snapshot():
    start = bot.window_start()
    now = int(time.time())
    market = bot.fetch_market(start)
    if not market:
        return {"error": "current market not found", "window_start": start}
    apt = market.get("assetPriceTerms") or {}
    bid, ask = bot.get_bid_ask(market)
    candles = bot.fetch_brti_candles(start - 180, now)
    signals, debug = bot.evaluate_window(start, market, bid, ask, candles, now)
    ticks = bot.reconstruct_ticks(candles)
    if ticks:
        series = [{"t": t, "c": round(v, 2)} for t, v in sorted(ticks.items())
                  if t >= start]
    else:
        series = [{"t": int(c["timestamp"]), "c": float(c["close"])}
                  for c in candles if int(c["timestamp"]) >= start]
    return {
        "window_start": start, "window_end": start + 300, "now": now,
        "remaining_s": start + 300 - now,
        "status": market.get("status"), "market_slug": market["slug"],
        "event_slug": apt.get("slug"),
        "bid_yes": bid, "ask_yes": ask,
        "price_to_beat": debug.get("priceToBeat"),
        "current_brti": debug.get("current_brti"),
        "projected_settlement": debug.get("projected_settlement"),
        "projected_settlement_corrected": debug.get("projected_settlement_corrected"),
        "chart": apt.get("chart"),
        "diff_vs_price_to_beat": debug.get("diff_vs_published_ptb"),
        "fair_up": debug.get("fair_up"),
        "z": debug.get("z"),
        "series": series,
        "signals": signals,
        "reason": debug.get("reason"),
    }


def status_snapshot(force=False):
    with _lock:
        if not force and _cache["data"] is not None and \
                time.time() - _cache["ts"] < CACHE_SECONDS:
            return _cache["data"]
        data = {"server_time": int(time.time()), "bot": bot_state(),
                "settings": {
                    "target_profit_usd": bot.TARGET_PROFIT,
                    "max_stake_per_window_usd": bot.MAX_STAKE_PER_WINDOW,
                    "min_edge": bot.MIN_EDGE,
                    "trade_remaining_s": [bot.TRADE_REMAINING_MIN,
                                          bot.TRADE_REMAINING_MAX],
                    "cheap_yes_max_ask": bot.CHEAP_YES_MAX_ASK,
                    "max_contracts": bot.MAX_CONTRACTS,
                    "fee_rebate_keep": bot.REBATE_KEEP,
                    "min_sigma_proj_usd": bot.MIN_SIGMA_PROJ,
                    "verdict_lock_remaining_s": bot.VERDICT_LOCK_REMAINING_S,
                }}
        try:
            data["live"] = live_snapshot()
        except Exception as e:  # gateway hiccup: app still shows P&L/bot state
            data["live"] = {"error": f"{type(e).__name__}: {e}"}
        data["paper"] = paper_summary()
        data["verdicts"] = verdict_summary()
        data["calibration"] = calibration_summary()
        cur = data.get("live") or {}
        slug = cur.get("market_slug")
        recent = data["verdicts"]["recent"]
        data["live"]["verdict"] = next(
            (v for v in recent if v["market_slug"] == slug), None) \
            if isinstance(cur, dict) else None
        _cache.update(ts=time.time(), data=data)
        return data


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(MOBILE), **kw)

    def log_message(self, fmt, *args):  # keep phone shell quiet-ish
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        # The Android APK loads the shell from file:// and calls this API
        # cross-origin; localhost-only bind keeps this safe on-device.
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "86400")
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/api/status":
            return self._json(status_snapshot())
        if path == "/api/report":
            return self._json({**paper_summary(), "verdicts": verdict_summary(),
                               "calibration": calibration_summary()})
        if path == "/api/health":
            return self._json({"ok": True, "bot": bot_state()})
        if path in ("/", ""):
            self.path = "/index.html"
        return super().do_GET()

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            if path == "/api/bot/start":
                out = start_bot()
            elif path == "/api/bot/stop":
                out = stop_bot()
            else:
                return self._json({"error": "not found"}, 404)
        except Exception as e:
            return self._json({"error": f"{type(e).__name__}: {e}"}, 500)
        # refresh cached bot state on next status call
        _cache.update(ts=0.0, data=None)
        return self._json(out)


def main():
    if not MOBILE.exists():
        raise SystemExit(f"missing mobile dir: {MOBILE}")
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"BTC 5m app: http://{HOST}:{PORT}  (paper only, Ctrl-C to stop)")
    srv.serve_forever()


if __name__ == "__main__":
    main()
