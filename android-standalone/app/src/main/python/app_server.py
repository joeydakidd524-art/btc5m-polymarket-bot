#!/usr/bin/env python3
"""Mobile web app (PWA) server for the BTC 5m paper bot.

Stdlib only. Serves mobile/ statically and a small JSON API:
  GET  /api/status   live window (BRTI vs priceToBeat, bid/ask, fair %,
                     signals, chart series) + paper stats + bot state
  GET  /api/stream   SSE live snapshots, pushed on every background refresh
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
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse
import urllib.request
import urllib.error

CODE_DIR = Path(__file__).resolve().parent
# Android APK: WAAN_APP_DIR points at the writable data dir (.env + logs).
DATA_DIR = Path(os.environ.get("WAAN_APP_DIR") or CODE_DIR)
BASE = DATA_DIR
MOBILE = CODE_DIR / "mobile"
LOGS = DATA_DIR / "logs"
PID_FILE = LOGS / "bot.pid"
BOT_OUT = LOGS / "bot.out"
sys.path.insert(0, str(CODE_DIR))
from env_file import load_env_file
load_env_file(DATA_DIR / ".env")
import btc5m_bot as bot  # noqa: E402

APP_CONTROL_TOKEN = os.environ.get("APP_CONTROL_TOKEN", "").strip()

# Seed committed research/log data into writable logs/ on fresh deploys (Render/APK).
SEED_CANDIDATES = [CODE_DIR / "seed", CODE_DIR / "seed_data" / "logs", CODE_DIR / "seed_data"]
try:
    LOGS.mkdir(parents=True, exist_ok=True)
    for SEED in SEED_CANDIDATES:
        if not SEED.exists():
            continue
        for name in ("paper_trades.jsonl","verdicts.jsonl","window_profiles.jsonl","calibration.jsonl","resolutions.jsonl","learned.json","orders.jsonl"):
            dst = LOGS / name
            src = SEED / name
            if src.exists() and (not dst.exists() or dst.stat().st_size == 0):
                shutil.copy2(src, dst)
except Exception:
    pass

PORT = int(os.environ.get("PORT", os.environ.get("BOT_APP_PORT", "8765")))
try:
    from app_version import APP_VERSION as _FILE_VERSION
except Exception:
    _FILE_VERSION = "1.0.5"
APP_VERSION = os.environ.get("WAAN_APP_VERSION", _FILE_VERSION)
GITHUB_REPO = os.environ.get("WAAN_UPDATE_REPO", "joeydakidd524-art/btc5m-polymarket-bot")
UPDATE_ASSET_NAME = os.environ.get("WAAN_UPDATE_ASSET", "WAAN-all-in-one.apk")


def _version_tuple(v):
    parts = []
    for x in str(v or "").strip().lstrip("v").split("."):
        try:
            parts.append(int(x))
        except Exception:
            parts.append(0)
    return tuple(parts or [0])


def check_for_update():
    """Check GitHub latest release for a newer WAAN APK (public repo, no token)."""
    api = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
    req = urllib.request.Request(api, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": f"WAAN/{APP_VERSION}",
    })
    with urllib.request.urlopen(req, timeout=10) as r:
        rel = json.loads(r.read().decode("utf-8", errors="replace"))
    tag = str(rel.get("tag_name") or rel.get("name") or "").strip()
    latest = tag.lstrip("v")
    asset_url = None
    asset_name = None
    for a in (rel.get("assets") or []):
        name = str(a.get("name") or "")
        if name.lower().endswith(".apk"):
            asset_url = a.get("browser_download_url")
            asset_name = name
            if name == UPDATE_ASSET_NAME:
                break
    available = bool(latest) and _version_tuple(latest) > _version_tuple(APP_VERSION) and bool(asset_url)
    return {
        "ok": True,
        "current_version": APP_VERSION,
        "latest_version": latest,
        "latest_tag": tag,
        "update_available": available,
        "asset_name": asset_name,
        "download_url": asset_url,
        "release_url": rel.get("html_url"),
        "notes": (rel.get("body") or "")[:500],
        "repo": GITHUB_REPO,
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def download_update_apk(url, dest_name="WAAN-update.apk"):
    """Download update APK to Downloads (or app tmp). Returns path."""
    if not url or not str(url).startswith("https://"):
        raise ValueError("invalid download url")
    # constrain to GitHub release URLs for safety
    allowed_prefixes = (
        f"https://github.com/{GITHUB_REPO}/releases/download/",
        "https://objects.githubusercontent.com/",
        "https://github.com/",
    )
    if not any(str(url).startswith(p) for p in allowed_prefixes):
        raise ValueError("download url not allowed")
    downloads = Path("/storage/emulated/0/Download")
    dest_dir = downloads if downloads.exists() else (DATA_DIR / "updates")
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / dest_name
    req = urllib.request.Request(str(url), headers={"User-Agent": f"WAAN/{APP_VERSION}"})
    tmp = dest.with_suffix(".apk.part")
    with urllib.request.urlopen(req, timeout=120) as r, open(tmp, "wb") as f:
        while True:
            chunk = r.read(1024 * 256)
            if not chunk:
                break
            f.write(chunk)
    tmp.replace(dest)
    return str(dest)
HOST = os.environ.get("BOT_APP_HOST", "127.0.0.1")  # localhost-only by default for personal use
# Set BOT_APP_HOST=0.0.0.0 explicitly only if you intentionally need LAN/cloud access.
CACHE_SECONDS = 5        # max staleness of a cached status snapshot (fresher chart)
BACKGROUND_REFRESH_SECONDS = 45  # perf: reduce CPU/heat; rollover wake still happens
STREAM_SECONDS = 30       # SSE push cadence (background loop refreshes at same rate)
IDLE_REFRESH_SECONDS = 180  # when no UI client has polled recently, refresh rarely (perf)
GATEWAY_TIMEOUT = 6      # bound app requests so a slow gateway never freezes the UI

_cache = {"ts": 0.0, "data": None, "window": None}
_lock = threading.Lock()
_refreshing = threading.Lock()  # single-flight guard: at most one refresh
_refresh_stop = threading.Event()
_last_client_ts = 0.0
_last_client_lock = threading.Lock()

def _mark_client_seen():
    global _last_client_ts
    with _last_client_lock:
        _last_client_ts = time.time()

def _ui_recently_active(max_age=90):
    with _last_client_lock:
        ts = _last_client_ts
    return ts > 0 and (time.time() - ts) <= max_age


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


_RISK_CACHE = {"ts": 0.0, "data": None}
_RISK_LOCK = threading.Lock()

def _kill_switch_cached(ttl=5.0):
    now = time.time()
    with _RISK_LOCK:
        if _RISK_CACHE["data"] is not None and now - _RISK_CACHE["ts"] < ttl:
            return _RISK_CACHE["data"]
    try:
        ks = bot.kill_switch_reason()
    except Exception:
        ks = {"triggered": False, "reason": None}
    with _RISK_LOCK:
        _RISK_CACHE["data"] = ks
        _RISK_CACHE["ts"] = now
    return ks


def _heartbeat_fresh(max_age_s=45):
    try:
        hb = LOGS / "bot.heartbeat"
        return hb.exists() and (time.time() - hb.stat().st_mtime) <= max_age_s
    except OSError:
        return False

def bot_state():
    pid = None
    if PID_FILE.exists():
        try:
            pid = int(PID_FILE.read_text().strip())
        except (ValueError, OSError):
            pid = None
    proc_running = bool(pid and pid_alive(pid))
    # Android standalone runs the bot as an in-process thread: PID/cmdline checks
    # do not match, so trust the in-process flag and the loop heartbeat.
    inproc = bool(getattr(bot, "IN_PROCESS_RUNNING", False))
    hb = _heartbeat_fresh()
    running = proc_running or inproc or hb
    ks = _kill_switch_cached()
    return {"running": running,
            "pid": (pid if proc_running else (os.getpid() if (inproc or hb) else None)),
            "in_process": bool(inproc or hb) and not proc_running,
            "heartbeat_fresh": hb,
            "stopped_by_kill_switch": bot.STOP_FILE.exists(),
            "kill_switch": ks}


def start_bot():
    st = bot_state()
    if st["running"]:
        return {**st, "started": False, "note": "already running"}
    bot.STOP_FILE.unlink(missing_ok=True)
    LOGS.mkdir(parents=True, exist_ok=True)
    out = open(BOT_OUT, "ab")
    proc = subprocess.Popen(
        [sys.executable, "-u", str(CODE_DIR / "btc5m_bot.py")],
        stdout=out, stderr=subprocess.STDOUT, start_new_session=True,
        cwd=str(DATA_DIR), env={**os.environ, "WAAN_APP_DIR": str(DATA_DIR)})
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
    trades = [t for t in bot._load_jsonl(LOGS / "paper_trades.jsonl")
              if t.get("strategy") == "A_projection"]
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
    # forced vs normal (end-of-window fallback) breakdown
    by_type = {}
    for label, rows in [("forced_best_window", [t for t in settled if t.get("forced_best_window_trade")]),
                        ("normal", [t for t in settled if not t.get("forced_best_window_trade")])]:
        if not rows:
            by_type[label] = {"trades": 0, "wins": 0, "win_rate": 0.0, "pnl_net": 0.0}
            continue
        wins = sum(1 for t in rows if t["outcome"] == "won")
        by_type[label] = {"trades": len(rows), "wins": wins,
                          "win_rate": round(wins/len(rows), 4),
                          "pnl_net": round(sum(t["pnl_net_of_rebate"] for t in rows), 4)}
    recent = sorted(settled, key=lambda t: t.get("ts", ""), reverse=True)[:10]
    return {"total_logged": len(trades), "resolved": len(settled),
            "per_strategy": per, "by_type": by_type, "recent": recent}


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


def profile_summary():
    """Behaviour profiles aggregated: regimes, continuation, market lag."""
    rows = bot._load_jsonl(LOGS / "window_profiles.jsonl")
    regimes = {}
    for r in rows:
        if r.get("range_final") is None or not r.get("priceToBeat"):
            continue
        bps = r["range_final"] / r["priceToBeat"] * 10000
        reg = "low (<5bps)" if bps < 5 else "mid (5-15bps)" if bps < 15 else "high (>15bps)"
        s = regimes.setdefault(reg, {"n": 0, "ups": 0, "abs_total": 0.0})
        s["n"] += 1; s["ups"] += 1 if r.get("outcome_up") else 0
        s["abs_total"] += abs(r.get("total_diff") or 0)
    for s in regimes.values():
        s["up_rate"] = round(s["ups"] / s["n"], 4) if s["n"] else 0.0
        s["avg_abs_total"] = round(s["abs_total"] / s["n"], 2) if s["n"] else 0.0
    cont_n = cont = 0
    for r in rows:
        avgs = r.get("seg_avgs") or []
        if len(avgs) == 6 and all(a is not None for a in avgs):
            mid, fin = avgs[4] - avgs[1], avgs[5] - avgs[4]
            if mid and fin:
                cont_n += 1; cont += 1 if (mid > 0) == (fin > 0) else 0
    winner_ask = {}
    for target in ("130", "65", "35"):
        vals = [(r.get("winner_ask_at") or {}).get(target, {}).get("ask")
                for r in rows]
        vals = [v for v in vals if v is not None]
        winner_ask[target] = {"n": len(vals),
                              "mean": round(sum(vals) / len(vals), 4) if vals else None}
    ups = [r for r in rows if r.get("outcome_up")]
    dns = [r for r in rows if r.get("outcome_up") is False]
    def avg(rs, k):
        vals = [r[k] for r in rs if r.get(k) is not None]
        return round(sum(vals) / len(vals), 4) if vals else None
    return {"windows": len(rows), "regimes": regimes,
            "continuation_rate": round(cont / cont_n, 4) if cont_n else None,
            "continuation_n": cont_n, "winner_ask_mean": winner_ask,
            "time_above_up": avg(ups, "time_above_ptb_frac"),
            "time_above_down": avg(dns, "time_above_ptb_frac"),
            "avg_flips_5s": avg(rows, "flips_5s")}


def _bucket_key(name, value):
    return f"{name}={value}"


def learning_summary():
    trades = [t for t in bot._load_jsonl(LOGS / "paper_trades.jsonl")
              if t.get("strategy") == "A_projection"]
    res_rows = bot._load_jsonl(LOGS / "resolutions.jsonl")
    res = {r["market_slug"]: (r["priceToBeat"], r["settlementPrice"]) for r in res_rows}
    settled = [t for t in bot.settle_paper_trades(trades, res) if t.get("outcome") != "unresolved"]
    settled = sorted(settled, key=lambda t: t.get("ts", ""))

    def stats(items):
        n = len(items)
        wins = sum(1 for t in items if t.get("outcome") == "won")
        pnl = sum(float(t.get("pnl_net_of_rebate") or 0.0) for t in items)
        stake = sum(float(t.get("gross_stake") or 0.0) for t in items)
        return {
            "n": n,
            "wins": wins,
            "losses": n - wins,
            "win_rate": round(wins / n, 4) if n else 0.0,
            "pnl_net": round(pnl, 4),
            "avg_pnl": round(pnl / n, 4) if n else 0.0,
            "stake": round(stake, 4),
        }

    # Time-based recency: trades entered within the last 60 minutes are more
    # intuitive for a 5-minute-window bot than overlapping last-20/last-50 counts.
    def _trade_epoch(t):
        ts = t.get("ts")
        if not ts:
            return None
        try:
            return datetime.strptime(str(ts)[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
        except Exception:
            return None

    cutoff_60m = time.time() - 3600
    recent_60m = [t for t in settled if (_trade_epoch(t) or 0) >= cutoff_60m]

    rolling = {
        "last_60m": stats(recent_60m),
        "last_20": stats(settled[-20:]),
        "last_50": stats(settled[-50:]),
        "all": stats(settled),
    }

    # Bucketed learning
    buckets = {}
    def add_bucket(bucket_name, bucket_value, t):
        b = buckets.setdefault(bucket_name, {})
        row = b.setdefault(str(bucket_value), [])
        row.append(t)

    for t in settled:
        fair = float(t.get("fair_prob") or 0.0)
        side = t.get("side")
        fair_up = fair if side == "YES" else (1.0 - fair)
        opposite = (side == "YES" and fair_up < 0.5) or (side == "NO" and fair_up > 0.5)
        conf = t.get("confidence")
        try: conf = float(conf)
        except Exception: conf = None
        conf_band = "unknown"
        if conf is not None:
            conf_band = "<0.50" if conf < 0.50 else "0.50-0.55" if conf < 0.55 else "0.55-0.60" if conf < 0.60 else ">=0.60"
        paid = float(t.get("paid_price") or 0.0)
        price_band = "<=0.20" if paid <= 0.20 else "0.21-0.40" if paid <= 0.40 else "0.41-0.60" if paid <= 0.60 else ">0.60"
        rem = t.get("remaining_s")
        try: rem = int(rem)
        except Exception: rem = None
        time_band = "unknown"
        if rem is not None:
            time_band = "<=90s" if rem <= 90 else "91-180s" if rem <= 180 else ">180s"
        add_bucket("setup_type", t.get("setup_type") or "unknown", t)
        add_bucket("horizon", t.get("horizon") or "unknown", t)
        add_bucket("market_risk", t.get("market_risk") or "unknown", t)
        add_bucket("direction_alignment", "opposite" if opposite else "model_aligned", t)
        add_bucket("confidence_band", conf_band, t)
        add_bucket("price_band", price_band, t)
        add_bucket("time_left_band", time_band, t)

    bucket_stats = {}
    for name, groups in buckets.items():
        rows = []
        for value, items in groups.items():
            row = {"value": value, **stats(items)}
            rows.append(row)
        rows.sort(key=lambda r: (-r["n"], r["pnl_net"]))
        bucket_stats[name] = rows

    # Simple calibration score (Brier score): lower is better. 0.25 = coin flip.
    brier_n = 0
    brier_sum = 0.0
    calib_bins = {}
    for t in settled:
        p = t.get("fair_prob")
        try:
            p = float(p)
        except Exception:
            p = None
        if p is None or p < 0 or p > 1:
            continue
        y = 1.0 if t.get("outcome") == "won" else 0.0
        brier_sum += (p - y) ** 2
        brier_n += 1
        # 10% bins
        lo = int(min(0.99, max(0.0, p)) * 10) * 10
        hi = lo + 10
        key = f"{lo}-{hi}%"
        b = calib_bins.setdefault(key, {"bin": key, "lo": lo, "n": 0, "wins": 0, "p_sum": 0.0})
        b["n"] += 1; b["wins"] += int(y); b["p_sum"] += p
    calibration_score = {
        "brier_score": round(brier_sum / brier_n, 6) if brier_n else None,
        "brier_n": brier_n,
        "brier_note": "Lower is better (0=perfect, 0.25=coin-flip baseline). Uses traded-side fair_prob vs outcome.",
    }
    prob_calibration = []
    for b in sorted(calib_bins.values(), key=lambda x: x["lo"]):
        n=b["n"]; prob_calibration.append({
            "bin": b["bin"], "n": n,
            "predicted_avg": round(b["p_sum"]/n, 4) if n else None,
            "actual_win_rate": round(b["wins"]/n, 4) if n else None,
            "gap": round((b["wins"]/n - b["p_sum"]/n), 4) if n else None,
        })

    # Loss-pattern detector (report-only, no auto rule changes)
    recommendations = []
    for row in bucket_stats.get("direction_alignment", []):
        if row["value"] == "opposite" and row["n"] >= 3 and row["pnl_net"] < 0:
            recommendations.append({
                "level": "applied" if row["n"] >= 1 else "warn",
                "pattern": "opposite-side entries",
                "evidence": f"{row['n']} trades, win_rate {row['win_rate']*100:.1f}%, pnl ${row['pnl_net']:+.2f}",
                "suggestion": "Keep blocked on clear model lean (<=45%/>=55%). [APPLIED]",
                "auto_applied": False,
            })
    for row in bucket_stats.get("setup_type", []):
        if row["value"] == "neutral" and row["n"] >= 5 and row["win_rate"] < 0.50:
            recommendations.append({
                "level": "warn",
                "pattern": "neutral setup underperforming",
                "evidence": f"{row['n']} trades, win_rate {row['win_rate']*100:.1f}%, pnl ${row['pnl_net']:+.2f}",
                "suggestion": "Consider higher confidence requirement for neutral setups (NOT auto-applied).",
                "auto_applied": False,
            })
    for row in bucket_stats.get("confidence_band", []):
        if row["value"] == "<0.50" and row["n"] >= 5 and row["win_rate"] < 0.50:
            recommendations.append({
                "level": "warn",
                "pattern": "low-confidence trades underperforming",
                "evidence": f"{row['n']} trades, win_rate {row['win_rate']*100:.1f}%, pnl ${row['pnl_net']:+.2f}",
                "suggestion": "Consider raising CONFIDENCE_REQ_OVERRIDE after sample review (NOT auto-applied).",
                "auto_applied": False,
            })
    for row in bucket_stats.get("time_left_band", []):
        if row["value"] == "<=90s" and row["n"] >= 5 and row["win_rate"] < 0.50:
            recommendations.append({
                "level": "warn",
                "pattern": "late entries (<=90s) underperforming",
                "evidence": f"{row['n']} trades, win_rate {row['win_rate']*100:.1f}%, pnl ${row['pnl_net']:+.2f}",
                "suggestion": "Consider tightening late-entry quality gate (NOT auto-applied).",
                "auto_applied": False,
            })
    if not recommendations:
        recommendations.append({
            "level": "ok",
            "pattern": "no strong negative pattern detected",
            "evidence": f"{len(settled)} resolved trades reviewed",
            "suggestion": "Keep collecting data; review at 30/50 resolved trades.",
            "auto_applied": False,
        })

    candidates = bot._load_jsonl(LOGS / "candidates.jsonl")
    return {"state": bot.load_learned_state(),
            "profiles": profile_summary(),
            "calibration": calibration_summary(),
            "rolling": rolling,
            "buckets": bucket_stats,
            "recommendations": recommendations,
            "calibration_score": calibration_score,
            "prob_calibration": prob_calibration,
            "candidates_logged": len(candidates),
            "candidates_recent": candidates[-10:]}


DATA_COVERAGE = [
    {"category": "OHLCV", "use": "Technical analysis",
     "latency": "Sub-second (1-5 s data)",
     "available": True,
     "source": "GET /v1/asset-prices/history?assets=crypto:btc&bucket=ASSET_PRICE_BUCKET_1S (1s candles)"},
    {"category": "Liquidity", "use": "Position sizing, slippage",
     "latency": "1-10 s",
     "available": True,
     "source": "GET /v1/markets/{slug}/bbo (best bid/ask)"},
    {"category": "Transactions", "use": "Whale detection",
     "latency": "Sub-second",
     "available": True,
     "source": "data-api.binance.vision /api/v3/trades?symbol=BTCUSDT (whale detection)"},
    {"category": "Token metadata", "use": "Discovery, filtering",
     "latency": "Minutes (slow-moving)",
     "available": True,
     "source": "GET /v1/events/slug/{slug}, /v1/markets/{slug}"},
    {"category": "Holder data", "use": "Copy trading",
     "latency": "Minutes (slow-moving)",
     "available": False,
     "source": None},
]


def data_coverage():
    """Data categories mapped onto what the Polymarket US gateway actually
    serves (events, markets, BBO quotes, 1s asset-price candles)."""
    return {"rows": DATA_COVERAGE}


_WHALE_CACHE = {"ts": 0.0, "data": None}
_WHALE_CACHE_TTL = 60.0
_WHALE_LOCK = threading.Lock()
_WHALE_REFRESHING = threading.Lock()

_WHALE_EMPTY = {
    "n": 0, "median_qty": None, "buy_usd": 0.0, "sell_usd": 0.0, "net_usd": 0.0,
    "buy_pct": 50.0, "pressure": "neutral", "whales": [], "largest": [],
    "depth": None, "futures_taker": None, "alert": None,
    "source": "Binance public spot (trades + depth) + futures taker ratio",
    "updated_at": 0, "loading": True,
}


def _compute_whale_watch():
    now = time.time()
    trades = []
    depth = None
    futures_taker = None
    def _trades():
        nonlocal trades
        try:
            trades = bot.fetch_binance_trades(limit=200, timeout=3)
        except Exception:
            trades = []
    def _depth():
        nonlocal depth
        try:
            depth = bot.fetch_binance_depth(limit=100, timeout=3)
        except Exception:
            depth = None
    def _fut():
        nonlocal futures_taker
        try:
            futures_taker = bot.fetch_futures_taker_ratio(period="5m", timeout=3)
        except Exception:
            futures_taker = None
    ths = [threading.Thread(target=fn, daemon=True) for fn in (_trades,_depth,_fut)]
    for t in ths: t.start()
    for t in ths: t.join(timeout=3.5)
    flow = bot.whale_flow_summary(trades)
    alert = None
    buy_pct = flow.get("buy_pct", 50.0)
    whales = flow.get("whales") or []
    big = [w for w in whales if (w.get("quote_usd") or 0) >= 50000]
    taker_bias = (futures_taker or {}).get("bias")
    taker_ratio = (futures_taker or {}).get("buy_sell_ratio")
    if big and buy_pct >= 60:
        alert = {"level": "high", "text": f"Large buy-side whale activity ({len(big)} big trades, {buy_pct:.0f}% buy flow)."}
    elif big and buy_pct <= 40:
        alert = {"level": "high", "text": f"Large sell-side whale activity ({len(big)} big trades, {buy_pct:.0f}% buy flow)."}
    elif buy_pct >= 65:
        alert = {"level": "medium", "text": f"Strong aggressive buy flow ({buy_pct:.0f}% taker buys)."}
    elif buy_pct <= 35:
        alert = {"level": "medium", "text": f"Strong aggressive sell flow ({buy_pct:.0f}% taker buys)."}
    if futures_taker and taker_bias in ("aggressive buys", "aggressive sells"):
        extra = f" Futures 5m taker ratio {taker_ratio} ({taker_bias})."
        if alert:
            alert["text"] = alert["text"] + extra
        else:
            alert = {"level": "low", "text": f"Futures 5m taker flow: {taker_bias} (ratio {taker_ratio})."}
    data = {
        "n": flow.get("n", 0),
        "median_qty": flow.get("median_qty"),
        "buy_usd": flow.get("buy_usd", 0.0),
        "sell_usd": flow.get("sell_usd", 0.0),
        "net_usd": flow.get("net_usd", 0.0),
        "buy_pct": buy_pct,
        "pressure": flow.get("pressure", "neutral"),
        "whales": whales,
        "largest": flow.get("largest", []),
        "depth": depth,
        "futures_taker": futures_taker,
        "alert": alert,
        "source": "Binance public spot (trades + depth) + futures taker ratio",
        "updated_at": int(now),
    }
    with _WHALE_LOCK:
        _WHALE_CACHE["data"] = data
        _WHALE_CACHE["ts"] = now
    return data


def _refresh_whale_async():
    if not _WHALE_REFRESHING.acquire(blocking=False):
        return
    def run():
        try:
            _compute_whale_watch()
        except Exception:
            pass
        finally:
            _WHALE_REFRESHING.release()
    threading.Thread(target=run, daemon=True, name="btc5m-whales").start()


def whale_watch(force=False):
    """BTC whale/flow watch (public Binance spot trades + depth). Cached.

    Never blocks the live chart/status path: return stale/empty immediately and
    refresh in background when needed.
    """
    now = time.time()
    with _WHALE_LOCK:
        cached = _WHALE_CACHE["data"]
        age = now - _WHALE_CACHE["ts"] if _WHALE_CACHE["ts"] else None
    if cached and age is not None and age < _WHALE_CACHE_TTL and not force:
        return cached
    if force:
        # Explicit force (rare) still tries inline but with short timeouts.
        try:
            return _compute_whale_watch()
        except Exception:
            return cached or dict(_WHALE_EMPTY)
    # Stale/missing: if we have stale data, serve it and refresh async.
    if cached:
        _refresh_whale_async()
        return cached
    # No cache at all: compute inline (short timeouts) so first snapshot has data.
    try:
        return _compute_whale_watch()
    except Exception:
        _refresh_whale_async()
        return dict(_WHALE_EMPTY)


def _display_series(candles, start):
    """Responsive, absolute-aligned 1s price series for the chart.

    The gateway 1S candle `close` is a trailing ~60-tick BRTI mean, which lags
    spot by roughly 30s in trends. The bot reconstructs the underlying 1s ticks
    (see btc5m_bot.reconstruct_ticks); those carry one unknown constant offset
    from the 60s initialisation. Recover that offset by matching the trailing
    60-tick mean to the published candle close, then subtract it — giving a
    line that is both responsive and on the correct absolute scale vs
    priceToBeat. Falls back to raw candle closes if reconstruction is unsure.
    """
    raw = sorted(
        (int(c["timestamp"]), float(c["close"]))
        for c in (candles or []) if c.get("timestamp")
    )
    raw_win = [{"t": t, "c": v} for t, v in raw if t >= start]
    if not candles:
        return raw_win
    try:
        ticks = bot.reconstruct_ticks(candles)
        closes = {int(c["timestamp"]): float(c["close"])
                  for c in candles if c.get("timestamp")}
        if not ticks or not closes:
            raise ValueError("empty recon")
        last_t = max(closes)
        window = [ticks[t] for t in range(last_t - 59, last_t + 1) if t in ticks]
        if len(window) < 30:
            raise ValueError("short recon window")
        offset = sum(window) / len(window) - closes[last_t]
        if abs(offset) > 100:  # implausible calibration -> do not risk a shifted line
            raise ValueError("offset out of range")
        out = [{"t": t, "c": round(v - offset, 2)}
               for t, v in sorted(ticks.items()) if t >= start]
        return out if len(out) >= 5 else raw_win
    except Exception:
        return raw_win


def live_snapshot():
    start = bot.window_start()
    now = int(time.time())

    # Fetch market metadata and candles in parallel (independent).
    market = None
    candles = []
    def _m():
        nonlocal market
        try:
            market = bot.fetch_market(start, timeout=GATEWAY_TIMEOUT)
        except Exception:
            market = None
    def _c():
        nonlocal candles
        try:
            candles = bot.fetch_brti_candles(start - 180, now, timeout=GATEWAY_TIMEOUT)
        except Exception:
            candles = []
    tm = threading.Thread(target=_m, daemon=True)
    tc = threading.Thread(target=_c, daemon=True)
    tm.start(); tc.start(); tm.join(timeout=GATEWAY_TIMEOUT + 1); tc.join(timeout=GATEWAY_TIMEOUT + 1)

    # Responsive de-smoothed BRTI tick series (calibrated to absolute level);
    # falls back to raw candle closes. Same underlying data the bot projects on.
    series = _display_series(candles, start)

    if not market:
        # Still provide chart/series during early rollover while market appears.
        cur = series[-1]["c"] if series else None
        return {"error": "market starting… loading live chart",
                "window_start": start, "window_end": start + 300, "now": now,
                "remaining_s": max(0, start + 300 - now),
                "series": series, "current_brti": cur,
                "price_to_beat": None}

    apt = market.get("assetPriceTerms") or {}
    try:
        bid, ask = bot.get_bid_ask(market, timeout=GATEWAY_TIMEOUT)
    except Exception:
        bid, ask = None, None
    signals, debug = bot.evaluate_window(start, market, bid, ask, candles, now,
                                         learned=bot.load_learned_state())
    last_c = series[-1]["c"] if series else debug.get("current_brti")
    return {
        "window_start": start, "window_end": start + 300, "now": now,
        "remaining_s": start + 300 - now,
        "status": market.get("status"), "market_slug": market["slug"],
        "event_slug": apt.get("slug"),
        "bid_yes": bid, "ask_yes": ask,
        "price_to_beat": debug.get("priceToBeat"),
        "current_brti": last_c,
        "projected_settlement": debug.get("projected_settlement"),
        "projected_settlement_corrected": debug.get("projected_settlement_corrected"),
        "chart": apt.get("chart"),
        "diff_vs_price_to_beat": debug.get("diff_vs_published_ptb"),
        "fair_up": debug.get("fair_up"),
        "z": debug.get("z"),
        "series": series,
        "signals": signals,
        "reason": debug.get("reason"),
        "triggers": debug.get("triggers") or [],
        "time_above_ptb_frac": debug.get("time_above_ptb_frac"),
        "confidence": debug.get("confidence"),
        "confidence_required": debug.get("confidence_required"),
        "market_risk": debug.get("market_risk"),
    }


def _cache_get():
    with _lock:
        return _cache["ts"], _cache["data"], _cache["window"]


def _cache_put(data, window=None):
    # Trust the snapshot's own window when available to avoid rollover races.
    snap_win = ((data or {}).get("live") or {}).get("window_start") or window
    with _lock:
        _cache.update(ts=time.time(), data=data, window=snap_win)


def _snapshot_window(data):
    return ((data or {}).get("live") or {}).get("window_start")


def _compute_snapshot():
    """Build a fresh snapshot (network + disk I/O). Never hold _lock here."""
    learned_now = bot.load_learned_state()
    bot_st = bot_state()
    data = {"server_time": int(time.time()), "app_version": APP_VERSION, "bot": bot_st,
            "settings": {
                "app_version": APP_VERSION,
                "update_repo": GITHUB_REPO,
                "target_profit_usd": bot.TARGET_PROFIT,
                "max_stake_per_window_usd": bot.MAX_STAKE_PER_WINDOW,
                "a_stake_mode": "dynamic_confidence_edge",
                "a_min_stake_usd": getattr(bot, "A_MIN_STAKE_USD", 1.0),
                "a_max_stake_usd": getattr(bot, "A_MAX_STAKE_USD", bot.MAX_STAKE_PER_WINDOW),
                "min_edge": bot.MIN_EDGE,
                "trade_remaining_s": [bot.TRADE_REMAINING_MIN,
                                      bot.TRADE_REMAINING_MAX],
                "max_contracts": bot.MAX_CONTRACTS,
                "fee_rebate_keep": bot.REBATE_KEEP,
                "taker_fee_rebate_pct": bot.TAKER_FEE_REBATE_PCT,
                "fee_rebate_mode": bot.FEE_REBATE_MODE,
                "taker_theta_default": bot.TAKER_THETA_DEFAULT,
                "min_sigma_proj_usd": bot.MIN_SIGMA_PROJ,
                "verdict_lock_remaining_s": bot.VERDICT_LOCK_REMAINING_S,
                "sigma_multiplier": learned_now.get("sigma_multiplier", 1.0),
                "confidence_mode": "full_window_historical",
                "no_time_lock": True,
                "max_daily_loss_usd": bot.MAX_DAILY_LOSS_USD,
                "max_drawdown_pct": bot.MAX_DRAWDOWN_PCT,
                "paper_bankroll_usd": bot.PAPER_BANKROLL_USD,
                "live_trading_enabled": os.environ.get("POLYMARKET_LIVE_TRADING") == "1",
                "micro_live_confirmed": os.environ.get("POLYMARKET_MICRO_LIVE_CONFIRMED") == "1",
                "api_key_configured": bool(os.environ.get("POLYMARKET_KEY_ID")) and bool(os.environ.get("POLYMARKET_SECRET_KEY")),
            }}
    try:
        data["live"] = live_snapshot()
    except Exception as e:  # gateway hiccup: app still shows P&L/bot state
        data["live"] = {"error": f"{type(e).__name__}: {e}"}
    data["paper"] = paper_summary()
    data["verdicts"] = verdict_summary()
    data["calibration"] = calibration_summary()
    data["learning"] = learning_summary()
    data["data_coverage"] = data_coverage()
    data["whales"] = whale_watch()
    # Reuse bot_state() risk computation to avoid duplicate heavy settlement reads.
    data["risk"] = bot_st.get("kill_switch") or {"triggered": False, "reason": None}
    live = data.get("live") or {}
    series = live.get("series") or []
    data["market_context"] = {
        "timing": bot.liquidity_timing_context(),
        "cascade_risk": bot.move_cascade_risk(series),
        "order_book": (data.get("whales") or {}).get("depth"),
        "aggressive_taker": {
            "spot_buy_pct": (data.get("whales") or {}).get("buy_pct"),
            "futures_5m": (data.get("whales") or {}).get("futures_taker"),
        },
        "inflow_note": "Exchange inflow signaling (large deposits to exchanges) can front-run sell pressure; no free real-time Whale Alert feed connected.",
    }
    data["deployment"] = bot.deployment_status()
    try:
        data["autofix"] = bot.compute_autofix_suggestion()
    except Exception as e:
        data["autofix"] = {"enabled": False, "error": str(e)}
    try:
        data["integrity"] = bot.integrity_report()
    except Exception as e:
        data["integrity"] = {"ok": False, "errors": [f"integrity error: {type(e).__name__}"], "warnings": []}
    cur = data.get("live") or {}
    slug = cur.get("market_slug")
    recent = data["verdicts"]["recent"]
    data["live"]["verdict"] = next(
        (v for v in recent if v["market_slug"] == slug), None) \
        if isinstance(cur, dict) else None
    data["age_s"] = round(time.time() - data["server_time"], 2)
    return data


def _cache_matches_window(cached, cached_win, win):
    if cached is None:
        return False
    snap_win = _snapshot_window(cached) or cached_win
    return snap_win == win


def status_snapshot(force=False):
    now = time.time()
    win = bot.window_start(now)
    ts, cached, cached_win = _cache_get()
    # Never serve a previous 5m window, and retry gateway errors quickly.
    if not force and _cache_matches_window(cached, cached_win, win):
        err = ((cached.get("live") or {}).get("error"))
        ttl = 2.0 if err else CACHE_SECONDS  # perf: avoid tight retry loop on gateway errors
        if now - ts < ttl:
            return cached

    # Single-flight refresh: don't pile up concurrent gateway fetches.
    got = _refreshing.acquire(blocking=False)
    if not got:
        # Another refresh is in flight; serve stale same-window cache if available.
        if not force and _cache_matches_window(cached, cached_win, win):
            return cached
        # No usable cache for this window (or force requested): wait for in-flight refresh.
        if _refreshing.acquire(timeout=3):
            _refreshing.release()
        _, cached2, win2 = _cache_get()
        cur = bot.window_start()
        if not force and _cache_matches_window(cached2, win2, cur):
            return cached2
        # Force requested or still wrong window (rollover race): compute fresh.
        data = _compute_snapshot()
        _cache_put(data)
        return data

    try:
        # Re-check cache (another thread may have refreshed while we waited).
        ts2, cached2, win2 = _cache_get()
        now2 = time.time()
        win_now = bot.window_start(now2)
        if not force and _cache_matches_window(cached2, win2, win_now):
            err = ((cached2.get("live") or {}).get("error"))
            ttl = 2.0 if err else CACHE_SECONDS  # perf: avoid tight retry loop on gateway errors
            if now2 - ts2 < ttl:
                return cached2
        data = _compute_snapshot()
        _cache_put(data)
        return data
    finally:
        _refreshing.release()


def background_refresh(stop_event=None):
    """Keep the live snapshot warm when UI is active; on rollover; or rarely when idle.
    This avoids burning phone CPU when nobody is looking at the dashboard.
    """
    last_rollover = None
    while not (stop_event and stop_event.is_set()):
        try:
            win = bot.window_start()
            rollover = (win != last_rollover)
            if rollover or _ui_recently_active():
                status_snapshot(force=True)
                last_rollover = win
        except Exception:
            pass
        next_at = bot.window_start() + 300
        base = BACKGROUND_REFRESH_SECONDS if _ui_recently_active() else IDLE_REFRESH_SECONDS
        wait_s = min(base, max(0.2, next_at - time.time()))
        if stop_event:
            stop_event.wait(wait_s)
        else:
            time.sleep(wait_s)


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

    def _sse_frame(self, data):
        payload = json.dumps(data, separators=(",", ":")).encode()
        self.wfile.write(b"event: snapshot\ndata: " + payload + b"\n\n")
        self.wfile.flush()

    def stream(self):
        """Server-pushed live snapshots: on connect and on every refresh.

        EventSource reconnects automatically when the phone wakes up, so the
        app immediately receives the current 5m window without waiting for a
        frozen JS timer to fire.
        """
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-store")
        self.send_header("Connection", "keep-alive")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.wfile.write(b"retry: 1000\n\n")
        self.wfile.flush()
        last_id, last_hb = None, time.time()
        try:
            while not self.close_connection:
                try:
                    _mark_client_seen()
                    data = status_snapshot()
                    did = id(data)
                    if did != last_id:
                        self._sse_frame(data)
                        last_id, last_hb = did, time.time()
                    elif time.time() - last_hb >= 10:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        last_hb = time.time()
                except Exception:
                    pass
                time.sleep(2.0)  # perf: reduce busy polling/heat; cache/refresh handles freshness
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def do_GET(self):
        u = urlparse(self.path)
        path = u.path
        # Block dotfiles / hidden/sensitive paths
        if any(part.startswith('.') for part in path.split('/')):
            return self._json({"error": "not found"}, 404)
        if path == "/api/status":
            _mark_client_seen()
            return self._json(status_snapshot(force="force=1" in u.query))
        if path == "/api/stream":
            _mark_client_seen()
            return self.stream()
        if path == "/api/report":
            _mark_client_seen()
            return self._json({**paper_summary(), "verdicts": verdict_summary(),
                               "calibration": calibration_summary(),
                               "learning": learning_summary(),
                               "data_coverage": data_coverage(),
                               "whales": whale_watch(),
                               "deployment": bot.deployment_status(),
                               "integrity": bot.integrity_report(),
                               "live_readiness": bot.live_readiness_report(),
                               "execution_audit": bot.execution_audit_report()})
        if path == "/api/integrity":
            _mark_client_seen()
            return self._json(bot.integrity_report())
        if path == "/api/health":
            return self._json({"ok": True, "bot": bot_state()})
        if path == "/api/autofix":
            return self._json(bot.compute_autofix_suggestion())
        if path == "/api/version":
            return self._json({"ok": True, "version": APP_VERSION, "repo": GITHUB_REPO})
        if path == "/api/update_check":
            _mark_client_seen()
            try:
                return self._json(check_for_update())
            except Exception as e:
                return self._json({"ok": False, "error": str(e), "current_version": APP_VERSION, "repo": GITHUB_REPO}, 200)
        if path == "/api/live_readiness":
            _mark_client_seen()
            return self._json(bot.live_readiness_report())
        if path == "/api/execution_audit":
            _mark_client_seen()
            return self._json(bot.execution_audit_report())
        if path in ("/", ""):
            self.path = "/index.html"
        return super().do_GET()

    def end_headers(self):
        # Basic hardening for local personal-use server.
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
        # APK assets carry a fixed 1980 zip mtime; without explicit caching the
        # WebView heuristically caches "/" for years and ignores app updates.
        # The shell must always revalidate against the local server.
        try:
            p = urlparse(self.path).path
            if not p.startswith("/api/"):
                if p in ("/", "/index.html", "/sw.js"):
                    self.send_header("Cache-Control", "no-store, max-age=0")
                else:
                    self.send_header("Cache-Control", "no-cache, must-revalidate")
        except Exception:
            pass
        super().end_headers()

    def do_POST(self):
        path = urlparse(self.path).path
        # Optional local control token (set APP_CONTROL_TOKEN in .env to enable).
        if APP_CONTROL_TOKEN:
            got = self.headers.get("X-App-Token", "")
            if got != APP_CONTROL_TOKEN:
                return self._json({"error": "unauthorized"}, 401)
        try:
            if path == "/api/bot/start":
                out = start_bot()
            elif path == "/api/bot/stop":
                out = stop_bot()
            elif path == "/api/autofix/enable":
                out = bot.set_autofix_enabled(True)
            elif path == "/api/autofix/disable":
                out = bot.set_autofix_enabled(False)
            elif path == "/api/autofix/run":
                out = bot.compute_autofix_suggestion()
            elif path == "/api/update_download":
                info = check_for_update()
                if not info.get("update_available") or not info.get("download_url"):
                    out = {"ok": False, "error": "no update available", "update": info}
                else:
                    apk_path = download_update_apk(info["download_url"])
                    out = {"ok": True, "apk_path": apk_path, "update": info}
            else:
                return self._json({"error": "not found"}, 404)
        except Exception as e:
            return self._json({"error": f"{type(e).__name__}: {e}"}, 500)
        # refresh cached bot state on next status call
        with _lock:
            _cache.update(ts=0.0, data=None, window=None)
        return self._json(out)


_INPROC_BOT_STARTED = False

def start_inprocess_bot_supervisor():
    """Android standalone: run the bot loop as a supervised in-process thread.

    The APK has no separate `python btc5m_bot.py` process, so subprocess start
    does not apply. This guarantees exactly one bot loop, restarts it on crash,
    and keeps the heartbeat/in-process status accurate. Desktop runs (no
    WAAN_APP_DIR) keep using an externally managed bot.
    """
    global _INPROC_BOT_STARTED
    if _INPROC_BOT_STARTED:
        return
    if not os.environ.get("WAAN_APP_DIR"):
        return
    _INPROC_BOT_STARTED = True

    def _supervise():
        import traceback
        while True:
            try:
                if bot.STOP_FILE.exists():
                    time.sleep(10)
                    continue
                bot.IN_PROCESS_RUNNING = True
                bot.run_loop()
            except Exception:
                try:
                    LOGS.mkdir(parents=True, exist_ok=True)
                    with (LOGS / "bot_thread.log").open("a") as f:
                        f.write(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + "\n")
                        f.write(traceback.format_exc() + "\n")
                except Exception:
                    pass
                time.sleep(10)
            finally:
                try:
                    bot.IN_PROCESS_RUNNING = False
                except Exception:
                    pass
            time.sleep(5)

    threading.Thread(target=_supervise, daemon=True, name="waan-bot-supervisor").start()


def main():
    if not MOBILE.exists():
        raise SystemExit(f"missing mobile dir: {MOBILE}")
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    _refresh_stop.clear()
    threading.Thread(target=background_refresh, args=(_refresh_stop,),
                     daemon=True, name="btc5m-self-refresh").start()
    start_inprocess_bot_supervisor()
    print(f"BTC 5m app: http://{HOST}:{PORT}  (paper only, Ctrl-C to stop)")
    try:
        srv.serve_forever()
    finally:
        _refresh_stop.set()


if __name__ == "__main__":
    main()
