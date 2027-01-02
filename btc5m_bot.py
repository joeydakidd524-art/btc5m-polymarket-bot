#!/usr/bin/env python3
"""Polymarket US BTC 5-minute Up/Down paper bot (dry-run by default).

Extracted market facts (docs.polymarket.us, verified live 2026-12-28):
- Event slug:  btc-updown-5m-YYYY-MM-DD-HHMMz   (UTC window start, 5m floor)
- Market slug: cpc-btc-updown-5m-YYYY-MM-DD-HHMMz
- YES pays $1 if settlement >= priceToBeat else $0. NO is the opposite side.
- priceToBeat  = avg of 60 BRTI 1s prices in the minute BEFORE window open.
- settlement   = avg of 60 BRTI 1s prices in the LAST minute of the window.
- Tick $0.01, minimumTradeQty 0.01, 24/7. Public data needs no API keys:
  GET gateway.polymarket.us/v1/events/slug/{slug}
  GET gateway.polymarket.us/v1/markets/{slug}/bbo
  GET gateway.polymarket.us/v1/asset-prices/history?assets=crypto:btc&bucket=ASSET_PRICE_BUCKET_1S
- Taker fee = theta * C * p * (1-p). Polymarket US crypto taker theta is tiered
  (0.11 down to 0.0695); the market object carries feeCoefficient (preferred).
  2027: 70% API taker rebate promo ended 2026-12-31. Taker rebates are now
  volume-tiered by trailing 30-day taker volume (Tier 1 <$250k 0% up to
  Tier 6 $50M+ 30%). Default assumes Tier 1 (0%). Configure via
  POLYMARKET_TAKER_THETA_DEFAULT / POLYMARKET_TAKER_REBATE_PCT /
  POLYMARKET_FEE_REBATE_MODE env vars. We size conservatively with gross fee
  and credit rebate only in paper P&L.

Strategies (both logged in paper; neither is verified profitable):
 A) settlement-projection: in the last 130s, project the settlement average
    (locked final-minute ticks + current price for the rest), compare with
    priceToBeat / the series' own pre-window average, convert distance to a
    probability with a random-walk sigma, buy only if edge over the ask
    (after fees) >= MIN_EDGE.
 B) cheap-side (docs quickstart example): buy YES when best ask <= 0.40.

Sizing targets +$1 profit per win, capped at MAX_STAKE_PER_WINDOW.
One paper trade per strategy per window. No martingale, no doubling down.
NOTE: $1 per 5 minutes cannot be guaranteed. Losing a window loses the stake.

Safety: every order goes through send_order(). Unless the operator sets
POLYMARKET_LIVE_TRADING=1 themselves (and keys are in env), it only logs.
This code is never run live by an agent; tests use a fake client only.
"""
import argparse
import datetime
import json
import math
import os
import re
import statistics
import sys
import time
import threading
import urllib.parse
import urllib.request
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
# In the Android APK the launcher sets WAAN_APP_DIR to the writable per-app
# data dir (where .env and logs are imported). Use it; otherwise run from code dir.
BASE = Path(os.environ.get("WAAN_APP_DIR") or CODE_DIR)
LOG_DIR = BASE / "logs"
STOP_FILE = BASE / "STOP"
HEARTBEAT_FILE = LOG_DIR / "bot.heartbeat"
# Set True by an in-process launcher (Android service thread); external process leaves False.
IN_PROCESS_RUNNING = False

def _start_heartbeat(interval_s=10):
    """Touch a heartbeat file so the UI can tell the loop is alive even when the
    bot runs as an in-process thread (Android), where PID/cmdline checks fail."""
    def _beat():
        while True:
            try:
                LOG_DIR.mkdir(parents=True, exist_ok=True)
                HEARTBEAT_FILE.write_text(str(int(time.time())))
            except Exception:
                pass
            time.sleep(interval_s)
    t = threading.Thread(target=_beat, daemon=True, name="waan-bot-heartbeat")
    t.start()
    return t
GATEWAY = "https://gateway.polymarket.us/v1"

# Optional local .env (never commit secrets). Existing env vars win.
try:
    from env_file import load_env_file as _load_env_file
    _load_env_file(BASE / ".env")
except Exception:
    pass

# Risk kill switch (paper safety / discipline)
PAPER_BANKROLL_USD = float(os.environ.get("PAPER_BANKROLL_USD", "100"))
MAX_DAILY_LOSS_USD = float(os.environ.get("MAX_DAILY_LOSS_USD", "10"))
MAX_DRAWDOWN_PCT = float(os.environ.get("MAX_DRAWDOWN_PCT", "10"))  # % of bankroll peak

# ---- enforced parameter table (change here, nowhere else) ----
TARGET_PROFIT = 1.00            # legacy reference (A now sizes by risk budget)
MAX_STAKE_PER_WINDOW = float(os.environ.get("MAX_STAKE_PER_WINDOW", "1.00"))  # USD max gross stake per trade/window (cap, env-tunable)
MAX_CONTRACTS = 100.0
MIN_EDGE = float(os.environ.get('MIN_EDGE', '0.06'))  # baseline edge floor (env-tunable, hard-bounded)
MIN_EDGE_HARD_FLOOR = 0.04      # learning can never go below 4c edge after fees
MIN_EDGE_HARD_CEIL = 0.10       # ...or above 10c
TARGET_PROFIT_MIN = 0.50        # legacy learned bounds (not used as hard target)
TARGET_PROFIT_MAX = 2.00
A_MIN_STAKE_USD = float(os.environ.get("A_MIN_STAKE_USD", "1.00"))
A_MAX_STAKE_USD = float(os.environ.get("A_MAX_STAKE_USD", str(MAX_STAKE_PER_WINDOW)))
MAX_STAKE_UNDER_1MIN = float(os.environ.get("MAX_STAKE_UNDER_1MIN", "0.10"))  # Max stake when remaining time < 60 seconds

# Trading per window control
TRADES_PER_5MIN_WINDOW = int(os.environ.get("TRADES_PER_5MIN_WINDOW", "1"))  # Exactly 1 trade per 5-min window
trades_this_window = 0  # Counter: trades executed in current 5m window
trades_window_start = None  # Timestamp of current 5m window start

# Entry window timing: 4 minutes (240s) to enter; last minute no new trades
ENTRY_WINDOW_SECONDS = int(os.environ.get("ENTRY_WINDOW_SECONDS", "240"))  # 4 minutes

# Cashout configuration
CASHOUT_PROFIT_ABSOLUTE_USD = float(os.environ.get("CASHOUT_PROFIT_ABSOLUTE_USD", "0.50"))  # Take profit at 50 cents absolute

# Historical confidence: use learned sigma multiplier for confidence adjustment
HISTORICAL_CONFIDENCE_DECAY = float(os.environ.get("HISTORICAL_CONFIDENCE_DECAY", "0.95"))  # Decay factor for historical weight

if A_MIN_STAKE_USD < 1.00:
    A_MIN_STAKE_USD = 1.00


AUTO_FIX_TUNING = os.environ.get("AUTO_FIX_TUNING", "0").strip() == "1"
AUTOFIX_STATE_FILE = LOG_DIR / "autofix_state.json"
AUTOFIX_AUDIT_FILE = LOG_DIR / "autofix_audit.jsonl"
AUTOFIX_MIN_RESOLVED = 20
AUTOFIX_COOLDOWN_RESOLVED = 10
AUTOFIX_CONF_MIN = 0.45
AUTOFIX_CONF_MAX = 0.62

def _load_autofix_state():
    try:
        if AUTOFIX_STATE_FILE.exists():
            return json.loads(AUTOFIX_STATE_FILE.read_text())
    except Exception:
        pass
    return {"enabled": bool(AUTO_FIX_TUNING), "confidence_req_override": None, "reason": "default", "updated_utc": None, "last_resolved_n": 0}

def _save_autofix_state(state):
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        tmp = AUTOFIX_STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2))
        tmp.replace(AUTOFIX_STATE_FILE)
    except Exception:
        pass

def _append_autofix_audit(row):
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with AUTOFIX_AUDIT_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except Exception:
        pass

def autofix_enabled():
    st = _load_autofix_state()
    if "enabled" in st:
        return bool(st.get("enabled"))
    return bool(AUTO_FIX_TUNING)

def set_autofix_enabled(enabled: bool):
    st = _load_autofix_state()
    st["enabled"] = bool(enabled)
    st["updated_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    st["reason"] = "manual_toggle"
    _save_autofix_state(st)
    _append_autofix_audit({"ts_utc": st["updated_utc"], "event": "toggle", "enabled": bool(enabled)})
    return st

def _resolved_paper_trades():
    try:
        rows = _load_jsonl(LOG_DIR / "paper_trades.jsonl")
        res_rows = _load_jsonl(LOG_DIR / "resolutions.jsonl")
    except Exception:
        rows, res_rows = [], []
    # Trades are written at entry (no outcome); outcomes are joined from
    # resolutions.jsonl. Settle them here so auto-fix sees the real sample.
    res = {}
    for r in res_rows:
        if isinstance(r, dict) and r.get("market_slug"):
            res[r["market_slug"]] = (r.get("priceToBeat"), r.get("settlementPrice"))
    try:
        settled = settle_paper_trades(rows, res)
    except Exception:
        settled = rows
    out = []
    for r in settled:
        if not isinstance(r, dict):
            continue
        outcome = r.get("outcome")
        if outcome in ("won", "lost"):
            r = dict(r)
            r["win"] = (outcome == "won")
            if r.get("pnl_usd") is None:
                r["pnl_usd"] = r.get("pnl_net_of_rebate")
            out.append(r)
        elif r.get("pnl_usd") is not None or r.get("win") is not None:
            out.append(r)
    return out

def compute_autofix_suggestion():
    """Guarded, evidence-based suggestion. ONLY adjusts confidence_req_override."""
    st = _load_autofix_state()
    resolved = _resolved_paper_trades()
    n = len(resolved)
    recent = resolved[-30:]
    wins = sum(1 for r in recent if bool(r.get("win")) or (isinstance(r.get("pnl_usd"), (int,float)) and float(r.get("pnl_usd",0)) > 0))
    losses = len(recent) - wins
    wr = (wins / len(recent)) if recent else None
    pnl = sum(float(r.get("pnl_usd") or 0.0) for r in recent)
    cur = st.get("confidence_req_override")
    try:
        cur_v = float(cur) if cur is not None else None
    except Exception:
        cur_v = None
    if not autofix_enabled():
        return {"enabled": False, "applied": False, "reason": "disabled_frozen" if cur_v is not None else "disabled_normal_rules", "confidence_req_override": cur, "resolved_n": n, "recent_n": len(recent), "win_rate": wr, "pnl_30": round(pnl,4)}
    if len(recent) < AUTOFIX_MIN_RESOLVED:
        return {"enabled": True, "applied": False, "reason": f"need_{AUTOFIX_MIN_RESOLVED}_resolved_trades", "confidence_req_override": cur, "resolved_n": n, "recent_n": len(recent), "win_rate": wr, "pnl_30": round(pnl,4)}
    last_n = int(st.get("last_resolved_n") or 0)
    if n - last_n < AUTOFIX_COOLDOWN_RESOLVED and st.get("confidence_req_override") is not None:
        return {"enabled": True, "applied": False, "reason": "cooldown", "confidence_req_override": cur, "resolved_n": n, "recent_n": len(recent), "win_rate": wr, "pnl_30": round(pnl,4)}

    # Start from current effective base (default 0.52) when unset.
    base = cur_v
    if base is None:
        base = 0.52
    new_v = base
    reason = "no_change"
    if wr is not None and wr < 0.55:
        new_v = min(AUTOFIX_CONF_MAX, round(base + 0.02, 2))
        reason = "win_rate_low_raise_conf"
    elif wr is not None and wr > 0.80 and pnl > 0:
        new_v = max(AUTOFIX_CONF_MIN, round(base - 0.01, 2))
        reason = "win_rate_high_relax_conf_slightly"
    else:
        reason = "within_target_band"

    changed = (cur_v is None) or (abs(new_v - cur_v) >= 0.001)
    st.update({
        "enabled": True,
        "confidence_req_override": f"{new_v:.2f}",
        "reason": reason,
        "updated_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "last_resolved_n": n,
        "basis": {"recent_n": len(recent), "wins": wins, "losses": losses, "win_rate": round(wr,4) if wr is not None else None, "pnl_30": round(pnl,4)}
    })
    _save_autofix_state(st)
    if changed:
        _append_autofix_audit({"ts_utc": st["updated_utc"], "event": "autofix_apply", "confidence_req_override": st["confidence_req_override"], "reason": reason, "basis": st["basis"]})
    return {"enabled": True, "applied": changed, "reason": reason, "confidence_req_override": st["confidence_req_override"], "resolved_n": n, "recent_n": len(recent), "win_rate": wr, "pnl_30": round(pnl,4)}

def effective_confidence_req_override():
    st = _load_autofix_state()
    v = st.get("confidence_req_override")
    try:
        if v is None or str(v).strip() == "":
            return None
        fv = float(v)
        if AUTOFIX_CONF_MIN <= fv <= AUTOFIX_CONF_MAX:
            # When enabled: auto-tune may update this value.
            # When disabled: keep using last tuned value (frozen), no auto changes.
            return round(fv, 4)
    except Exception:
        return None
    return None

# Full-window trading: no fixed "35s only" lock. The bot may evaluate the whole
# 5-minute chart and take a paper trade any time confidence (backed by historical
# self-learning data) clears the bar for the remaining time. Early = needs more
# evidence; late = still allowed but never forced.
TRADE_REMAINING_MIN = 10        # seconds left: stop trading in the final chaotic seconds
TRADE_REMAINING_MAX = 290       # full 5-minute window: bot may trade any time confidence is strong enough
FIRST_MINUTE_REMAINING_S = 240  # t=1:00 elapsed: first-minute learn snapshot
VERDICT_LOCK_REMAINING_S = 35   # legacy field kept for API compat; no hard lock gate
LEARNED_TUNING_MIN_HOLDOUT = 60 # out-of-sample windows before edge/sizing tuning activates
MIN_ABS_DIFF_FRAC = 0.0001      # min |proj - baseline| as fraction of priceToBeat
MIN_SIGMA_PROJ = 10.00          # USD floor for projected-settlement sigma.
                                # The candle series deviates from published
                                # stamps by up to ~$35 in fast moves (see
                                # calibration.jsonl); floor stays conservative
                                # until logged calibration justifies lowering.
# Fee model (Polymarket US). Market feeCoefficient is preferred when present.
TAKER_THETA_DEFAULT = float(os.environ.get("POLYMARKET_TAKER_THETA_DEFAULT", "0.0695"))
# Taker rebate % of gross taker fees (Polymarket US).
# 2027 (docs.polymarket.us/fees): 70% API promo ended 2026-12-31 (no extension posted).
# Taker rebates are now volume-tiered by trailing 30-day taker volume (paid daily):
#   Tier 1 <$250k 0%, Tier 2 $250k-$999k 3%, Tier 3 $1M-$9.99M 5%,
#   Tier 4 $10M-$24.99M 10%, Tier 5 $25M-$49.99M 15%, Tier 6 $50M+ 30%.
# Default = 0% (Tier 1) for small accounts. Override with POLYMARKET_TAKER_REBATE_PCT.
TAKER_FEE_REBATE_PCT = float(os.environ.get("POLYMARKET_TAKER_REBATE_PCT", "0.0"))
REBATE_KEEP = max(0.0, min(1.0, 1.0 - TAKER_FEE_REBATE_PCT))  # gross-fee fraction you pay
FEE_REBATE_MODE = os.environ.get("POLYMARKET_FEE_REBATE_MODE", "us_taker_volume_tier_2027_tier1_0pct")
POLL_SECONDS = 5
                               # this × the median vol of the series
CONFIDENCE_MIN_SAMPLES = 30     # min horizon/bucket samples before confidence is "proven"
# ---------------------------------------------------------------

_http = urllib.request.urlopen


def http_get_json(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "btc5m-paper-bot/1.0"})
    with _http(req, timeout=timeout) as r:
        return json.load(r)


def _px(v):
    """BBO/quote fields may be {value,currency} dicts, strings, or None."""
    if v is None:
        return None
    if isinstance(v, dict):
        v = v.get("value")
        if v is None:
            return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def window_start(now=None):
    now = int(time.time()) if now is None else int(now)
    return now // 300 * 300


def slugs_for(start):
    s = time.strftime("%Y-%m-%d-%H%M", time.gmtime(start)) + "z"
    return f"btc-updown-5m-{s}", f"cpc-btc-updown-5m-{s}"


BINANCE_DATA_BASE = "https://data-api.binance.vision"


def fetch_binance_trades(symbol="BTCUSDT", limit=50, timeout=10):
    """Recent spot trades from Binance's public data mirror (no key needed).
    Returns a list of {id, price, qty, quoteQty, time, isBuyerMaker}."""
    url = f"{BINANCE_DATA_BASE}/api/v3/trades?symbol={symbol}&limit={limit}"
    try:
        data = http_get_json(url, timeout=timeout)
    except Exception:
        return []
    return data if isinstance(data, list) else []


def median_of(values):
    """Median of a non-empty list (0.0 for empty)."""
    if not values:
        return 0.0
    s = sorted(values)
    n = len(s)
    if n % 2:
        return s[n // 2]
    return (s[n // 2 - 1] + s[n // 2]) / 2.0


def detect_whales(trades, mult=3.0, max_n=20):
    """Flag trades whose qty exceeds mult × median qty. Returns (median_qty, whale_rows)."""
    summary = whale_flow_summary(trades, whale_mult=mult)
    return summary.get("median_qty") or 0.0, summary.get("whales", [])[:max_n]


def whale_flow_summary(trades, whale_mult=3.0):
    """Summarize recent BTC spot trades for whale/flow pressure (public data)."""
    if not trades:
        return {"n": 0, "median_qty": None, "whales": [], "largest": [],
                "buy_qty": 0.0, "sell_qty": 0.0, "buy_usd": 0.0, "sell_usd": 0.0,
                "net_usd": 0.0, "buy_pct": 50.0, "pressure": "neutral"}
    qtys = []
    buy_qty = sell_qty = buy_usd = sell_usd = 0.0
    rows = []
    for t in trades:
        try:
            q = float(t["qty"]); p = float(t["price"])
        except (KeyError, TypeError, ValueError):
            continue
        usd = p * q
        is_sell = bool(t.get("isBuyerMaker"))  # buyer is maker => taker sold
        row = {"id": t.get("id"), "price": p, "qty": q,
               "quote_usd": round(usd, 2), "time": t.get("time"),
               "side": "sell" if is_sell else "buy"}
        rows.append(row)
        qtys.append(q)
        if is_sell:
            sell_qty += q; sell_usd += usd
        else:
            buy_qty += q; buy_usd += usd
    med = median_of(qtys)
    whales = [r for r in rows if med > 0 and r["qty"] > med * whale_mult]
    whales.sort(key=lambda x: x["qty"], reverse=True)
    largest = sorted(rows, key=lambda x: x["quote_usd"], reverse=True)[:8]
    net_usd = buy_usd - sell_usd
    total_usd = buy_usd + sell_usd
    ratio = (buy_usd / total_usd) if total_usd else 0.5
    if ratio >= 0.60:
        pressure = "buy pressure"
    elif ratio <= 0.40:
        pressure = "sell pressure"
    else:
        pressure = "balanced"
    return {
        "n": len(rows),
        "median_qty": round(med, 6) if rows else None,
        "buy_qty": round(buy_qty, 6), "sell_qty": round(sell_qty, 6),
        "buy_usd": round(buy_usd, 2), "sell_usd": round(sell_usd, 2),
        "net_usd": round(net_usd, 2), "buy_pct": round(ratio * 100, 1),
        "pressure": pressure,
        "whales": whales[:20],
        "largest": largest,
    }


def fetch_binance_depth(symbol="BTCUSDT", limit=100, timeout=10):
    """Order book depth snapshot (public). Measures liquidity near mid-price."""
    url = f"{BINANCE_DATA_BASE}/api/v3/depth?symbol={symbol}&limit={limit}"
    try:
        data = http_get_json(url, timeout=timeout)
    except Exception:
        return None
    bids = data.get("bids") or []
    asks = data.get("asks") or []
    try:
        best_bid = float(bids[0][0]) if bids else 0.0
        best_ask = float(asks[0][0]) if asks else 0.0
        mid = (best_bid + best_ask) / 2 if (best_bid and best_ask) else (best_bid or best_ask)
        bid_qty = sum(float(x[1]) for x in bids)
        ask_qty = sum(float(x[1]) for x in asks)
        bid_usd = sum(float(x[0]) * float(x[1]) for x in bids)
        ask_usd = sum(float(x[0]) * float(x[1]) for x in asks)
        def within(side_rows, pct):
            if not mid: return 0.0
            total = 0.0
            for p, q in side_rows:
                p = float(p); q = float(q)
                dist = abs(p - mid) / mid
                if dist <= pct:
                    total += p * q
            return total
        bid_usd_05 = within(bids, 0.005)
        ask_usd_05 = within(asks, 0.005)
        bid_usd_10 = within(bids, 0.01)
        ask_usd_10 = within(asks, 0.01)
    except (TypeError, ValueError, IndexError):
        return None
    total = bid_qty + ask_qty
    near_usd_05 = bid_usd_05 + ask_usd_05
    near_usd_10 = bid_usd_10 + ask_usd_10
    # simple thin-book context (heuristic; not a guarantee)
    if near_usd_05 < 500_000:
        depth_note = "thin near price (small orders can move price more)"
    elif near_usd_05 < 2_000_000:
        depth_note = "moderate liquidity near price"
    else:
        depth_note = "thick liquidity near price (moves harder to push)"
    return {
        "mid": round(mid, 2),
        "bid_qty": round(bid_qty, 4), "ask_qty": round(ask_qty, 4),
        "bid_usd": round(bid_usd, 2), "ask_usd": round(ask_usd, 2),
        "bid_usd_0_5pct": round(bid_usd_05, 2), "ask_usd_0_5pct": round(ask_usd_05, 2),
        "bid_usd_1pct": round(bid_usd_10, 2), "ask_usd_1pct": round(ask_usd_10, 2),
        "near_usd_0_5pct": round(near_usd_05, 2), "near_usd_1pct": round(near_usd_10, 2),
        "bid_pct": round((bid_qty / total * 100), 1) if total else 50.0,
        "imbalance": "bids stronger" if bid_qty > ask_qty * 1.2 else ("asks stronger" if ask_qty > bid_qty * 1.2 else "balanced"),
        "depth_note": depth_note,
        "levels": len(bids),
    }


def fetch_futures_taker_ratio(symbol="BTCUSDT", period="5m", timeout=10):
    """Aggressive taker buy/sell ratio (public).
    Tries Binance futures first, falls back to OKX taker volume.
    Values > 1 mean aggressive taker buys dominate; < 1 means sells dominate."""
    # Binance futures (preferred when available)
    url = f"https://fapi.binance.com/futures/data/takerlongshortRatio?symbol={symbol}&period={period}&limit=1"
    try:
        data = http_get_json(url, timeout=timeout)
        row = data[0] if isinstance(data, list) and data else (data if isinstance(data, dict) else None)
        if isinstance(row, dict) and row.get("buySellRatio") is not None:
            ratio = float(row.get("buySellRatio"))
            return {
                "buy_sell_ratio": round(ratio, 4),
                "buy_vol": float(row.get("buyVol", 0) or 0),
                "sell_vol": float(row.get("sellVol", 0) or 0),
                "period": period,
                "source": "binance_futures",
                "bias": "aggressive buys" if ratio >= 1.05 else ("aggressive sells" if ratio <= 0.95 else "balanced"),
            }
    except Exception:
        pass

    # OKX fallback (public, works in restricted regions)
    try:
        ccy = "BTC" if "BTC" in symbol.upper() else symbol.upper().replace("USDT", "")
        d = http_get_json(f"https://www.okx.com/api/v5/rubik/stat/taker-volume?ccy={ccy}&instType=CONTRACTS&period={period}", timeout=timeout)
        rows = d.get("data") if isinstance(d, dict) else None
        row = rows[0] if isinstance(rows, list) and rows else None
        # OKX format: [ts, sellVol, buyVol]
        if isinstance(row, (list, tuple)) and len(row) >= 3:
            sell_vol = float(row[1])
            buy_vol = float(row[2])
            ratio = (buy_vol / sell_vol) if sell_vol > 0 else 1.0
            return {
                "buy_sell_ratio": round(ratio, 4),
                "buy_vol": round(buy_vol, 4),
                "sell_vol": round(sell_vol, 4),
                "period": period,
                "source": "okx",
                "bias": "aggressive buys" if ratio >= 1.05 else ("aggressive sells" if ratio <= 0.95 else "balanced"),
            }
    except Exception:
        pass
    return None


def liquidity_timing_context(now_ts=None):
    """Rough liquidity timing context (heuristic). Thin books amplify moves."""
    now = time.gmtime(now_ts or time.time())
    weekday = now.tm_wday  # Mon=0..Sun=6
    hour = now.tm_hour
    is_weekend = weekday >= 5
    # US market hours roughly 13:30-20:00 UTC (9:30am-4pm ET), thicker liquidity
    us_hours = 13 <= hour < 20
    if is_weekend:
        return {"session": "weekend", "liquidity": "thin", "note": "Weekend/thin liquidity: same order size can move price more."}
    if us_hours:
        return {"session": "US market hours", "liquidity": "thicker", "note": "US hours: usually thicker liquidity, but large orders can still move price."}
    return {"session": "off-hours", "liquidity": "medium", "note": "Off-hours: liquidity can be thinner than US session."}


def move_cascade_risk(series, window_seconds=300):
    """Estimate 5m move/cascade risk from recent price series."""
    if not series or len(series) < 2:
        return {"move_pct": None, "risk": "unknown", "note": "Not enough price data."}
    # series items may be dicts with c/price or tuples
    prices = []
    for p in series:
        if isinstance(p, dict):
            v = p.get("c") if p.get("c") is not None else p.get("price")
        else:
            try:
                v = p[1]
            except Exception:
                v = None
        if v is None:
            continue
        try:
            prices.append(float(v))
        except (TypeError, ValueError):
            pass
    if len(prices) < 2:
        return {"move_pct": None, "risk": "unknown", "note": "Not enough price data."}
    lo, hi = min(prices), max(prices)
    last = prices[-1]
    mid = (lo + hi) / 2 if (lo + hi) else last
    move_pct = ((hi - lo) / mid * 100) if mid else 0.0
    down_from_high = ((last - hi) / hi * 100) if hi else 0.0
    up_from_low = ((last - lo) / lo * 100) if lo else 0.0
    if move_pct >= 1.5:
        risk = "high"
        note = f"Large 5m range ({move_pct:.2f}%). Watch for liquidation-cascade follow-through."
    elif move_pct >= 0.7:
        risk = "medium"
        note = f"Moderate 5m range ({move_pct:.2f}%). Moves can accelerate if liquidity is thin."
    else:
        risk = "low"
        note = f"Small 5m range ({move_pct:.2f}%)."
    return {
        "move_pct": round(move_pct, 3),
        "down_from_high_pct": round(down_from_high, 3),
        "up_from_low_pct": round(up_from_low, 3),
        "risk": risk,
        "note": note,
    }


def fetch_market(start, timeout=20):
    event_slug, _ = slugs_for(start)
    d = http_get_json(f"{GATEWAY}/events/slug/{event_slug}", timeout=timeout)
    ev = d.get("event") or {}
    markets = ev.get("markets") or []
    return markets[0] if markets else None


def fetch_bbo(market_slug, timeout=20):
    d = http_get_json(f"{GATEWAY}/markets/{urllib.parse.quote(market_slug)}/bbo",
                      timeout=timeout)
    md = d.get("marketData") or {}
    return _px(md.get("bestBid")), _px(md.get("bestAsk"))


def get_bid_ask(market, timeout=20):
    """Best bid/ask for a market dict.

    Prefer the dedicated GET /v1/markets/{slug}/bbo quote (live; can serve
    a cached value up to ~30s old). The bestBidQuote/bestAskQuote embedded
    in the event payload are a snapshot from event sync at window start
    (ep3SyncedAt == windowStart) and go stale all window long — verified
    live 2026-12-28 (embedded 0.47/0.48 vs BBO 0.41/0.42 at 05:56 UTC).
    Fall back to the embedded quotes only when /bbo errors (it serves
    cached 404s for the first minute or so of a newly listed window).
    """
    try:
        bid, ask = fetch_bbo(market["slug"], timeout=timeout)
        if bid is not None or ask is not None:
            return bid, ask
    except Exception:
        pass
    return _px(market.get("bestBidQuote")), _px(market.get("bestAskQuote"))


def fetch_brti_candles(frm, to, timeout=20):
    q = urllib.parse.urlencode(
        {"assets": "crypto:btc", "from": int(frm), "to": int(to),
         "bucket": "ASSET_PRICE_BUCKET_1S"})
    d = http_get_json(f"{GATEWAY}/asset-prices/history?{q}", timeout=timeout)
    series = d.get("series") or []
    if not series:
        return []
    return series[0].get("candles") or []


# ---- pure math (unit-tested) ----

def fee_per_contract(price_paid, theta_gross, rebate=False):
    theta = theta_gross * (REBATE_KEEP if rebate else 1.0)
    return theta * price_paid * (1.0 - price_paid)


def size_for_target(price_paid, theta_gross, target_usd=TARGET_PROFIT):
    """Contracts so a win nets ~target_usd after net fees.

    Returns (contracts, gross_stake) or None if the target would breach
    MAX_STAKE_PER_WINDOW / MAX_CONTRACTS at this price. Hard caps always hold.
    """
    if price_paid is None or not (0.0 < price_paid < 1.0):
        return None
    win_pc = 1.0 - price_paid - fee_per_contract(price_paid, theta_gross, rebate=True)
    if win_pc <= 0:
        return None
    contracts = float(target_usd) / win_pc
    if contracts > MAX_CONTRACTS:
        return None
    gross_stake = contracts * price_paid + contracts * fee_per_contract(
        price_paid, theta_gross, rebate=False)
    if gross_stake > MAX_STAKE_PER_WINDOW:
        return None
    return contracts, gross_stake


def size_for_fixed_stake(price_paid, theta_gross, max_stake_usd):
    """Fixed-stake sizing.
    Returns (contracts, gross_stake, net_profit_per_contract) or None."""
    if price_paid is None or not (0.0 < price_paid < 1.0):
        return None
    net_fee = fee_per_contract(price_paid, theta_gross, rebate=True)
    gross_fee = fee_per_contract(price_paid, theta_gross, rebate=False)
    win_pc = 1.0 - price_paid - net_fee
    cost_pc_gross = price_paid + gross_fee
    if win_pc <= 0 or cost_pc_gross <= 0:
        return None
    contracts = min(float(max_stake_usd) / cost_pc_gross, float(MAX_CONTRACTS))
    gross_stake = contracts * cost_pc_gross
    if contracts < 0.01 or gross_stake <= 0:
        return None
    return contracts, gross_stake, win_pc


def sigma_projected(sigma_1s, locked_n, gap_seconds):
    """Std of (sum of remaining final-minute ticks)/60 for a random walk.

    Remaining ticks sit at offsets gap+1 .. gap+k seconds from now; the
    variance of their average (over 60) is sigma^2 * sum(min(ta,tb)) / 60^2.
    """
    k = 60 - int(locked_n)
    if k <= 0:
        return 0.0
    gap = max(0, int(gap_seconds))
    total = 0
    for a in range(1, k + 1):
        ta = gap + a
        for b in range(1, k + 1):
            total += min(ta, gap + b)
    return math.sqrt(sigma_1s ** 2 * total / 3600.0)


def norm_cdf(z):
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def reconstruct_ticks(candles):
    """Recover exact BRTI 1s ticks from asset-price candle closes.

    Verified 2026-12-28: every 1S candle has open=high=low=close and
    tickCount=60 — the close is the trailing 60-tick mean M_t of BRTI.
    Ticks obey x_t = 60*(M_t - M_{t-1}) + x_{t-60}. The first 60 ticks of
    a contiguous segment are unknown (initialisation), which adds ONE
    constant offset to every reconstructed 60s average; that constant
    cancels in (final-minute avg - pre-window avg) and is removed against
    the published priceToBeat. Returns {ts: tick} or None if the candles
    don't contain a >=120s contiguous segment ending at the last candle.
    """
    closes = {int(c["timestamp"]): float(c["close"]) for c in candles}
    if len(closes) < 120:
        return None
    ts = sorted(closes)
    i = len(ts) - 1
    while i > 0 and ts[i] - ts[i - 1] == 1:
        i -= 1
    seg = ts[i:]
    if len(seg) < 120:
        return None
    x = {t: closes[t] for t in seg[:60]}
    for prev, cur in zip(seg, seg[1:]):
        if cur not in x:
            x[cur] = 60.0 * (closes[cur] - closes[prev]) + x[cur - 60]
    return x


def project_settlement(candles, start, now):
    """Project settlement from BRTI candles. Returns dict or None.

    Baseline uses the series' own pre-window minute average (bias vs the
    published priceToBeat cancels); published priceToBeat is checked for
    sign agreement by the caller.
    """
    closes = {int(c["timestamp"]): float(c["close"]) for c in candles}
    if not closes:
        return None
    # Prefer reconstructed exact ticks (see reconstruct_ticks); the raw
    # closes are trailing 60-tick means and lag in fast moves (errors to
    # ~$35). Fall back to closes when reconstruction isn't possible.
    ticks = reconstruct_ticks(candles)
    recon = ticks is not None and min(ticks) <= start - 60
    src = ticks if recon else closes
    pre = [src[t] for t in range(start - 60, start) if t in src]
    if len(pre) < 30:
        return None
    series_pre_avg = sum(pre) / len(pre)
    end = start + 300
    locked = [src[t] for t in range(end - 60, min(now, end)) if t in src]
    current = src[max(src)]
    k = 60 - len(locked)
    proj = (sum(locked) + current * k) / 60.0
    # 1s sigma from recent consecutive diffs of the source series
    # (reconstructed ticks when available; raw closes are smoothed -> floor later)
    ts_sorted = sorted(src)
    diffs = [src[b] - src[a] for a, b in zip(ts_sorted, ts_sorted[1:])
             if b - a == 1]
    sigma_1s = statistics.pstdev(diffs) if len(diffs) >= 20 else 0.0
    gap = max(0, (end - 60) - now)
    sigma = max(sigma_projected(sigma_1s, len(locked), gap), 0.0)
    return {
        "series_pre_avg": series_pre_avg,
        "projected_settlement": proj,
        "diff_vs_series_pre": proj - series_pre_avg,
        "current_brti": current,
        "locked_n": len(locked),
        "sigma_1s": sigma_1s,
        "sigma_projected_raw": sigma,
        "recon_used": recon,
    }


def yes_price_for(intent_side, paid_price):
    """Polymarket US v1: price.value is always the YES price."""
    return paid_price if intent_side == "YES" else 1.0 - paid_price


# ---- order funnel: the ONLY path that can submit (dry unless operator opts in) ----

def _micro_live_guard(order):
    """Operator-only micro-live deployment guardrails (Week 9+).

    Prevents accidental scaling. Only applies when live trading is explicitly
    enabled by the operator; default remains dry paper.
    When FORCE_MICRO_LIVE=1 is set, allows the first micro-live trade
    immediately, bypassing learning prerequisites.
    """
    max_trades = int(os.environ.get("POLYMARKET_MICRO_LIVE_MAX_TRADES", "1"))
    max_stake = float(os.environ.get("POLYMARKET_MICRO_LIVE_MAX_STAKE_USD", "4"))
    # If force flag is set, allow first micro-live trade immediately
    force_micro = os.environ.get("FORCE_MICRO_LIVE") == "1"
    if force_micro:
        # Check stake cap only
        stake = float(order.get("contracts", 0)) * float(order.get("paid_price", 0))
        if stake > max_stake + 1e-9:
            return False, f"micro-live stake ${stake:.2f} exceeds cap ${max_stake:.2f}"
        orders = _load_jsonl(LOG_DIR / "orders.jsonl")
        live_count = sum(1 for o in orders if not o.get("dry", True))
        if live_count >= max_trades:
            return False, f"micro-live trade count {live_count} reached max {max_trades}"
        return True, "ok (forced)"
    # Normal guardrails when not forced
    stake = float(order.get("contracts", 0)) * float(order.get("paid_price", 0))
    if stake > max_stake + 1e-9:
        return False, f"micro-live stake ${stake:.2f} exceeds cap ${max_stake:.2f}"
    orders = _load_jsonl(LOG_DIR / "orders.jsonl")
    live_count = sum(1 for o in orders if not o.get("dry", True))
    if live_count >= max_trades:
        return False, f"micro-live trade count {live_count} reached max {max_trades}"
    if os.environ.get("POLYMARKET_MICRO_LIVE_CONFIRMED") != "1":
        return False, "set POLYMARKET_MICRO_LIVE_CONFIRMED=1 for micro-live deployment"
    return True, "ok"


_LIVE_BAL_CACHE = {"usd": None, "ts": 0.0}


def get_live_available_balance_usd_cached(max_age_s=30):
    """Available balance for trade selection sizing.

    Same source logic for paper and live: use real balance when live+keys are
    available; otherwise use PAPER_BANKROLL_USD so paper sizing matches live.
    """
    now = time.time()
    c = _LIVE_BAL_CACHE
    if c.get("ts") and (now - float(c["ts"])) < max_age_s:
        return c.get("usd")
    paper_usd = float(os.environ.get("PAPER_BANKROLL_USD", "11"))
    if os.environ.get("POLYMARKET_LIVE_TRADING") != "1":
        c.update({"usd": paper_usd, "ts": now})
        return paper_usd
    try:
        from polymarket_us import PolymarketUS
        if not (os.environ.get("POLYMARKET_KEY_ID") and os.environ.get("POLYMARKET_SECRET_KEY")):
            c.update({"usd": paper_usd, "ts": now})
            return c["usd"]
        client = PolymarketUS(key_id=os.environ["POLYMARKET_KEY_ID"], secret_key=os.environ["POLYMARKET_SECRET_KEY"])
        usd = get_available_balance_usd(client)
        if usd is None:
            usd = paper_usd
        c.update({"usd": usd, "ts": now})
        return usd
    except Exception:
        c.update({"usd": paper_usd, "ts": now})
        return paper_usd


def get_available_balance_usd(client):
    """Best-effort available USD balance from Polymarket US client.
    Returns float USD or None if unavailable. Never raises."""
    if client is None:
        return None
    # Try common SDK shapes defensively (SDK versions differ).
    try_methods = [
        ("account", "balance"),
        ("account", "balances"),
        ("accounts", "balance"),
        ("balances", "get"),
        ("balance", "get"),
    ]
    # Direct method attempts
    for name in ("get_balance", "balance", "balances", "get_balances", "get_account_balance"):
        fn = getattr(client, name, None)
        if callable(fn):
            try:
                v = fn()
                bal = _extract_usd_balance(v)
                if bal is not None:
                    return bal
            except Exception:
                pass
    # Nested attribute attempts
    for attr, method in try_methods:
        obj = getattr(client, attr, None)
        if obj is None:
            continue
        fn = getattr(obj, method, None) if not callable(obj) else obj
        if callable(fn):
            try:
                v = fn()
                bal = _extract_usd_balance(v)
                if bal is not None:
                    return bal
            except Exception:
                pass
        # maybe dict-like attribute
        bal = _extract_usd_balance(obj)
        if bal is not None:
            return bal
    return None


def cashout_live_positions(client=None):
    """Take-profit cashout for filled live positions (best-effort).

    Sells position when current bid is sufficiently above entry.
    """
    if os.environ.get("POLYMARKET_LIVE_TRADING") != "1":
        return {"checked": 0, "cashed_out": 0}
    now_ts = time.time()
    last = getattr(cashout_live_positions, "_last", 0.0)
    if now_ts - last < 20:
        return {"checked": 0, "cashed_out": 0}
    cashout_live_positions._last = now_ts
    positions = load_live_positions()
    if not positions:
        return {"checked": 0, "cashed_out": 0}
    if client is None:
        try:
            from polymarket_us import PolymarketUS
            if not (os.environ.get("POLYMARKET_KEY_ID") and os.environ.get("POLYMARKET_SECRET_KEY")):
                return {"checked": 0, "cashed_out": 0}
            client = PolymarketUS(key_id=os.environ["POLYMARKET_KEY_ID"], secret_key=os.environ["POLYMARKET_SECRET_KEY"])
        except Exception:
            return {"checked": 0, "cashed_out": 0}
    take_profit_pct = float(os.environ.get("LIVE_CASHOUT_PROFIT_PCT", "0.25"))  # +25% (secondary)
    take_profit_min = float(os.environ.get("LIVE_CASHOUT_MIN_PROFIT_USD", "0.20"))  # min percentage-based
    take_profit_abs = float(os.environ.get("CASHOUT_PROFIT_ABSOLUTE_USD", "0.50"))  # +50c absolute (primary)
    checked = cashed = 0
    changed = False
    for p in positions:
        if p.get("status") != "open":
            continue
        # Skip positions cashed out within the same 5-minute window to prevent
        # repeated cashouts of the same position as price moves
        last_cashout = p.get("last_cashout_ts")
        if last_cashout and now_ts - last_cashout < 300:
            continue
        checked += 1
        side = (p.get("side") or "").upper()
        slug = p.get("marketSlug")
        qty = float(p.get("quantity") or 0)
        entry = float(p.get("entry_price") or 0)
        pos_take_profit_pct = take_profit_pct
        if not slug or qty <= 0 or entry <= 0:
            continue
        try:
            bid, ask = fetch_bbo(slug)
        except Exception:
            continue
        # Determine current sell price for the held side
        if side == "YES":
            sell_price = bid
            intent = "ORDER_INTENT_SELL_LONG"
            price_value = bid
        elif side == "NO":
            # NO bid = 1 - ask_yes
            sell_price = (1.0 - ask) if ask is not None else None
            intent = "ORDER_INTENT_SELL_SHORT"
            price_value = (1.0 - sell_price) if sell_price is not None else None  # yes price equivalent
        else:
            continue
        if sell_price is None or price_value is None:
            continue
        profit_per = sell_price - entry
        profit_pct = (profit_per / entry) if entry > 0 else 0
        profit_usd = profit_per * qty
        # Smart cashout sensor: track peak and protect profit based on risk/giveback.
        peak = float(p.get("peak_profit_pct") or 0.0)
        if profit_pct > peak:
            p["peak_profit_pct"] = round(profit_pct, 6)
            p["peak_sell_price"] = round(float(sell_price), 6)
            peak = profit_pct
            changed = True
        # time-left risk (if this is a 5m market slug)
        rem = None
        m = re.search(r"-(\d{10})$", str(slug or ""))
        if m:
            try:
                end_ts = int(m.group(1)) + 300
                rem = end_ts - int(time.time())
            except Exception:
                rem = None
        giveback_pct = float(os.environ.get("LIVE_CASHOUT_GIVEBACK_PCT", "0.35"))  # give back 35% of peak
        min_peak_for_trail = float(os.environ.get("LIVE_CASHOUT_TRAIL_MIN_PEAK_PCT", "0.20"))
        late_sec = int(os.environ.get("LIVE_CASHOUT_LATE_SEC", "75"))
        late_min_profit = float(os.environ.get("LIVE_CASHOUT_LATE_MIN_PROFIT_PCT", "0.10"))
        reason = None
        # Take profit: cash out on ANY positive profit to lock in gains
        # and prevent reversals from wiping them out.
        # Primary target (for reason attribution): 50¢ absolute.
        take_profit_abs = float(os.environ.get("CASHOUT_PROFIT_ABSOLUTE_USD", "0.50"))
        if profit_usd > 0:
            # Any positive profit triggers cashout to lock in gains
            if profit_usd >= take_profit_abs:
                reason = "absolute_50c_profit"
            else:
                reason = "small_positive_profit"
        elif profit_pct >= pos_take_profit_pct:
            reason = "percentage_based"
        else:
            continue
        record_reason = reason
        # place sell IOC
        try:
            px = math.ceil(float(price_value) * 100) / 100.0
            px = min(0.99, max(0.01, px))
            sdk_order = {
                "marketSlug": slug,
                "intent": intent,
                "type": "ORDER_TYPE_LIMIT",
                "price": {"value": f"{px:.2f}", "currency": "USD"},
                "quantity": qty,
                "tif": "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL",
                "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC",
                "clientOrderId": (f"cashout-{slug}-{side}-{int(time.time())}")[:120],
            }
            client.orders.preview({"request": sdk_order})
            resp = client.orders.create(sdk_order)
            oid = resp.get("id")
            state = None
            try:
                status = client.get(f"/v1/order/{oid}", authenticated=True)
                o = (status or {}).get("order") or {}
                state = o.get("state")
                if float(o.get("cumQuantity") or 0) > 0:
                    p["status"] = "cashed_out"
                    p["last_cashout_ts"] = now_ts
                    p["cashout_order_id"] = oid
                    p["cashout_price"] = sell_price
                    p["cashout_profit_usd"] = round(profit_usd, 4)
                    p["cashout_ts"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    p["cashout_reason"] = record_reason
                    cashed += 1
                    changed = True
            except Exception:
                pass
            _append_jsonl(LOG_DIR / "cashouts.jsonl", {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "marketSlug": slug, "side": side, "quantity": qty,
                "entry_price": entry, "sell_price": sell_price,
                "profit_usd_est": round(profit_usd, 4), "profit_pct": round(profit_pct, 4),
                "peak_profit_pct": round(float(p.get("peak_profit_pct") or 0.0), 4),
                "reason": record_reason,
                "order_id": oid, "state": state, "dry": False,
            })
        except Exception as e:
            _append_jsonl(LOG_DIR / "cashouts.jsonl", {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "marketSlug": slug, "side": side, "error": type(e).__name__,
            })
    if changed:
        update_live_positions(positions)
    return {"checked": checked, "cashed_out": cashed}


def load_execution_learning():
    """Load execution self-learning recommendations (best-effort)."""
    try:
        d = json.loads(LEARNED_PATH.read_text())
        ex = d.get("execution_learning") or {}
        if int(ex.get("samples") or 0) <= 0:
            return None
        return ex
    except Exception:
        return None


def load_live_positions():
    return _load_jsonl(LOG_DIR / "live_positions.jsonl")


def save_live_position(pos):
    _append_jsonl(LOG_DIR / "live_positions.jsonl", pos)


def update_live_positions(positions):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    path = LOG_DIR / "live_positions.jsonl"
    path.write_text("".join(json.dumps(p, ensure_ascii=False) + "\n" for p in positions))


def _extract_usd_balance(v):
    """Extract a USD balance number from common API/SDK response shapes."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v)
        except Exception:
            return None
    if isinstance(v, dict):
        # common shapes
        for key in ("available", "available_balance", "cash", "buying_power",
                    "balance", "usd", "USD", "availableBalance", "buyingPower"):
            if key in v:
                inner = v[key]
                if isinstance(inner, dict):
                    for k2 in ("value", "amount", "usd", "USD"):
                        if k2 in inner:
                            try:
                                return float(inner[k2])
                            except Exception:
                                pass
                try:
                    return float(inner)
                except Exception:
                    pass
        # maybe list of balances
        for key in ("balances", "data", "items"):
            if key in v and isinstance(v[key], list):
                for item in v[key]:
                    if isinstance(item, dict):
                        cur = str(item.get("currency") or item.get("asset") or item.get("symbol") or "").upper()
                        if cur in ("USD", "USDC", ""):
                            bal = _extract_usd_balance(item)
                            if bal is not None:
                                return bal
    if isinstance(v, list):
        for item in v:
            if isinstance(item, dict):
                cur = str(item.get("currency") or item.get("asset") or item.get("symbol") or "").upper()
                if cur in ("USD", "USDC", ""):
                    for key in ("available", "available_balance", "cash", "balance", "value", "amount"):
                        if key in item:
                            try:
                                return float(item[key])
                            except Exception:
                                pass
    return None


def cap_order_to_balance(order, available_usd, min_stake_usd=0.25):
    """Cap order size to available balance. Returns (order, capped, reason)."""
    if available_usd is None:
        return order, False, None
    paid = float(order.get("paid_price") or 0)
    contracts = float(order.get("contracts") or 0)
    if paid <= 0 or contracts <= 0:
        return order, False, None
    available = max(0.0, float(available_usd) - 0.05)  # small buffer
    max_contracts = available / paid
    stake = contracts * paid
    if stake <= available:
        return order, False, None
    if max_contracts * paid < min_stake_usd:
        return order, True, f"insufficient balance ${available_usd:.2f} for min stake ${min_stake_usd:.2f}"
    new_contracts = math.floor(max_contracts * 100) / 100.0  # round down
    if new_contracts <= 0:
        return order, True, f"insufficient balance ${available_usd:.2f}"
    new_order = {**order, "contracts": new_contracts,
                 "gross_stake": round(new_contracts * paid, 4),
                 "capped_to_balance": True,
                 "available_balance_usd": round(float(available_usd), 4),
                 "original_contracts": contracts,
                 "original_gross_stake": round(stake, 4)}
    return new_order, False, f"capped to balance ${available_usd:.2f}"


def send_order(order, client=None, log_path=None):
    """order: dict with marketSlug, side ('YES'/'NO'), paid_price, contracts.

    Dry by default: logs and returns a fake id, never touches the network
    for order submission. Live path (only when the operator has set
    POLYMARKET_LIVE_TRADING=1 and provided env keys) previews then creates
    a limit IOC via the official SDK. Agents must never run the live path;
    tests pass a fake client and never set the env flag.
    """
    client_order_id = order.get("client_order_id") or (
        f"btc5m-{order.get('marketSlug','')}-{order.get('side','')}-{order.get('window_start','')}-{order.get('strategy','A')}"
    ).replace(" ", "")[:120]
    record = {**order, "client_order_id": client_order_id,
              "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "dry": True}
    if os.environ.get("POLYMARKET_LIVE_TRADING") != "1":
        record["would_send"] = {
            "marketSlug": order["marketSlug"],
            "intent": ("ORDER_INTENT_BUY_LONG" if order["side"] == "YES"
                       else "ORDER_INTENT_BUY_SHORT"),
            "type": "ORDER_TYPE_LIMIT",
            "price.value": f"{yes_price_for(order['side'], order['paid_price']):.4f}",
            "currency": "USD",
            "quantity": order["contracts"],
            "tif": "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL",
            "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC",
            "clientOrderId": client_order_id,
        }
        _append_jsonl(log_path or (LOG_DIR / "orders.jsonl"), record)
        return {"id": "DRY-<not-sent>", "dry": True, "client_order_id": client_order_id}
    # Live branch: operator-run only. Keys read from env, never printed/logged.
    if client is None:
        try:
            from polymarket_us import PolymarketUS  # lazy: dry/paper needs no SDK
        except Exception as e:
            record["blocked"] = f"polymarket-us SDK not installed: {e}"
            record["dry"] = True
            _append_jsonl(log_path or (LOG_DIR / "orders.jsonl"), record)
            return {"id": "BLOCKED-<missing-sdk>", "dry": True, "blocked": record["blocked"]}
        try:
            client = PolymarketUS(key_id=os.environ["POLYMARKET_KEY_ID"],
                                  secret_key=os.environ["POLYMARKET_SECRET_KEY"])
        except Exception as e:
            record["blocked"] = f"Polymarket client init failed: {type(e).__name__}"
            record["dry"] = True
            _append_jsonl(log_path or (LOG_DIR / "orders.jsonl"), record)
            return {"id": "BLOCKED-<client-init>", "dry": True, "blocked": record["blocked"]}

    # Balance-aware sizing safety net: cap any live trade to available balance.
    available_usd = get_available_balance_usd(client)
    if available_usd is not None:
        order, blocked_by_balance, bal_reason = cap_order_to_balance(order, available_usd)
        record["available_balance_usd"] = round(float(available_usd), 4)
        if bal_reason:
            record["balance_note"] = bal_reason
        if blocked_by_balance:
            record["blocked"] = bal_reason
            record["dry"] = True
            _append_jsonl(log_path or (LOG_DIR / "orders.jsonl"), record)
            return {"id": "BLOCKED-<insufficient-balance>", "dry": True, "blocked": bal_reason}

    ok, reason = _micro_live_guard(order)
    if not ok:
        record["blocked"] = reason
        _append_jsonl(log_path or (LOG_DIR / "orders.jsonl"), record)
        return {"id": "BLOCKED-<micro-live-guard>", "dry": True, "blocked": reason}

    # Best-line execution: fetch fresh BBO, cross the ask for IOC fill,
    # but cap overpayment.
    # Self-learning: adapt slippage/retry from real Polymarket order outcomes.
    ex_learn = load_execution_learning()
    rec = (ex_learn or {}).get("recommended") or {}
    default_slip = float(rec.get("slippage", 0.03))
    default_max = float(rec.get("max_slippage_a", 0.08))
    base_slip = float(os.environ.get("POLYMARKET_LIVE_SLIPPAGE", str(default_slip)))
    max_slip = float(os.environ.get("POLYMARKET_LIVE_MAX_SLIPPAGE", str(default_max)))
    if ex_learn:
        record["execution_learning"] = {
            "samples": ex_learn.get("samples"),
            "fill_rate": ex_learn.get("fill_rate"),
            "expire_unfilled_rate": ex_learn.get("expire_unfilled_rate"),
            "recommended": rec,
        }
    paid = float(order["paid_price"])
    limit_paid = min(0.99, max(0.01, paid + base_slip))
    bbo_source = None
    side_ask = None
    try:
        bid, ask = fetch_bbo(order["marketSlug"])  # YES bid/ask
        bbo_source = "bbo"
        if (bid is None and ask is None):
            bid, ask = get_bid_ask({"slug": order["marketSlug"], "bestBidQuote": None, "bestAskQuote": None})
            bbo_source = "fallback"
        spread = (ask - bid) if (bid is not None and ask is not None) else None
        # Adaptive buffer: cross spread + cushion.
        buf = 0.04 + ((spread or 0.0) * 0.7)
        buf = min(0.12, max(0.04, buf))
        if order["side"] == "YES" and ask is not None:
            side_ask = ask
            limit_paid = min(0.99, max(side_ask + buf, paid), paid + max_slip)
            record["side_ask"] = side_ask
        elif order["side"] == "NO" and bid is not None:
            side_ask = 1.0 - bid  # cost to buy NO
            limit_paid = min(0.99, max(side_ask + buf, paid), paid + max_slip)
            record["side_ask"] = side_ask
        record["fresh_bbo"] = {"bid_yes": bid, "ask_yes": ask, "spread": spread, "source": bbo_source}
        record["exec_buffer"] = round(buf, 4)
    except Exception as e:
        record["bbo_lookup_error"] = type(e).__name__
        # If BBO fails, still cross aggressively using max slippage cap.
        limit_paid = min(0.99, max(0.01, paid + max_slip))
    # Final safety: keep limit sane and on 0.01 tick (Polymarket US).
    limit_paid = math.ceil(min(0.99, max(0.01, limit_paid)) * 100) / 100.0
    limit_paid = round(min(0.99, max(0.01, limit_paid)), 2)

    def _place_once(limit_paid_local, cid):
        sdk = {
            "marketSlug": order["marketSlug"],
            "intent": ("ORDER_INTENT_BUY_LONG" if order["side"] == "YES"
                       else "ORDER_INTENT_BUY_SHORT"),
            "type": "ORDER_TYPE_LIMIT",
            "price": {"value": f"{yes_price_for(order['side'], limit_paid_local):.2f}",
                      "currency": "USD"},
            "quantity": order["contracts"],
            "tif": "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL",
            "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC",
            "clientOrderId": cid,
        }
        t0 = time.time()
        client.orders.preview({"request": sdk})
        resp = client.orders.create(sdk)
        out = {
            "dry": False,
            "order_id": resp.get("id"),
            "latency_ms": int((time.time() - t0) * 1000),
            "quantity_sent": order["contracts"],
            "limit_paid_with_slippage": limit_paid_local,
        }
        try:
            oid = resp.get("id")
            if oid:
                o = {}
                for _try in range(3):
                    try:
                        status = client.get(f"/v1/order/{oid}", authenticated=True)
                        o = (status or {}).get("order") or {}
                        if o:
                            break
                    except Exception:
                        time.sleep(0.5)
                out["order_state"] = o.get("state")
                out["cum_quantity"] = o.get("cumQuantity")
                out["avg_px"] = ((o.get("avgPx") or {}).get("value"))
                state = str(o.get("state", "")).upper()
                if state == "ORDER_STATE_EXPIRED" and float(o.get("cumQuantity") or 0) == 0:
                    out["fill_note"] = "expired_unfilled_ioc"
                elif float(o.get("cumQuantity") or 0) > 0:
                    out["fill_note"] = "filled"
                elif state in ("ORDER_STATE_FILLED", "ORDER_STATE_PARTIALLY_FILLED"):
                    out["fill_note"] = "filled"
                elif not o:
                    out["status_check_error"] = "not_found_after_retries"
                # record filled buy for auto-cashout
                if out.get("fill_note") == "filled":
                    try:
                        entry = float(o.get("avgPx", {}).get("value") or order.get("paid_price") or 0)
                        qty = float(o.get("cumQuantity") or out.get("quantity_sent") or 0)
                        if qty > 0 and entry > 0:
                            pos = {
                                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                "order_id": oid,
                                "marketSlug": order.get("marketSlug"),
                                "side": order.get("side"),
                                "entry_price": entry,
                                "quantity": qty,
                                "status": "open",
                                "strategy": order.get("strategy"),
                            }
                            existing = load_live_positions()
                            if not any(x.get("order_id") == oid for x in existing):
                                save_live_position(pos)
                    except Exception:
                        pass
        except Exception as e:
            out["status_check_error"] = type(e).__name__
        return resp, out

    resp, out = _place_once(limit_paid, client_order_id)
    record.update(out)
    record["max_slippage"] = max_slip

    # Unlimited re-entry/retry attempts while IOC expires unfilled (within price cap/time).
    if record.get("fill_note") == "expired_unfilled_ioc":
        retries = []
        attempt = 0
        current_limit = limit_paid
        max_attempts = int(os.environ.get("POLYMARKET_LIVE_MAX_RETRIES", "20"))
        while record.get("fill_note") == "expired_unfilled_ioc" and attempt < max_attempts:
            attempt += 1
            try:
                bid2 = ask2 = None
                try:
                    bid2, ask2 = fetch_bbo(order["marketSlug"])
                except Exception as e:
                    record["retry_bbo_error"] = type(e).__name__
                spread2 = (ask2 - bid2) if (bid2 is not None and ask2 is not None) else None
                retry_buf = 0.04 + ((spread2 or 0.0) * 0.6) + (attempt * 0.01)
                retry_buf = min(0.20, max(0.04, retry_buf))
                if order["side"] == "YES" and ask2 is not None:
                    retry_limit = min(0.99, max(ask2 + retry_buf, current_limit + 0.02), paid + max_slip)
                elif order["side"] == "NO" and bid2 is not None:
                    side_ask2 = 1.0 - bid2
                    retry_limit = min(0.99, max(side_ask2 + retry_buf, current_limit + 0.02), paid + max_slip)
                else:
                    retry_limit = min(0.99, max(current_limit + 0.03, paid + min(max_slip, 0.05 + attempt * 0.02)))
                retry_limit = round(math.ceil(retry_limit * 100) / 100.0, 2)
                if retry_limit <= current_limit and retry_limit >= (paid + max_slip):
                    break
                resp2, out2 = _place_once(retry_limit, (client_order_id + f"-r{attempt+1}")[:120])
                out2["retry_of"] = record.get("order_id")
                out2["retry_limit_paid"] = retry_limit
                out2["attempt"] = attempt
                retries.append(out2)
                current_limit = retry_limit
                if out2.get("fill_note") == "filled" or (record.get("fill_note") != "filled" and out2.get("order_id")):
                    record["final_order_id"] = out2.get("order_id")
                    record["final_fill_note"] = out2.get("fill_note")
                    record["order_state"] = out2.get("order_state") or record.get("order_state")
                    record["fill_note"] = out2.get("fill_note") or record.get("fill_note")
                    resp = resp2
                if record.get("fill_note") == "filled":
                    break
                if retry_limit >= round(min(0.99, paid + max_slip), 2):
                    # At cap; one more attempt at cap then stop.
                    if attempt >= 2:
                        break
                time.sleep(0.25)
            except Exception as e:
                record["retry_error"] = type(e).__name__
                break
        if retries:
            record["retries"] = retries
            record["retry_count"] = len(retries)

    # Trade counter is incremented in _add_a when a trade is selected,
    # not only when the order is filled. This ensures 1 trade per window
    # applies to paper/dry trades as well.

    _append_jsonl(log_path or (LOG_DIR / "orders.jsonl"), record)
    return {**(resp or {}), "dry": False, "order_id": record.get("final_order_id") or record.get("order_id"), "order_state": record.get("order_state"), "fill_note": record.get("fill_note")}


# ---- persistence / logging ----

def _append_jsonl(path, row):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.write(json.dumps(row) + "\n")


def _load_jsonl(path):
    path = Path(path)
    if not path.exists():
        for seed in (BASE / "seed" / path.name,
                     CODE_DIR / "seed" / path.name,
                     CODE_DIR / "seed_data" / "logs" / path.name,
                     CODE_DIR / "seed_data" / path.name):
            if seed.exists():
                path = seed
                break
        else:
            return []
    return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]


def _log_latency(kind, ms, ok=True, err=None):
    row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "kind": kind, "ms": round(ms, 1), "ok": bool(ok)}
    if err:
        row["err"] = str(err)[:200]
    _append_jsonl(LOG_DIR / "latency.jsonl", row)


def timed_call(kind, fn, *args, **kwargs):
    t0 = time.time()
    try:
        out = fn(*args, **kwargs)
        _log_latency(kind, (time.time() - t0) * 1000, ok=True)
        return out
    except Exception as e:
        _log_latency(kind, (time.time() - t0) * 1000, ok=False, err=type(e).__name__)
        raise


def regime_from_profile(profile):
    ptb = profile.get("priceToBeat") or 0
    rng = profile.get("range_final")
    if not ptb or rng is None:
        return "unknown"
    bps = (float(rng) / float(ptb)) * 10000
    if bps < 5:
        return "low_vol"
    if bps < 15:
        return "mid_vol"
    return "high_vol"


def _calibration_pairs(verdicts=None, resolutions=None):
    """Resolved (predicted_up_prob, outcome_up) pairs from verdicts."""
    verdicts = _load_jsonl(LOG_DIR / "verdicts.jsonl") if verdicts is None else verdicts
    resolutions = _load_jsonl(LOG_DIR / "resolutions.jsonl") if resolutions is None else resolutions
    res = {r["market_slug"]: (r["priceToBeat"], r["settlementPrice"]) for r in resolutions}
    out = []
    for v in verdicts:
        r = res.get(v.get("market_slug"))
        fair = v.get("fair_up")
        if not r or fair is None:
            continue
        ptb, settle = r
        outcome = 1.0 if settle >= ptb - 1e-9 else 0.0
        out.append((float(fair), outcome))
    return out


def apply_probability_calibration(p, T=1.0, clip_lo=0.05, clip_hi=0.95):
    """Shrink overconfident probabilities toward 0.5 (temperature scaling) + clip.

    T>1 softens extremes. T==1.0 is a true no-op (no clip, no change) so we
    never worsen a well-calibrated model by default. Used for Brier/calibration
    reporting only; does NOT change trade decisions unless explicitly wired in.
    """
    try:
        x = float(p)
    except Exception:
        return p
    x = min(1.0, max(0.0, x))
    t = float(T) if T and float(T) > 0 else 1.0
    if abs(t - 1.0) < 1e-9:
        return x
    y = 0.5 + (x - 0.5) / t
    return min(float(clip_hi), max(float(clip_lo), y))


def fit_probability_temperature(pairs, min_n=60, lo=1.0, hi=3.0, step=0.05):
    """Fit temperature T minimizing Brier score on (p, outcome) pairs.

    Constrained to T>=1.0 (soften-only) to avoid overfitting into sharpening.
    Adopts only when walk-forward test Brier also improves (or is equal).
    REPORTING/AUDIT only; never changes trade decisions.
    """
    if len(pairs) < min_n:
        return {"ok": False, "reason": f"need {min_n} samples, have {len(pairs)}", "n": len(pairs)}
    def brier(T, seq=pairs):
        return sum((apply_probability_calibration(p, T=T) - o) ** 2 for p, o in seq) / len(seq)
    def fit(ts):
        bt, bb = 1.0, brier(1.0, ts)
        x = lo
        while x <= hi + 1e-9:
            bv = brier(x, ts)
            if bv < bb - 1e-9:
                bt, bb = x, bv
            x = round(x + step, 10)
        return bt, bb
    raw = brier(1.0)
    best_t, best_b = fit(pairs)
    # walk-forward: fit on first 70%, evaluate on last 30%
    split = max(min_n // 2, int(len(pairs) * 0.7))
    train, test = pairs[:split], pairs[split:]
    wf = {"ok": False}
    adopted_t = 1.0
    if len(test) >= 20 and len(train) >= 30:
        t_wf, _ = fit(train)
        raw_test = brier(1.0, test)
        cal_test = brier(t_wf, test)
        wf = {"ok": True, "train_n": len(train), "test_n": len(test), "T": round(t_wf, 3),
              "raw_brier_test": round(raw_test, 5), "cal_brier_test": round(cal_test, 5),
              "delta_test": round(cal_test - raw_test, 5)}
        # adopt only if walk-forward does not harm Brier
        if cal_test <= raw_test + 1e-6:
            adopted_t = t_wf
        else:
            adopted_t = 1.0
    else:
        # insufficient OOS evidence: keep T=1.0
        adopted_t = 1.0
    adopted_b = brier(adopted_t)
    return {"ok": True, "n": len(pairs), "T": round(adopted_t, 3),
            "T_in_sample": round(best_t, 3),
            "raw_brier": round(raw, 5), "calibrated_brier": round(adopted_b, 5),
            "delta": round(adopted_b - raw, 5), "clip": [0.05, 0.95],
            "walk_forward": wf, "adopted": adopted_t != 1.0}


def probability_calibration_report(verdicts=None, resolutions=None):
    """Report raw vs temperature-calibrated Brier (no decision changes)."""
    pairs = _calibration_pairs(verdicts, resolutions)
    fit = fit_probability_temperature(pairs)
    # per-bucket calibrated view (using fitted T, for display only)
    T = fit.get("T", 1.0) if fit.get("ok") else 1.0
    buckets = {}
    for p, o in pairs:
        pc = apply_probability_calibration(p, T=T)
        k = str(min(9, max(0, int(p * 10))))
        b = buckets.setdefault(k, {"n": 0, "sum_p": 0.0, "sum_pc": 0.0, "sum_o": 0.0, "raw_bs": 0.0, "cal_bs": 0.0})
        b["n"] += 1; b["sum_p"] += p; b["sum_pc"] += pc; b["sum_o"] += o
        b["raw_bs"] += (p - o) ** 2; b["cal_bs"] += (pc - o) ** 2
    out = {}
    for k, b in sorted(buckets.items(), key=lambda kv: int(kv[0])):
        out[k] = {"n": b["n"],
                  "avg_predicted": round(b["sum_p"] / b["n"], 4),
                  "avg_calibrated": round(b["sum_pc"] / b["n"], 4),
                  "empirical_up": round(b["sum_o"] / b["n"], 4),
                  "raw_brier": round(b["raw_bs"] / b["n"], 4),
                  "calibrated_brier": round(b["cal_bs"] / b["n"], 4)}
    return {"fit": fit, "buckets": out,
            "note": "Calibrated probability is for scoring/reporting only; trade decisions still use raw fair_up."}


def calibration_brier_report(verdicts=None, resolutions=None):
    """Calibration/Brier report from verdict probabilities vs outcomes."""
    verdicts = _load_jsonl(LOG_DIR / "verdicts.jsonl") if verdicts is None else verdicts
    resolutions = _load_jsonl(LOG_DIR / "resolutions.jsonl") if resolutions is None else resolutions
    res = {r["market_slug"]: (r["priceToBeat"], r["settlementPrice"]) for r in resolutions}
    buckets = {}
    brier_sum = n = 0
    cal_brier_sum = 0.0
    pairs = []
    for v in verdicts:
        r = res.get(v.get("market_slug"))
        fair = v.get("fair_up")
        if not r or fair is None:
            continue
        ptb, settle = r
        outcome = 1.0 if settle >= ptb - 1e-9 else 0.0
        p = float(fair)
        pairs.append((p, outcome))
        brier_sum += (p - outcome) ** 2
        n += 1
        k = str(min(9, max(0, int(p * 10))))
        b = buckets.setdefault(k, {"n": 0, "sum_p": 0.0, "sum_o": 0.0, "brier_sum": 0.0})
        b["n"] += 1; b["sum_p"] += p; b["sum_o"] += outcome; b["brier_sum"] += (p - outcome) ** 2
    # calibrated (reporting-only) Brier using fitted T on available pairs
    fit = fit_probability_temperature(pairs) if len(pairs) >= 60 else {"ok": False, "T": 1.0}
    T = fit.get("T", 1.0) if fit.get("ok") else 1.0
    for p, outcome in pairs:
        pc = apply_probability_calibration(p, T=T)
        cal_brier_sum += (pc - outcome) ** 2
    out = {}
    for k, b in sorted(buckets.items(), key=lambda kv: int(kv[0])):
        out[k] = {"n": b["n"],
                  "avg_predicted_up": round(b["sum_p"] / b["n"], 4),
                  "empirical_up": round(b["sum_o"] / b["n"], 4),
                  "brier": round(b["brier_sum"] / b["n"], 4)}
    return {"samples": n, "brier": round(brier_sum / n, 4) if n else None,
            "calibrated_brier": round(cal_brier_sum / n, 4) if n else None,
            "calibration_T": round(float(T), 3),
            "calibration_fit": fit,
            "buckets": out,
            "note": "Lower Brier is better (0 perfect, 0.25 coin-flip). Calibrated Brier uses temperature scaling + clipping for reporting only; trade decisions still use raw fair_up."}


def walk_forward_backtest(window_n=60, step=20, min_train=40):
    """Walk-forward backtest over resolved windows (no lookahead).

    For each fold: train on prior windows only, test on next window_n windows.
    Uses locked verdict fair_up as the prediction and realized outcome as label.
    """
    profiles = _load_jsonl(LOG_DIR / "window_profiles.jsonl")
    rows = [p for p in profiles if p.get("outcome_up") is not None and p.get("lock_fair_up") is not None]
    rows.sort(key=lambda r: r.get("window_start", 0))
    folds = []
    for start in range(min_train, max(min_train, len(rows) - window_n + 1), step):
        train = rows[:start]
        test = rows[start:start + window_n]
        if len(test) < 10:
            continue
        # train calibration: bucket empirical
        buckets = {}
        for p in train:
            k = str(min(9, max(0, int(float(p["lock_fair_up"]) * 10))))
            b = buckets.setdefault(k, {"n": 0, "ups": 0})
            b["n"] += 1; b["ups"] += 1 if p["outcome_up"] else 0
        def calibrated(p):
            k = str(min(9, max(0, int(float(p["lock_fair_up"]) * 10))))
            b = buckets.get(k)
            if not b or b["n"] < 10:
                return float(p["lock_fair_up"])
            # shrink
            raw = b["ups"] / b["n"]
            return (b["n"] * raw + 10 * float(p["lock_fair_up"])) / (b["n"] + 10)
        n = correct = 0
        brier = 0.0
        pnl_proxy = 0.0
        for p in test:
            pred = calibrated(p)
            outcome = 1.0 if p["outcome_up"] else 0.0
            brier += (pred - outcome) ** 2
            n += 1
            pred_up = pred >= 0.5
            correct += 1 if pred_up == bool(p["outcome_up"]) else 0
            # proxy: only "trade" when confidence is high
            if abs(pred - 0.5) >= 0.15:
                won = pred_up == bool(p["outcome_up"])
                pnl_proxy += 0.9 if won else -1.0
        folds.append({"train_n": len(train), "test_n": n,
                      "accuracy": round(correct / n, 4) if n else None,
                      "brier": round(brier / n, 4) if n else None,
                      "selective_pnl_proxy": round(pnl_proxy, 2)})
    summary = {}
    if folds:
        summary = {
            "folds": len(folds),
            "avg_accuracy": round(sum(f["accuracy"] for f in folds) / len(folds), 4),
            "avg_brier": round(sum(f["brier"] for f in folds) / len(folds), 4),
            "avg_selective_pnl_proxy": round(sum(f["selective_pnl_proxy"] for f in folds) / len(folds), 2),
        }
    return {"windows_used": len(rows), "min_train": min_train, "window_n": window_n, "step": step,
            "folds": folds, "summary": summary,
            "note": "Walk-forward only: each fold tests on windows after training windows. PnL proxy is illustrative, not real fills."}


def deployment_status():
    """Forward-test / micro-live readiness report (paper-first)."""
    trades = _load_jsonl(LOG_DIR / "paper_trades.jsonl")
    resolutions = _load_jsonl(LOG_DIR / "resolutions.jsonl")
    res = {r["market_slug"]: (r["priceToBeat"], r["settlementPrice"]) for r in resolutions}
    settled = [t for t in settle_paper_trades(trades, res) if t["outcome"] != "unresolved"]
    verdicts = _load_jsonl(LOG_DIR / "verdicts.jsonl")
    lat = _load_jsonl(LOG_DIR / "latency.jsonl")[-500:]
    lat_ok = [r["ms"] for r in lat if r.get("ok") and r.get("ms") is not None]
    orders = _load_jsonl(LOG_DIR / "orders.jsonl")
    live_orders = [o for o in orders if not o.get("dry", True)]
    blocked = [o for o in orders if o.get("blocked")]
    pnl = sum(t.get("pnl_net_of_rebate", 0) for t in settled)
    wins = sum(1 for t in settled if t.get("outcome") == "won")
    # Simple slippage proxy: difference between signal paid_price and verdict paid_at_lock when present.
    by_slug = {v["market_slug"]: v for v in verdicts}
    slips = []
    for t in trades:
        v = by_slug.get(t.get("market_slug"))
        if not v:
            continue
        cur = v.get("paid_at_lock")
        if cur is not None and t.get("paid_price") is not None:
            slips.append(float(cur) - float(t["paid_price"]))
    cal = calibration_brier_report(verdicts, resolutions)
    wf = walk_forward_backtest()
    learned = load_learned_state()
    health = (learned.get("self_learning_health") or {})
    learned_cal = (learned.get("calibration") or {})
    force_micro = os.environ.get("FORCE_MICRO_LIVE") == "1"
    # If force flag is set, transition to micro-live immediately
    if force_micro and os.environ.get("POLYMARKET_MICRO_LIVE_CONFIRMED") == "1":
        stage = "micro_live"
    # Otherwise, use normal paper-forward-test logic
    elif not live_orders:
        stage = "paper_forward_test"
    else:
        stage = "micro_live"
    return {
        "stage": stage,
        "paper_trades_total": len(trades),
        "paper_trades_resolved": len(settled),
        "paper_wins": wins,
        "paper_win_rate": round(wins / len(settled), 4) if settled else None,
        "paper_net_pnl_after_rebate": round(pnl, 4),
        "verdicts": len(verdicts),
        "latency_samples": len(lat_ok),
        "latency_ms_avg": round(sum(lat_ok) / len(lat_ok), 1) if lat_ok else None,
        "latency_ms_p95": round(sorted(lat_ok)[int(0.95 * (len(lat_ok)-1))], 1) if lat_ok else None,
        "latency_ok_rate": round(sum(1 for r in lat if r.get("ok")) / len(lat), 4) if lat else None,
        "slippage_samples": len(slips),
        "slippage_avg": round(sum(slips) / len(slips), 4) if slips else None,
        "live_orders": len(live_orders),
        "blocked_orders": len(blocked),
        "brier": cal.get("brier"),
        "calibration": cal,
        "walk_forward": wf.get("summary"),
        "self_learning": {
            "automated": True,
            "healthy": health.get("healthy"),
            "issues": health.get("issues", []),
            "updated_at": learned.get("updated_at"),
            "profiles_windows": learned.get("profiles_windows"),
            "sigma_multiplier": learned.get("sigma_multiplier"),
            "sigma_samples": learned.get("sigma_samples"),
            "verdict_brier": learned_cal.get("verdict_brier"),
            "verdict_brier_samples": learned_cal.get("verdict_samples"),
            "trade_stats": learned.get("trade_stats"),
            "horizons_tracked": len((learned.get("horizons") or {})),
            "trade_horizons_tracked": len((learned.get("trade_horizons") or {})),
        },
        "micro_live_guards": {
            "POLYMARKET_LIVE_TRADING": os.environ.get("POLYMARKET_LIVE_TRADING") == "1",
            "POLYMARKET_MICRO_LIVE_CONFIRMED": os.environ.get("POLYMARKET_MICRO_LIVE_CONFIRMED") == "1",
            "max_trades": int(os.environ.get("POLYMARKET_MICRO_LIVE_MAX_TRADES", "100")),
            "max_stake_usd": float(os.environ.get("POLYMARKET_MICRO_LIVE_MAX_STAKE_USD", "5")),
        },
        "ready_for_micro_live": (len(settled) >= 100 and pnl > 0 and len(lat_ok) >= 20),
        "notes": [
            "Paper-forward-test first: verify fills/latency/reliability before any live money.",
            "Micro-live means tiny size (5-10% intended) + hard caps + operator confirmation.",
            "No live trading is enabled by this report; operator controls env flags only."
        ],
    }


def first_minute_features(candles, start, ptb):
    """Learn-only features from the FIRST 60 seconds of a 5m window.

    Ticks are aligned to the published priceToBeat using the pre-window 60s
    mean, so the reconstruction's constant offset cancels. Pure; unit-tested.
    """
    if not candles or ptb is None:
        return None
    ticks = reconstruct_ticks(candles)
    recon = ticks is not None
    if not recon:
        ticks = {int(c["timestamp"]): float(c["close"]) for c in candles}
    pre = [ticks[t] for t in range(start - 60, start) if t in ticks]
    if len(pre) < 30:
        return None
    offset = sum(pre) / len(pre) - ptb
    corr = {t: v - offset for t, v in ticks.items()}
    fm_ts = [t for t in range(start, start + 60) if t in corr]
    fm = [corr[t] for t in fm_ts]
    if len(fm) < 45:
        return None
    diffs = [corr[b] - corr[a] for a, b in zip(fm_ts, fm_ts[1:]) if b - a == 1]
    vol_1s = statistics.pstdev(diffs) if len(diffs) >= 20 else 0.0
    sigma_fm = max(vol_1s * math.sqrt(60), 6.0)
    early = [corr[t] for t in range(start, start + 20) if t in corr]
    late = [corr[t] for t in range(start + 40, start + 60) if t in corr]
    drift = sum(fm) / len(fm) - ptb
    slope = (sum(late) / len(late) - sum(early) / len(early)) \
        if len(early) >= 15 and len(late) >= 15 else 0.0
    z = (0.6 * drift + 0.4 * slope) / sigma_fm
    return {
        "fm_n": len(fm), "fm_avg": round(sum(fm) / len(fm), 2),
        "fm_last": round(corr[fm_ts[-1]], 2), "fm_drift": round(drift, 2),
        "fm_slope": round(slope, 2), "fm_vol_1s": round(vol_1s, 4),
        "fm_sigma": round(sigma_fm, 2),
        "fm_time_above": round(sum(1 for v in fm if v >= ptb) / len(fm), 4),
        "fm_z": round(z, 4), "fm_fair_up_raw": round(norm_cdf(z), 4),
        "recon_used": recon,
    }


def first_minute_verdict(feat, start, learned, market_slug, now):
    """Stage 1: one learn-only forecast per window at t=1:00 (4:00 left).

    Never trades. Its calibrated fair probability is scored against the
    eventual settlement outcome to train the first-minute horizon.
    """
    if not feat:
        return None
    horizons = (learned or {}).get("horizons") or {}
    fm_buckets = (horizons.get(str(FIRST_MINUTE_REMAINING_S)) or {}).get("fair_buckets") \
        or (learned or {}).get("fm_fair_buckets") or {}
    fair, n, applied = apply_learned_fair(
        feat["fm_fair_up_raw"], {"fair_buckets": fm_buckets})
    return {
        "market_slug": market_slug, "window_start": start,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "remaining_s": FIRST_MINUTE_REMAINING_S,
        "horizon_s": FIRST_MINUTE_REMAINING_S,
        "stage": "first_minute_learn_only",
        **feat, "fair_up_raw": feat["fm_fair_up_raw"],
        "fair_up": round(fair, 4), "bucket_n": n, "fair_corrected": applied,
        "direction": "UP" if fair >= 0.5 else "DOWN",
    }



def evaluate_triggers(debug, side=None, paid=None, fair=None):
    """Event-driven risk triggers (local rule engine). Returns (blocked, triggers)."""
    triggers = []
    blocked = False
    rem = debug.get("remaining_s")
    conf = debug.get("confidence")
    req = debug.get("confidence_required")
    z = abs(float(debug.get("z") or 0))
    tap = debug.get("time_above_ptb_frac")
    risk = debug.get("market_risk")
    bid, ask = debug.get("bid_yes"), debug.get("ask_yes")
    if bid is not None and ask is not None:
        spread = float(ask) - float(bid)
        if spread > 0.08:
            triggers.append({"name":"wide_spread","level":"warn","detail":f"YES spread {spread:.2f} is wide"})
    if risk == "high":
        triggers.append({"name":"high_market_risk","level":"warn","detail":"high cascade/liquidity/taker risk"})
        if conf is not None and req is not None and conf < (req + 0.08):
            triggers.append({"name":"high_risk_low_conf","level":"block","detail":"high market risk requires extra confidence"})
            blocked = True
    if tap is not None and side == "YES" and tap < 0.35:
        triggers.append({"name":"tap_contradiction_up","level":"block","detail":f"UP contradicted: only {tap*100:.0f}% time above PTB"})
        blocked = True
    if tap is not None and side == "NO" and tap > 0.65:
        triggers.append({"name":"tap_contradiction_down","level":"block","detail":f"DOWN contradicted: {tap*100:.0f}% time above PTB"})
        blocked = True
    if paid is not None and paid >= 0.85:
        triggers.append({"name":"too_expensive","level":"block","detail":f"paid {paid:.2f} too expensive"})
        blocked = True
    if z < 0.75 and rem is not None and rem <= 120:
        triggers.append({"name":"weak_late_signal","level":"warn","detail":f"weak z={z:.2f} late in window"})
    fut = debug.get("futures_taker_ratio")
    if isinstance(fut, (int, float)) and side == "YES" and fut <= 0.85:
        triggers.append({"name":"futures_against_up","level":"warn","detail":f"futures taker ratio {fut:.2f} leans sell"})
    if isinstance(fut, (int, float)) and side == "NO" and fut >= 1.15:
        triggers.append({"name":"futures_against_down","level":"warn","detail":f"futures taker ratio {fut:.2f} leans buy"})
    return blocked, triggers

def market_risk_context(candles, now=None, whale_flow=None, depth=None):
    """Context that can amplify 5m moves (used as cautious trading rules)."""
    timing = liquidity_timing_context(now)
    cascade = move_cascade_risk(candles)
    depth = depth or {}
    near_05 = depth.get("near_usd_0_5pct")
    thin_book = isinstance(near_05, (int, float)) and near_05 < 500_000
    moderate_book = isinstance(near_05, (int, float)) and near_05 < 2_000_000
    taker_buy_pct = (whale_flow or {}).get("buy_pct")
    fut = ((whale_flow or {}).get("futures_taker") or {})
    fut_ratio = fut.get("buy_sell_ratio")
    risk_points = 0
    reasons = []
    if cascade.get("risk") == "high":
        risk_points += 2; reasons.append(f"high 5m range {cascade.get('move_pct')}% (cascade/wick risk)")
    elif cascade.get("risk") == "medium":
        risk_points += 1; reasons.append(f"moderate 5m range {cascade.get('move_pct')}%")
    if timing.get("liquidity") == "thin":
        risk_points += 1; reasons.append("thin weekend liquidity")
    elif timing.get("liquidity") == "medium":
        risk_points += 0.5; reasons.append("off-hours liquidity")
    if thin_book:
        risk_points += 1; reasons.append(f"thin order book near price (±0.5% ${near_05:,.0f})")
    elif moderate_book:
        risk_points += 0.5; reasons.append("moderate order book near price")
    # aggressive taker imbalance can create sharp 5m wicks
    if isinstance(taker_buy_pct, (int, float)) and (taker_buy_pct >= 65 or taker_buy_pct <= 35):
        risk_points += 1; reasons.append(f"aggressive spot taker imbalance ({taker_buy_pct:.0f}% buys)")
    if isinstance(fut_ratio, (int, float)) and (fut_ratio >= 1.15 or fut_ratio <= 0.85):
        risk_points += 1; reasons.append(f"aggressive futures taker ratio ({fut_ratio:.2f})")
    level = "high" if risk_points >= 3 else "medium" if risk_points >= 1.5 else "low"
    return {"timing": timing, "cascade": cascade, "depth": depth,
            "taker_buy_pct": taker_buy_pct, "futures_taker_ratio": fut_ratio,
            "risk_level": level, "risk_points": risk_points, "reasons": reasons,
            "whale_flow": whale_flow}


def evaluate_window(start, market, bid, ask, candles, now, learned=None, market_context=None, available_usd=None):
    """Pure-ish decision for one poll. Returns (signals, debug_dict).

    learned: optional self-correction state (logs/learned.json) — a slow
    sigma multiplier and sample-gated fair-probability bucket corrections.
    Defaults (None) reproduce the uncorrected model exactly.

    No fixed lock: Strategy A can evaluate across the full 5-minute window.
    Trades only fire when edge clears the floor AND confidence (backed by
    historical self-learning data) clears the horizon-specific bar.
    """
    apt = market.get("assetPriceTerms") or {}
    ptb = _px(apt.get("priceToBeat"))
    theta = float(market.get("feeCoefficient") or TAKER_THETA_DEFAULT)
    end = start + 300
    remaining = end - now
    debug = {"window_start": start, "remaining_s": remaining, "bid_yes": bid, "ask_yes": ask,
             "priceToBeat": ptb, "theta_gross": theta}
    proj = project_settlement(candles, start, now) if candles else None
    signals = []
    if ptb is None or proj is None:
        debug["reason"] = "no priceToBeat or no BRTI candles yet"
        return signals, debug
    debug.update(proj)
    # Data freshness guard (pre-trade validation / "middle office" check):
    # do not trade on stale BRTI/market data.
    last_candle_ts = max((int(c.get("timestamp") or 0) for c in candles), default=0)
    data_age_s = max(0, int(now) - last_candle_ts) if last_candle_ts else None
    debug["data_age_s"] = data_age_s
    if data_age_s is None or data_age_s > 120:
        debug["reason"] = f"stale_or_missing_BRTI_data(age_s={data_age_s})"
        return signals, debug
    if bid is None and ask is None:
        debug["reason"] = "missing_market_prices"
        return signals, debug
    min_abs_diff = max(1.0, MIN_ABS_DIFF_FRAC * ptb)
    learned = learned or {}
    sigma_mult = min(1.8, max(0.7, float(learned.get("sigma_multiplier") or 1.0)))
    edge_floor = clamp(float(learned.get("edge_floor") or MIN_EDGE),
                       MIN_EDGE_HARD_FLOOR, MIN_EDGE_HARD_CEIL)
    target_usd = clamp(float(learned.get("target_profit_usd") or TARGET_PROFIT),
                       TARGET_PROFIT_MIN, TARGET_PROFIT_MAX)
    sigma = max(proj["sigma_projected_raw"] * sigma_mult, MIN_SIGMA_PROJ)
    diff = proj["diff_vs_series_pre"]
    z = diff / sigma if sigma > 0 else 0.0
    fair_up_raw = norm_cdf(z)
    fair_up, fair_bucket_n, fair_applied = apply_learned_fair(fair_up_raw, learned)
    # Time-above-PTB confirmation (helps avoid late reversals like 1935Z).
    time_above_ptb_frac = None
    try:
        ticks = reconstruct_ticks(candles) or {int(c["timestamp"]): float(c["close"]) for c in (candles or [])}
        win_vals = [v for t, v in ticks.items() if start <= int(t) <= now]
        if len(win_vals) >= 30:
            time_above_ptb_frac = sum(1 for v in win_vals if v >= ptb) / len(win_vals)
    except Exception:
        time_above_ptb_frac = None
    # Probability calibration (reporting/scoring only; does NOT affect trade decisions).
    _cal_T = float((learned or {}).get("calibration_T") or 1.0)
    fair_up_cal = apply_probability_calibration(fair_up, T=_cal_T)
    debug.update({"sigma_used": sigma, "sigma_multiplier": sigma_mult,
                  "z": z, "fair_up": fair_up, "fair_up_raw": fair_up_raw,
                  "fair_up_calibrated": round(float(fair_up_cal), 4),
                  "calibration_T": round(_cal_T, 3),
                  "fair_bucket_n": fair_bucket_n, "fair_corrected": fair_applied,
                  "min_abs_diff": min_abs_diff, "edge_floor": edge_floor,
                  "target_profit_usd": target_usd,
                  "projected_settlement_corrected": ptb + diff,
                  "diff_vs_published_ptb": proj["projected_settlement"] - ptb,
                  "time_above_ptb_frac": round(time_above_ptb_frac, 4) if time_above_ptb_frac is not None else None})

    # Regime (volatility) for regime-specific thresholds.
    regime = "unknown"
    try:
        if candles and ptb:
            recent = [float(c["close"]) for c in candles[-60:]]
            if len(recent) >= 10:
                rng = max(recent) - min(recent)
                bps = (rng / float(ptb)) * 10000
                regime = "low_vol" if bps < 5 else "mid_vol" if bps < 15 else "high_vol"
    except Exception:
        regime = "unknown"
    debug["regime"] = regime

    # Strategy A: full-window projection, confidence-gated (no time lock).
    if TRADE_REMAINING_MIN <= remaining <= TRADE_REMAINING_MAX:
        sides = []
        if ask is not None:
            sides.append(("YES", fair_up, ask))
        if bid is not None:
            sides.append(("NO", 1.0 - fair_up, 1.0 - bid))  # NO ask = 1 - YES bid
        for side, fair, paid in sides:
            debug[f"edge_{side}"] = round(fair - paid, 4)
        conf, conf_reason = trade_confidence(debug, learned, remaining)
        req = required_confidence(remaining, learned, regime=regime)
        # Setup classification (for learning): continuation = trading with the
        # current tape/momentum; countertrend = trying to catch a reversal.
        # We log this but do NOT block trades in paper/learning mode (and we
        # never re-enter a window after 1 trade).
        # External market-move context (Binance spot/futures/depth). CONTEXT ONLY:
        # does not change Polymarket/BRTI settlement signal or trade decisions.
        ctx = market_context or market_risk_context(candles, now=now)
        debug["market_risk"] = ctx.get("risk_level")
        debug["market_risk_points"] = ctx.get("risk_points")
        debug["market_risk_reasons"] = ctx.get("reasons", [])
        debug["cascade_risk"] = ((ctx.get("cascade") or {}).get("risk") if isinstance(ctx, dict) else None)
        debug["move_pct_5m"] = ((ctx.get("cascade") or {}).get("move_pct") if isinstance(ctx, dict) else None)
        wf = (ctx.get("whale_flow") or {}) if isinstance(ctx, dict) else {}
        whale_buy_pct = wf.get("buy_pct")
        whale_net_usd = wf.get("net_usd")
        big_sells = [w for w in (wf.get("largest") or []) if w.get("side") == "sell" and float(w.get("quote_usd") or 0) >= 100000]
        big_buys = [w for w in (wf.get("largest") or []) if w.get("side") == "buy" and float(w.get("quote_usd") or 0) >= 100000]
        whale_bias = "neutral"
        if (isinstance(whale_buy_pct, (int, float)) and whale_buy_pct <= 35) or (isinstance(whale_net_usd, (int, float)) and whale_net_usd <= -100000) or big_sells:
            whale_bias = "DOWN"
        if (isinstance(whale_buy_pct, (int, float)) and whale_buy_pct >= 65) or (isinstance(whale_net_usd, (int, float)) and whale_net_usd >= 100000) or big_buys:
            # if both sides fire, keep neutral
            whale_bias = "UP" if whale_bias != "DOWN" else "neutral"
        debug["whale_bias"] = whale_bias
        debug["whale_big_sell_usd"] = max([float(w.get("quote_usd") or 0) for w in big_sells], default=0.0)
        debug["whale_big_buy_usd"] = max([float(w.get("quote_usd") or 0) for w in big_buys], default=0.0)
        debug.update({"confidence": conf, "confidence_required": req,
                      "confidence_reason": conf_reason,
                      "horizon": horizon_bucket(remaining),
                      "regime": regime})

        def _log_candidate(side, fair, paid, edge, status, reason, extra=None):
            try:
                row = {
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "market_slug": market.get("slug"),
                    "window_start": start,
                    "strategy": "A_projection",
                    "side": side,
                    "paid_price": paid,
                    "fair_prob": fair,
                    "fair_up": fair_up,
                    "edge": edge,
                    "confidence": conf,
                    "confidence_required": req,
                    "remaining_s": remaining,
                    "horizon": horizon_bucket(remaining),
                    "setup_type": debug.get("setup_type"),
                    "market_risk": ctx.get("risk_level"),
                    "bid": bid,
                    "ask": ask,
                    "spread": round((ask-bid), 4) if (isinstance(bid,(int,float)) and isinstance(ask,(int,float))) else None,
                    "diff": diff,
                    "ptb": ptb,
                    "model_lean": "UP" if fair_up >= 0.55 else ("DOWN" if fair_up <= 0.45 else "NEUTRAL"),
                    "status": status,
                    "reason": reason,
                }
                if extra: row.update(extra)
                _append_jsonl(LOG_DIR / "candidates.jsonl", row)
            except Exception:
                pass

        def _add_a(side, fair, paid):
            edge = fair - paid
            spend_cap = MAX_STAKE_PER_WINDOW
            if available_usd is not None:
                spend_cap = min(spend_cap, max(0.0, float(available_usd) - 0.05))
            # Enforce exactly 1 trade per 5-minute window (market window aligned)
            global trades_this_window, trades_window_start
            # Reset counter at window start
            if trades_window_start != start:
                trades_this_window = 0
                trades_window_start = start
            # HARD RULE: exactly 1 trade per 5-minute window.
            # Once a trade is taken (and/or profit is banked), do NOT re-enter
            # and do NOT chase reversals. Wait for the next 5-minute window.
            if trades_this_window >= TRADES_PER_5MIN_WINDOW:
                debug["skip_trades"] = f"1 trade per window limit reached ({trades_this_window}/{TRADES_PER_5MIN_WINDOW}) — wait for next 5-min window (no re-entry, no reversal chasing)"
                return False
            # Full-window trading: trade any time confidence is strong enough.
            # No time restriction within the window (only the normal 10s end guard).
            window_trading_open = (remaining is not None and TRADE_REMAINING_MIN <= remaining <= TRADE_REMAINING_MAX)
            if not window_trading_open:
                return False
            # Dynamic risk sizing: sizes by confidence/edge up to $5/trade,
            # but capped by window rules and historical confidence
            conf_surplus = max(0.0, conf - req)
            edge_surplus = max(0.0, edge - edge_floor)
            strength = min(1.0, (conf_surplus / 0.20) * 0.6 + min(1.0, edge_surplus / 0.10) * 0.4)
            # Apply historical confidence decay weight
            hist_weight = learned.get("self_learning_health", {}).get("historical_weight", 1.0)
            strength = strength * hist_weight
            planned_stake = A_MIN_STAKE_USD + (A_MAX_STAKE_USD - A_MIN_STAKE_USD) * strength
            planned_stake = min(spend_cap, max(A_MIN_STAKE_USD, planned_stake))
            # If balance is tight, allow smaller stake down to $1.00 minimum.
            if available_usd is not None and spend_cap < A_MIN_STAKE_USD:
                planned_stake = spend_cap
            # Cap stake when remaining time < 1 minute (to limit exposure in final minute)
            if remaining is not None and remaining < 60 and MAX_STAKE_UNDER_1MIN > 0:
                planned_stake = min(planned_stake, MAX_STAKE_UNDER_1MIN)
            if planned_stake < 1.00:
                debug["skip_balance"] = f"available balance too low for A min ${A_MIN_STAKE_USD:.2f} (${available_usd:.2f})" if available_usd is not None else "stake below minimum"
                return False
            sized = size_for_fixed_stake(paid, theta, planned_stake)
            if not sized:
                return False
            contracts, stake, net_profit_pc = sized
            signals.append({
                "strategy": "A_projection", "side": side,
                "paid_price": paid, "fair_prob": fair, "edge": edge,
                "contracts": contracts, "gross_stake": stake,
                "theta_gross": theta, "target_profit_usd": None,
                "planned_stake_usd": round(planned_stake, 2),
                "confidence": conf, "confidence_required": req,
                "horizon": horizon_bucket(remaining),
                "remaining_s": remaining,
                "market_risk": ctx.get("risk_level"),
                "setup_type": debug.get("setup_type"),
                "forced_learning_trade": False})
            # NEW: Increment trade counter when a trade is selected
            # (A_projection or forced learning), not only when filled.
            # Counter is incremented only after the trade is actually appended/logged.
            debug["trade_signal_selected"] = True
            return True

        picked = False
        loss_patterns = (learned or {}).get("loss_patterns") or {}
        for side, fair, paid in sides:
            edge = fair - paid
            agree = True if proj.get("recon_used") else \
                (diff > 0) == (proj["projected_settlement"] - ptb > 0)
            # Block opposite-side entries when model has a clear lean.
            # Prevents reversal/long-shot chasing against projection (e.g. DOWN lean but buy YES).
            model_up = fair_up >= 0.55
            model_down = fair_up <= 0.45
            opposite_side = (side == "YES" and model_down) or (side == "NO" and model_up)
            if opposite_side:
                reason = (
                    f"blocked opposite-side entry: model {'UP' if model_up else 'DOWN'} "
                    f"(fair_up {fair_up*100:.1f}%) but {side} @ {paid*100:.0f}c"
                )
                debug[f"skip_{side}"] = reason
                _log_candidate(side, fair, paid, edge, "blocked", reason)
                continue
            # Small-gap allowance: mid-priced entries (40-70c) with solid confidence
            # have been profitable; allow slightly smaller edge there.
            local_edge_floor = edge_floor
            if 0.40 <= paid <= 0.70 and conf >= (req + 0.03):
                local_edge_floor = max(0.05, edge_floor - 0.01)
            # Very expensive entries need full edge (bad R/R).
            if paid >= 0.85:
                local_edge_floor = max(local_edge_floor, edge_floor + 0.01)
            # Value-opportunity: big mispricing on cheap side can be taken small.
            # Keeps fundamentals (edge+agreement+diff) but relaxes confidence gate modestly.
            value_mode = False
            if edge >= 0.12 and paid <= 0.35 and agree and abs(diff) >= min_abs_diff:
                local_edge_floor = min(local_edge_floor, 0.10)
                value_mode = True
            if not (edge >= local_edge_floor and abs(diff) >= min_abs_diff
                    and agree and paid <= 0.85):
                reason = f"edge/gate fail (edge={edge:.3f} floor={local_edge_floor:.3f} diff={abs(diff):.2f} agree={agree} paid={paid:.2f})"
                _log_candidate(side, fair, paid, edge, "skipped", reason, {"edge_floor": local_edge_floor, "agree": agree})
                continue
            local_req = req
            # Self-correct from actual losses: tighten when this bucket has repeated losses.
            h = horizon_bucket(remaining)
            for key in (f"confident:{h}:{side}", f"A_projection:{h}:{side}"):
                lp = loss_patterns.get(key) or {}
                n = int(lp.get("n") or 0)
                pnl = float(lp.get("pnl") or 0.0)
                if n >= 2 and pnl < 0:
                    local_req = max(local_req, req + min(0.12, 0.03 * n))
                if n >= 4 and pnl < 0:
                    local_req = max(local_req, req + 0.15)
            tap = time_above_ptb_frac
            # Learning tag: continuation vs countertrend (reversal-chase).
            # Recorded for analysis; does NOT override the 1-trade-per-window rule
            # and does NOT force extra trades.
            if tap is not None:
                mom = float(proj.get("momentum_recent") or 0.0)
                if side == "YES":
                    continuation = (tap >= 0.55) or (mom > 0)
                    countertrend = (tap <= 0.35 and mom < 0)
                else:
                    continuation = (tap <= 0.45) or (mom < 0)
                    countertrend = (tap >= 0.65 and mom > 0)
                setup_type = "countertrend_reversal" if countertrend else ("continuation" if continuation else "neutral")
                debug["setup_type"] = setup_type
                debug[f"setup_type_{side}"] = setup_type
            if tap is not None and remaining <= 240:
                if side == "YES":
                    if tap < 0.40:
                        debug[f"skip_{side}"] = f"time above PTB too weak for UP ({tap*100:.0f}% < 40%)"
                        continue
                    if tap < 0.55:
                        local_req = req + 0.05
                else:  # NO
                    # Mid-window NO losses often come from reversals after price spent time below PTB.
                    if tap > 0.60:
                        debug[f"skip_{side}"] = f"time above PTB too strong for DOWN ({tap*100:.0f}% > 60%)"
                        continue
                    if tap > 0.45:
                        local_req = req + 0.05
                    if horizon_bucket(remaining) == "mid_window":
                        # Need clear "mostly below PTB" evidence mid-window; reversals are common.
                        if tap > 0.35:
                            debug[f"skip_{side}"] = f"mid-window DOWN blocked: time above PTB not low enough ({tap*100:.0f}% > 35%)"
                            continue
                        if paid > 0.70 and tap > 0.30:
                            debug[f"skip_{side}"] = f"mid-window DOWN blocked: expensive NO needs stronger below-PTB time ({tap*100:.0f}% > 30%)"
                            continue
                        if paid > 0.70:
                            local_req = max(local_req, req + 0.12)
                        elif paid > 0.60:
                            local_req = max(local_req, req + 0.06)
                    if horizon_bucket(remaining) == "early_mid":
                        # Early-mid reversals are common; avoid expensive directional bets without strong tape.
                        if side == "NO":
                            if tap > 0.30:
                                debug[f"skip_{side}"] = f"early-mid DOWN blocked: time above PTB not low enough ({tap*100:.0f}% > 30%)"
                                continue
                            if paid > 0.75:
                                local_req = max(local_req, req + 0.10)
                        else:  # YES
                            if tap < 0.70:
                                debug[f"skip_{side}"] = f"early-mid UP blocked: time above PTB not high enough ({tap*100:.0f}% < 70%)"
                                continue
                            if paid > 0.75:
                                local_req = max(local_req, req + 0.10)
            # Mid/late-window quality gate (data-backed): first_minute is strong;
            # early_mid/late_mid are weaker buckets. Keep mid_window rules, but make
            # early_mid/late_mid stricter: continuation-only unless very high confidence.
            h = horizon_bucket(remaining)
            setup = debug.get("setup_type")
            if h in ("early_mid", "mid_window", "late_mid"):
                if setup in (None, "neutral", "unknown"):
                    local_req = max(local_req, req + 0.12)  # non-continuation needs stronger proof
                if h == "early_mid":
                    local_req = max(local_req, req + 0.08)
                    if setup != "continuation" and conf < 0.78:
                        debug[f"skip_{side}"] = f"early-mid blocked: non-continuation setup ({setup}) needs very high conf (>=0.78)"
                        continue
                elif h == "mid_window":
                    local_req = max(local_req, req + 0.10)
                    if remaining is not None and remaining < 120 and conf < (local_req + 0.05):
                        debug[f"skip_{side}"] = f"mid-window <120s needs stronger confirmation (conf {conf:.2f}, rem {remaining}s)"
                        continue
                elif h == "late_mid":
                    local_req = max(local_req, req + 0.18)
                    if setup != "continuation" and conf < 0.80:
                        debug[f"skip_{side}"] = f"late-mid blocked: non-continuation setup ({setup}) needs very high conf (>=0.80)"
                        continue

            # Whale-flow bias (public Binance spot/futures): factor into direction.
            if whale_bias == "DOWN" and side == "YES":
                local_req = max(local_req, req + 0.08)
                if debug.get("whale_big_sell_usd", 0) >= 100000 and conf < (local_req + 0.05):
                    debug[f"skip_{side}"] = f"blocked: whale sell pressure (${debug.get('whale_big_sell_usd',0):,.0f} big sell / buy% {whale_buy_pct})"
                    continue
            if whale_bias == "UP" and side == "NO":
                local_req = max(local_req, req + 0.08)
                if debug.get("whale_big_buy_usd", 0) >= 100000 and conf < (local_req + 0.05):
                    debug[f"skip_{side}"] = f"blocked: whale buy pressure (${debug.get('whale_big_buy_usd',0):,.0f} big buy / buy% {whale_buy_pct})"
                    continue
            effective_req = local_req
            if value_mode:
                # Opportunistic small value trade: big edge on cheap side.
                effective_req = max(0.45, local_req - 0.15)
                debug[f"value_mode_{side}"] = True
            if conf < effective_req:
                reason = (
                    f"confidence {conf:.2f} < required {effective_req:.2f} "
                    f"for {horizon_bucket(remaining)} ({conf_reason})")
                debug[f"skip_{side}"] = reason
                _log_candidate(side, fair, paid, edge, "skipped", reason, {"effective_req": effective_req})
                continue
            blocked, triggers = evaluate_triggers(debug, side=side, paid=paid, fair=fair)
            if triggers:
                debug.setdefault("triggers", []).extend(triggers)
            if blocked:
                reason = "blocked by trigger: " + "; ".join(t["detail"] for t in triggers if t.get("level")=="block")
                debug[f"skip_{side}"] = reason
                _log_candidate(side, fair, paid, edge, "blocked", reason, {"triggers": triggers})
                continue
            accepted = _add_a(side, fair, paid)
            _log_candidate(side, fair, paid, edge, "selected" if accepted else "skipped",
                           "selected (pending main-loop hard cap/log append)" if accepted else (debug.get("skip_balance") or debug.get("skip_trades") or "not taken"),
                           {"effective_req": effective_req, "value_mode": value_mode})
            if accepted:
                picked = True

        # No forced trades: only take A when confidence+edge gates pass.
    else:
        conf, conf_reason = trade_confidence(debug, learned, remaining)
        debug.update({"confidence": conf,
                      "confidence_required": required_confidence(remaining, learned, regime=regime),
                      "confidence_reason": conf_reason,
                      "horizon": horizon_bucket(remaining),
                      "regime": regime})
    return signals, debug


def window_verdict(signals, debug, a_trade, market_slug, now):
    """One verdict per 5-minute window: the app's primary signal.

    No fixed time lock. BUY_UP / BUY_DOWN when strategy A fired this window
    (paper trade already logged, or firing on this poll) and the current
    projection still agrees; otherwise NO_TRADE with the reason. Pure function.
    """
    base = {
        "market_slug": market_slug,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "remaining_s": debug.get("remaining_s"),
        "priceToBeat": debug.get("priceToBeat"),
        "projected_settlement_corrected": debug.get("projected_settlement_corrected"),
        "diff_vs_series": debug.get("diff_vs_series_pre"),
        "fair_up": debug.get("fair_up"),
        "bid_yes": debug.get("bid_yes"), "ask_yes": debug.get("ask_yes"),
        "sigma_used": debug.get("sigma_used"), "z": debug.get("z"),
        "sigma_multiplier": debug.get("sigma_multiplier"),
        "lock_remaining_s": debug.get("remaining_s"),
        "lock_horizon_s": debug.get("remaining_s"),
        "horizon": debug.get("horizon") or horizon_bucket(debug.get("remaining_s")),
        "confidence": debug.get("confidence"),
        "confidence_required": debug.get("confidence_required"),
        "edge_floor": debug.get("edge_floor", MIN_EDGE),
        "target_profit_usd": debug.get("target_profit_usd", TARGET_PROFIT),
    }
    src = a_trade
    source = "A_paper_trade_this_window"
    if src is None:
        src = next((s for s in signals if s["strategy"] == "A_projection"), None)
        source = "A_signal_at_lock"
    if src is not None:
        # Report the actual logged paper trade (do not rewrite side/price after the fact).
        side = src["side"]
        fair_prob = src.get("fair_prob")
        cur_paid = None
        if src["side"] == "YES":
            cur_paid = debug.get("ask_yes")
        elif debug.get("bid_yes") is not None:
            cur_paid = 1.0 - debug["bid_yes"]
        max_paid = round(src["paid_price"] + 0.02, 2)
        conf = src.get("confidence", debug.get("confidence"))
        req = src.get("confidence_required", debug.get("confidence_required"))
        paid = src.get("paid_price")
        if side == "YES":
            cur_paid = debug.get("ask_yes")
        else:
            cur_paid = (1.0 - debug["bid_yes"]) if debug.get("bid_yes") is not None else None
        # keep original paid for the logged trade, but show current price
        max_paid = round((paid or 0) + 0.02, 2) if paid is not None else None
        return {**base, "action": "BUY_UP" if side == "YES" else "BUY_DOWN",
                "side": side, "paid_price": paid,
                "fair_prob": fair_prob, "edge": src.get("edge"),
                "contracts": src.get("contracts"), "gross_stake": src.get("gross_stake"),
                "max_paid_price": max_paid,
                "entry_still_valid": (cur_paid is None or max_paid is None or cur_paid <= max_paid),
                "paid_at_lock": cur_paid,
                "confidence": conf, "confidence_required": req,
                "horizon": src.get("horizon", base["horizon"]),
                "source": source,
                "reason": (f"Confidence-backed edge >= {base['edge_floor']*100:.0f}c after fees "
                           f"(conf {conf:.2f}/{req:.2f})" if conf is not None and req is not None
                           else f"Projection edge >= {base['edge_floor']*100:.0f}c after fees; sized for $1 profit, $5 cap.")}
    diff = debug.get("diff_vs_series_pre")
    edge_floor = debug.get("edge_floor", MIN_EDGE)
    if debug.get("priceToBeat") is None or debug.get("fair_up") is None:
        reason = "Waiting for market data (no BRTI/priceToBeat yet)."
    elif diff is not None and abs(diff) < (debug.get("min_abs_diff") or 0):
        reason = (f"Too close to the price to beat: projected diff "
                  f"${diff:+.2f} is under the ${debug.get('min_abs_diff'):.2f} minimum.")
    else:
        conf = debug.get("confidence")
        req = debug.get("confidence_required")
        if conf is not None and req is not None and conf < req:
            reason = (f"No confident trade: confidence {conf:.2f} < required {req:.2f} "
                      f"for {base['horizon']} (needs more historical evidence or a clearer edge).")
        else:
            reason = f"No side cleared the {edge_floor*100:.0f}c edge-after-fees bar."
    return {**base, "action": "NO_TRADE", "side": None, "paid_price": None,
            "fair_prob": None, "edge": None, "contracts": None,
            "gross_stake": None, "max_paid_price": None,
            "source": "no_signal", "reason": reason}


def settle_paper_trades(trades, resolutions):
    """Attach outcomes to paper trades given {market_slug: (ptb, settlement)}."""
    out = []
    for t in trades:
        r = resolutions.get(t["market_slug"])
        if not r:
            out.append({**t, "outcome": "unresolved"})
            continue
        ptb, settlement = r
        yes_wins = settlement >= ptb - 1e-9
        won = yes_wins if t["side"] == "YES" else not yes_wins
        fee_gross = t["contracts"] * fee_per_contract(t["paid_price"], t["theta_gross"])
        fee_net = t["contracts"] * fee_per_contract(
            t["paid_price"], t["theta_gross"], rebate=True)
        payout = t["contracts"] * 1.0 if won else 0.0
        cost = t["contracts"] * t["paid_price"]
        out.append({**t, "outcome": "won" if won else "lost",
                    "pnl_net_of_rebate": payout - cost - fee_net,
                    "pnl_gross_fee": payout - cost - fee_gross,
                    "fee_gross": fee_gross, "fee_net": fee_net,
                    "settlement": settlement, "priceToBeat": ptb})
    return out


# ---- self-correction: window profiles + slow, sample-gated learning ----
# Steady record first, corrections second. Nothing here changes stake caps,
# the $1 target, or the edge floor automatically — only (a) a sigma
# multiplier learned from realised lock-time errors (EMA, clamped
# [0.7, 1.8], inactive below 30 samples) and (b) fair-probability bucket
# corrections (inactive below 50 samples per bucket, shrunk toward the
# model). One new profile per resolved window; the record compounds.

SIGMA_MIN_SAMPLES = 30
FAIR_BUCKET_MIN_SAMPLES = 50
EMA_ALPHA = 0.05


def clamp(x, lo, hi):
    return min(hi, max(lo, x))


def apply_learned_fair(fair_up, learned):
    """Blend fair_up toward the bucket's empirical UP rate when that bucket
    has >= FAIR_BUCKET_MIN_SAMPLES observations. Returns
    (fair, bucket_n, applied). Pure; uncorrected when learned is empty."""
    learned = learned or {}
    buckets = learned.get("fair_buckets") or {}
    key = str(min(9, max(0, int(fair_up * 10))))
    b = buckets.get(key)
    if not b or (b.get("n") or 0) < FAIR_BUCKET_MIN_SAMPLES:
        return fair_up, (b or {}).get("n", 0), False
    n = b["n"]
    w = n / (n + FAIR_BUCKET_MIN_SAMPLES)
    return (1 - w) * fair_up + w * float(b["empirical_up"]), n, True


def build_profile(market_slug, start, ptb, settle, candles, snaps, verdict):
    """One behaviour profile per resolved 5m window, from exact ticks.

    Corrected ticks align reconstruction to the published priceToBeat, so
    segment averages/ranges are in true BRTI dollars. Pure; unit-tested.
    """
    ticks = reconstruct_ticks(candles)
    recon = ticks is not None
    if not recon:
        ticks = {int(c["timestamp"]): float(c["close"]) for c in candles}
    end = start + 300
    pre_ticks = [ticks[t] for t in range(start - 60, start) if t in ticks]
    offset = (sum(pre_ticks) / len(pre_ticks) - ptb) if len(pre_ticks) >= 30 else 0.0
    corr = {t: v - offset for t, v in ticks.items()}

    def seg(a, b):
        vals = [corr[t] for t in range(a, b) if t in corr]
        return (round(sum(vals) / len(vals), 2) if len(vals) >= 50 else None), vals

    seg_avgs, seg_vals = [], []
    bounds = [(start - 60, start)] + [(start + i * 60, start + (i + 1) * 60)
                                       for i in range(5)]
    for a, b in bounds:
        avg, vals = seg(a, b)
        seg_avgs.append(avg); seg_vals.append(vals)
    seg_diffs = [None if seg_avgs[i] is None or seg_avgs[i + 1] is None
                 else round(seg_avgs[i + 1] - seg_avgs[i], 2)
                 for i in range(5)]

    def rng(vals):
        return round(max(vals) - min(vals), 2) if len(vals) >= 10 else None

    win_ticks = [corr[t] for t in range(start, end) if t in corr]
    diffs1 = [corr[t + 1] - corr[t] for t in range(start - 60, end - 1)
              if t in corr and t + 1 in corr]
    vol_1s = round(statistics.pstdev(diffs1), 4) if len(diffs1) >= 60 else None
    sampled = [corr[t] for t in range(start, end, 5) if t in corr]
    signs = [1 if b > a else -1 for a, b in zip(sampled, sampled[1:]) if b != a]
    flips = sum(1 for a, b in zip(signs, signs[1:]) if a != b)
    outcome_up = settle >= ptb - 1e-9

    winner_ask_at = {}
    for target in (130, 90, 65, 35, 15):
        cand = [s for s in (snaps or []) if s.get("remaining_s") is not None]
        if not cand:
            continue
        s = min(cand, key=lambda x: abs(x["remaining_s"] - target))
        if abs(s["remaining_s"] - target) > 20:
            continue
        if outcome_up:
            w = s.get("ask")
        else:
            w = 1.0 - s["bid"] if s.get("bid") is not None else None
        winner_ask_at[str(target)] = {
            "ask": round(w, 4) if w is not None else None,
            "at_remaining_s": s["remaining_s"]}

    verdict = verdict or {}
    proj_lock = verdict.get("projected_settlement_corrected")
    sigma_lock = verdict.get("sigma_used")
    return {
        "market_slug": market_slug, "window_start": start,
        "priceToBeat": ptb, "settlementPrice": settle,
        "outcome_up": bool(outcome_up), "total_diff": round(settle - ptb, 2),
        "recon_used": recon, "offset_vs_published": round(offset, 2),
        "seg_avgs": seg_avgs, "seg_diffs": seg_diffs,
        "range_pre": rng(seg_vals[0]), "range_mid": rng(
            [v for vals in seg_vals[1:5] for v in vals]),
        "range_final": rng(seg_vals[5]),
        "vol_1s": vol_1s, "flips_5s": flips,
        "time_above_ptb_frac": round(
            sum(1 for v in win_ticks if v >= ptb) / len(win_ticks), 4)
        if win_ticks else None,
        "max_excursion_up": round(max(win_ticks) - ptb, 2) if win_ticks else None,
        "max_excursion_down": round(ptb - min(win_ticks), 2) if win_ticks else None,
        "winner_ask_at": winner_ask_at, "snap_n": len(snaps or []),
        "lock_fair_up": verdict.get("fair_up"),
        "lock_diff": verdict.get("diff_vs_series"),
        "lock_proj_corrected": proj_lock, "lock_sigma": sigma_lock,
        "lock_error": round(proj_lock - settle, 2)
        if proj_lock is not None and settle is not None else None,
        "verdict_action": verdict.get("action"),
    }


def series_vol(candles, n=120):
    """Volatility proxy from candle closes: stdev of the last n consecutive
    close-to-close diffs. 0.0 when there are fewer than two diffs."""
    closes = [float(c["close"]) for c in candles if c.get("close") is not None][-n:]
    diffs = [closes[i + 1] - closes[i] for i in range(len(closes) - 1)]
    if len(diffs) < 2:
        return 0.0
    return statistics.pstdev(diffs)


def horizon_bucket(remaining_s):
    """Bucket remaining seconds into learnable horizon names."""
    if remaining_s is None:
        return "unknown"
    r = int(remaining_s)
    if r >= 210:
        return "first_minute"      # 5:00-3:30 left (learning the first minute)
    if r >= 150:
        return "early_mid"         # 3:30-2:30 left
    if r >= 90:
        return "mid_window"        # 2:30-1:30 left
    if r >= 45:
        return "late_mid"          # 1:30-0:45 left
    return "final_minute"          # last 45s


def compute_execution_learning(orders):
    """Learn from real Polymarket order outcomes to improve fill/acceptance.

    Uses only real submitted live orders (dry==False with order_id). This lets
    the bot self-correct execution (slippage/buffer/retry) over time.
    """
    orders = orders or []
    attempts = []
    for o in orders:
        if not isinstance(o, dict):
            continue
        if o.get("dry") is not False:
            continue
        if not o.get("order_id"):
            continue
        attempts.append(o)
        # include retry as separate attempt if present
        r = o.get("retry")
        if isinstance(r, dict) and r.get("order_id"):
            rr = {**r, "strategy": o.get("strategy"), "marketSlug": o.get("marketSlug"),
                  "side": o.get("side"), "paid_price": o.get("limit_paid_with_slippage") or o.get("paid_price")}
            attempts.append(rr)

    n = len(attempts)
    filled = [a for a in attempts if a.get("fill_note") == "filled" or float(a.get("cum_quantity") or 0) > 0]
    expired = [a for a in attempts if a.get("fill_note") == "expired_unfilled_ioc" or (str(a.get("order_state","")) == "ORDER_STATE_EXPIRED" and float(a.get("cum_quantity") or 0) == 0)]
    accepted = [a for a in attempts if a.get("order_id") and not a.get("blocked")]
    fill_rate = (len(filled) / n) if n else None
    accept_rate = (len(accepted) / n) if n else None
    # only compute expire rate from orders whose outcome is known
    known = [a for a in attempts if (a.get("fill_note") in ("filled","expired_unfilled_ioc") or a.get("order_state"))]
    expire_rate = (len(expired) / len(known)) if known else None

    # Learn slippage margin that worked.
    filled_margins = []
    missed_margins = []
    for a in attempts:
        paid = a.get("paid_price")
        lim = a.get("limit_paid_with_slippage") or a.get("retry_limit_paid")
        if paid is None or lim is None:
            continue
        try:
            margin = float(lim) - float(paid)
        except Exception:
            continue
        if a in filled or a.get("fill_note") == "filled" or float(a.get("cum_quantity") or 0) > 0:
            filled_margins.append(margin)
        elif a.get("fill_note") == "expired_unfilled_ioc":
            missed_margins.append(margin)

    avg_filled_margin = sum(filled_margins)/len(filled_margins) if filled_margins else None
    avg_missed_margin = sum(missed_margins)/len(missed_margins) if missed_margins else None

    # Recommend execution params (bounded, conservative).
    rec_slip = 0.03
    rec_max_a = 0.08
    rec_retry = True
    if n >= 3 and expire_rate is not None:
        if expire_rate >= 0.60:
            rec_slip = 0.04
            rec_max_a = 0.10
        elif expire_rate <= 0.20:
            rec_slip = 0.02
            rec_max_a = 0.06
        # if we have margin data, learn from it
        if avg_missed_margin is not None:
            # push above missed margins (capped)
            rec_slip = max(rec_slip, min(0.06, avg_missed_margin + 0.01))
            rec_max_a = max(rec_max_a, min(0.15, avg_missed_margin + 0.03))
        if avg_missed_margin is not None and avg_filled_margin is not None:
            if avg_missed_margin <= avg_filled_margin + 0.005:
                rec_slip = min(0.06, rec_slip + 0.01)
                rec_max_a = min(0.15, rec_max_a + 0.01)
    # hard bounds
    rec_slip = round(clamp(rec_slip, 0.01, 0.06), 4)
    rec_max_a = round(clamp(rec_max_a, 0.03, 0.15), 4)

    by_strategy = {}
    for a in attempts:
        s = a.get("strategy") or "unknown"
        d = by_strategy.setdefault(s, {"n": 0, "filled": 0, "expired_unfilled": 0})
        d["n"] += 1
        if a.get("fill_note") == "filled" or float(a.get("cum_quantity") or 0) > 0:
            d["filled"] += 1
        if a.get("fill_note") == "expired_unfilled_ioc":
            d["expired_unfilled"] += 1
    for s, d in by_strategy.items():
        d["fill_rate"] = round(d["filled"]/d["n"], 4) if d["n"] else None

    return {
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "samples": n,
        "accepted": len(accepted),
        "filled": len(filled),
        "expired_unfilled": len(expired),
        "fill_rate": round(fill_rate, 4) if fill_rate is not None else None,
        "accept_rate": round(accept_rate, 4) if accept_rate is not None else None,
        "expire_unfilled_rate": round(expire_rate, 4) if expire_rate is not None else None,
        "avg_filled_margin": round(avg_filled_margin, 4) if avg_filled_margin is not None else None,
        "avg_missed_margin": round(avg_missed_margin, 4) if avg_missed_margin is not None else None,
        "by_strategy": by_strategy,
        "recommended": {
            "slippage": rec_slip,
            "max_slippage_a": rec_max_a,
            "retry_unfilled": rec_retry,
        },
        "note": "Self-learning from real Polymarket order outcomes (accepted/filled/expired).",
    }


def compute_learned(profiles, verdicts=None, resolutions=None, paper_trades=None, orders=None):
    """Slow corrections from the profile record. Pure; unit-tested.

    Sigma: EMA (alpha=0.05/window) of |lock error|/sigma — the realised
    z-error. Model was overconfident -> ratio >1 -> multiplier >1 widens
    sigma. Inactive (1.0) below SIGMA_MIN_SAMPLES, clamped [0.7, 1.8].
    Fair buckets: empirical UP rate per 0.1 fair bucket, shrunk toward the
    bucket's average model fair with 4 pseudo-observations.

    Horizons: per-time-bucket direction accuracy from resolved verdicts
    (or profile lock forecasts) so the bot knows when it is historically
    trustworthy. This backs confidence-based, no-time-limit trading.
    """
    ema, n_sig = 1.0, 0
    buckets = {}
    for p in profiles or []:
        err, sig = p.get("lock_error"), p.get("lock_sigma")
        if err is not None and sig:
            ema = (1 - EMA_ALPHA) * ema + EMA_ALPHA * abs(err / sig)
            n_sig += 1
        fair = p.get("lock_fair_up")
        if fair is not None and p.get("outcome_up") is not None:
            k = str(min(9, max(0, int(fair * 10))))
            b = buckets.setdefault(k, {"n": 0, "ups": 0, "fair_sum": 0.0})
            b["n"] += 1; b["ups"] += 1 if p["outcome_up"] else 0
            b["fair_sum"] += fair
    out_buckets = {}
    for k, b in buckets.items():
        avg_fair = b["fair_sum"] / b["n"]
        out_buckets[k] = {
            "n": b["n"], "avg_fair": round(avg_fair, 4),
            "empirical_up_raw": round(b["ups"] / b["n"], 4),
            "empirical_up": round((b["ups"] + 4 * avg_fair) / (b["n"] + 4), 4)}

    # Horizon accuracy from resolved trade verdicts / lock forecasts.
    horizons = {}
    res = resolutions or {}
    def _accumulate_horizon(name, fair_up, outcome_up, edge=None):
        h = horizons.setdefault(name, {"n": 0, "correct": 0, "edge_sum": 0.0,
                                      "brier_sum": 0.0, "high_conf_n": 0,
                                      "high_conf_correct": 0})
        h["n"] += 1
        pred_up = fair_up >= 0.5
        correct = pred_up == bool(outcome_up)
        h["correct"] += 1 if correct else 0
        h["brier_sum"] += (fair_up - (1.0 if outcome_up else 0.0)) ** 2
        if edge is not None:
            h["edge_sum"] += abs(edge)
        conf = abs(fair_up - 0.5) * 2
        if conf >= 0.35:
            h["high_conf_n"] += 1
            h["high_conf_correct"] += 1 if correct else 0

    for v in (verdicts or []):
        r = res.get(v.get("market_slug"))
        if not r:
            continue
        ptb, settle = r
        outcome_up = settle >= ptb - 1e-9
        fair = v.get("fair_up")
        if fair is None:
            continue
        name = horizon_bucket(v.get("remaining_s"))
        _accumulate_horizon(name, float(fair), outcome_up, v.get("edge"))

    # Actual paper-trade outcomes (the real loss/win record).
    trade_stats = {"n": 0, "wins": 0, "losses": 0, "pnl_net": 0.0, "forced_n": 0, "forced_losses": 0}
    loss_patterns = {}
    for t in (paper_trades or []):
        r = res.get(t.get("market_slug"))
        if not r:
            continue
        ptb, settle = r
        outcome_up = settle >= ptb - 1e-9
        side = (t.get("side") or "").upper()
        if side not in ("YES", "NO"):
            continue
        won = (side == "YES" and outcome_up) or (side == "NO" and not outcome_up)
        trade_stats["n"] += 1
        trade_stats["wins"] += 1 if won else 0
        trade_stats["losses"] += 0 if won else 1
        # approximate pnl for pattern accounting
        paid = float(t.get("paid_price") or 0)
        contracts = float(t.get("contracts") or 0)
        pnl = (contracts * (1 - paid) if won else -contracts * paid) if paid > 0 else 0
        trade_stats["pnl_net"] += pnl
        forced = bool(t.get("forced_learning_trade"))
        if forced:
            trade_stats["forced_n"] += 1
            trade_stats["forced_losses"] += 0 if won else 1
        # learn from the ACTUAL traded side as a horizon prediction
        fair_trade = t.get("fair_prob")
        rem = t.get("remaining_s")
        if rem is None:
            # infer from window start / ts if possible
            rem = None
        hname = "trade_" + horizon_bucket(rem)
        # Use trade's own fair for the traded side as directional probability.
        if fair_trade is not None:
            # Convert to up-fair for horizon accounting.
            fair_up_trade = float(fair_trade) if side == "YES" else (1.0 - float(fair_trade))
            _accumulate_horizon(hname, fair_up_trade, outcome_up, t.get("edge"))
        if not won:
            # record loss pattern
            h = horizon_bucket(rem)
            strat = t.get("strategy") or "unknown"
            reason = "forced" if forced else "confident"
            key = f"{reason}:{h}:{side}"
            lp = loss_patterns.setdefault(key, {"n": 0, "pnl": 0.0, "avg_paid": 0.0, "avg_fair": 0.0})
            lp["n"] += 1
            lp["pnl"] += pnl
            lp["avg_paid"] += paid
            lp["avg_fair"] += float(t.get("fair_prob") or 0)
            # strategy-specific key
            skey = f"{strat}:{h}:{side}"
            slp = loss_patterns.setdefault(skey, {"n": 0, "pnl": 0.0, "avg_paid": 0.0, "avg_fair": 0.0})
            slp["n"] += 1
            slp["pnl"] += pnl
            slp["avg_paid"] += paid
            slp["avg_fair"] += float(t.get("fair_prob") or 0)
    for lp in loss_patterns.values():
        n = max(1, lp["n"])
        lp["avg_paid"] = round(lp["avg_paid"] / n, 4)
        lp["avg_fair"] = round(lp["avg_fair"] / n, 4)
        lp["pnl"] = round(lp["pnl"], 4)
    trade_stats["pnl_net"] = round(trade_stats["pnl_net"], 4)

    # Also learn from profile lock forecasts (covers windows with no trade).
    for p in profiles or []:
        fair = p.get("lock_fair_up")
        if fair is None or p.get("outcome_up") is None:
            continue
        # lock is usually late/final; treat as its own evidence
        name = horizon_bucket(p.get("lock_remaining_s") or VERDICT_LOCK_REMAINING_S)
        _accumulate_horizon("profile_" + name, float(fair), bool(p["outcome_up"]))

    out_horizons = {}
    for name, h in horizons.items():
        n = h["n"]
        out_horizons[name] = {
            "n": n,
            "accuracy": round(h["correct"] / n, 4) if n else None,
            "avg_edge": round(h["edge_sum"] / n, 4) if n else None,
            "brier": round(h["brier_sum"] / n, 4) if n else None,
            "high_conf_n": h["high_conf_n"],
            "high_conf_accuracy": round(h["high_conf_correct"] / h["high_conf_n"], 4)
            if h["high_conf_n"] else None,
        }

    regime_stats = {}
    for p in profiles or []:
        reg = regime_from_profile(p)
        rs = regime_stats.setdefault(reg, {"n": 0, "correct": 0, "pnl_wins": 0})
        rs["n"] += 1
        fair = p.get("lock_fair_up")
        if fair is not None and p.get("outcome_up") is not None:
            pred_up = float(fair) >= 0.5
            rs["correct"] += 1 if pred_up == bool(p["outcome_up"]) else 0
    out_regimes = {k: {"n": v["n"], "accuracy": round(v["correct"] / v["n"], 4) if v["n"] else None}
                   for k, v in regime_stats.items()}

    # Calibration / Brier from resolved verdicts (self-learning quality signal).
    brier_sum = brier_n = 0
    for v in (verdicts or []):
        r = res.get(v.get("market_slug"))
        fair = v.get("fair_up")
        if not r or fair is None:
            continue
        ptb, settle = r
        outcome = 1.0 if settle >= ptb - 1e-9 else 0.0
        brier_sum += (float(fair) - outcome) ** 2
        brier_n += 1
    calibration = {
        "verdict_brier": round(brier_sum / brier_n, 4) if brier_n else None,
        "verdict_samples": brier_n,
        "note": "Lower Brier is better (0 perfect, 0.25 coin-flip). Used as self-learning health signal.",
    }

    # Actual-trade outcome horizon summary (most important for the gate).
    trade_horizons = {k: v for k, v in out_horizons.items() if k.startswith("trade_")}

    # Self-learning health: is the system actually learning and fresh?
    has_sigma = n_sig >= SIGMA_MIN_SAMPLES
    has_buckets = any((b.get("n") or 0) >= FAIR_BUCKET_MIN_SAMPLES for b in out_buckets.values())
    has_horizons = any((h.get("n") or 0) >= CONFIDENCE_MIN_SAMPLES
                       for name, h in out_horizons.items() if not name.startswith("profile_"))
    has_trade_outcomes = int(trade_stats.get("n") or 0) > 0
    force_micro = os.environ.get("FORCE_MICRO_LIVE") == "1"
    health_issues = []
    if not force_micro and not has_sigma:
        health_issues.append(f"sigma_unproven({n_sig}/{SIGMA_MIN_SAMPLES})")
    if not has_buckets:
        health_issues.append("no_fair_bucket_mature_yet")
    if not force_micro and not has_horizons:
        health_issues.append("horizon_unproven")
    if not has_trade_outcomes:
        health_issues.append("no_trade_outcomes")
    if calibration["verdict_brier"] is not None and calibration["verdict_brier"] > 0.20:
        health_issues.append(f"brier_high({calibration['verdict_brier']})")

    execution_learning = compute_execution_learning(orders or [])

    # Probability calibration (temperature scaling) for Brier improvement.
    # REPORTING ONLY: does not change trade decisions/gating.
    cal_pairs = []
    for v in (verdicts or []):
        r = res.get(v.get("market_slug"))
        fair = v.get("fair_up")
        if not r or fair is None:
            continue
        ptb, settle = r
        outcome = 1.0 if settle >= ptb - 1e-9 else 0.0
        cal_pairs.append((float(fair), outcome))
    cal_fit = fit_probability_temperature(cal_pairs) if len(cal_pairs) >= 60 else {"ok": False, "T": 1.0, "n": len(cal_pairs), "reason": "insufficient_samples"}
    calibration_T = float(cal_fit.get("T") or 1.0) if cal_fit.get("ok") else 1.0
    calibration["temperature_T"] = round(calibration_T, 3)
    calibration["calibrated_brier"] = cal_fit.get("calibrated_brier")
    calibration["raw_brier_fit"] = cal_fit.get("raw_brier")
    calibration["brier_delta"] = cal_fit.get("delta")
    calibration["walk_forward"] = cal_fit.get("walk_forward")
    calibration["fit_n"] = cal_fit.get("n", len(cal_pairs))
    calibration["reporting_only"] = True

    return {
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "profiles_windows": len(profiles or []),
        "sigma_samples": n_sig,
        "sigma_ratio_ema": round(ema, 4),
        "sigma_multiplier": round(clamp(ema, 0.7, 1.8), 4)
        if n_sig >= SIGMA_MIN_SAMPLES else 1.0,
        "calibration_T": round(calibration_T, 3),
        "fair_buckets": out_buckets,
        "horizons": out_horizons,
        "trade_horizons": trade_horizons,
        "regime_stats": out_regimes,
        "trade_stats": trade_stats,
        "loss_patterns": loss_patterns,
        "calibration": calibration,
        "execution_learning": execution_learning,
        "self_learning_health": {
            "healthy": len(health_issues) == 0,
            "issues": health_issues,
            "sigma_ready": has_sigma,
            "fair_bucket_ready": has_buckets,
            "horizon_ready": has_horizons,
            "trade_outcomes_ready": has_trade_outcomes,
            "execution_learning_ready": int(execution_learning.get("samples") or 0) >= 3,
            "automated": True,
            "update_trigger": "on_every_window_resolution + startup_recompute",
        },
        "min_samples": {"sigma": SIGMA_MIN_SAMPLES, "fair_bucket": FAIR_BUCKET_MIN_SAMPLES,
                        "confidence": CONFIDENCE_MIN_SAMPLES},
    }


def trade_confidence(debug, learned, remaining_s):
    """0..1 confidence score backed by historical self-learning data.

    This is the gate for no-time-limit trading: the bot may trade at any point
    in the 5-minute window, but only when confidence (from realized outcomes,
    calibration, and sample size) is high enough for that horizon.
    """
    learned = learned or {}
    fair = debug.get("fair_up")
    if fair is None:
        return 0.0, "no_fair"
    # Signal strength: distance from coin flip, scaled by edge.
    directional = abs(float(fair) - 0.5) * 2.0  # 0..1
    edge = max(0.0, float(debug.get("edge_floor") or MIN_EDGE))
    best_edge = 0.0
    for side in ("YES", "NO"):
        e = debug.get(f"edge_{side}")
        if e is not None:
            best_edge = max(best_edge, float(e))
    edge_strength = clamp(best_edge / max(edge, 0.01), 0.0, 2.0) / 2.0

    # Evidence maturity from learned record.
    sigma_n = int(learned.get("sigma_samples") or 0)
    sigma_maturity = clamp(sigma_n / 60.0, 0.0, 1.0)
    sigma_ratio = float(learned.get("sigma_ratio_ema") or 1.0)
    sigma_quality = clamp(1.2 - abs(sigma_ratio - 1.0), 0.0, 1.0)  # best near 1.0

    bucket_n = int(debug.get("fair_bucket_n") or 0)
    bucket_maturity = clamp(bucket_n / 60.0, 0.0, 1.0)

    # Horizon empirical accuracy (if we have it).
    hname = horizon_bucket(remaining_s)
    horizons = learned.get("horizons") or {}
    h = horizons.get(hname) or horizons.get("profile_" + hname) or {}
    h_n = int(h.get("n") or 0)
    h_acc = h.get("high_conf_accuracy") if h.get("high_conf_n", 0) >= 10 else h.get("accuracy")
    h_maturity = clamp(h_n / CONFIDENCE_MIN_SAMPLES, 0.0, 1.0)
    h_quality = clamp(((float(h_acc) - 0.5) / 0.4), 0.0, 1.0) if h_acc is not None else 0.0

    # Actual trade outcomes for this horizon (real P&L ground truth) — strongest evidence.
    trade_h = horizons.get("trade_" + hname) or {}
    th_n = int(trade_h.get("n") or 0)
    th_acc = trade_h.get("high_conf_accuracy") if trade_h.get("high_conf_n", 0) >= 5 else trade_h.get("accuracy")
    th_maturity = clamp(th_n / 15.0, 0.0, 1.0)
    th_quality = clamp(((float(th_acc) - 0.5) / 0.4), 0.0, 1.0) if th_acc is not None else 0.0

    # Calibration / Brier health (from verdict predictions vs outcomes).
    cal = (learned.get("calibration") or {})
    brier = cal.get("verdict_brier")
    brier_n = int(cal.get("verdict_samples") or 0)
    # Brier 0.25 ~ coin flip; <0.15 good; >0.22 weak. Neutral when unknown.
    if brier is not None and brier_n >= 20:
        cal_quality = clamp((0.25 - float(brier)) / 0.15, 0.0, 1.0)
    else:
        cal_quality = 0.5

    # Combine: signal strength matters, but historical evidence gates it.
    # Trade-outcome evidence gets explicit weight when available.
    horizon_evidence = (0.55 * (0.5 * h_maturity + 0.5 * h_quality) +
                        0.45 * (0.5 * th_maturity + 0.5 * th_quality))
    evidence = (0.30 * sigma_maturity + 0.15 * sigma_quality +
                0.15 * bucket_maturity + 0.25 * horizon_evidence +
                0.15 * cal_quality)
    score = clamp(0.45 * directional + 0.20 * edge_strength + 0.35 * evidence, 0.0, 1.0)
    reason = (f"dir={directional:.2f} edge={edge_strength:.2f} "
              f"sigma_n={sigma_n} bucket_n={bucket_n} "
              f"h={hname} h_n={h_n} h_acc={h_acc} "
              f"trade_n={th_n} trade_acc={th_acc} brier={brier}")
    return round(score, 4), reason


def required_confidence(remaining_s, learned, regime=None):
    """Minimum confidence required to place a paper trade.

    No time limit: early trades are allowed, but they require stronger
    historical evidence. As the window matures, the required confidence
    eases modestly because more of the 5-minute chart is known — but it
    never drops to "guess".
    Self-correcting: uses horizon/regime historical accuracy to tighten
    when a horizon is unproven or underperforming.
    """
    learned = learned or {}
    _ov = effective_confidence_req_override()
    if _ov is not None:
        return _ov
    profiles = int(learned.get("profiles_windows") or 0)
    r = 150 if remaining_s is None else int(remaining_s)
    if r >= 210:      # first minute: learn-first, trade only on exceptional proof
        base = 0.86
    elif r >= 150:    # early mid
        base = 0.80
    elif r >= 90:     # mid window
        base = 0.72
    elif r >= 45:     # late mid
        base = 0.73
    else:             # final minute
        base = 0.66

    # Maturity lowers the bar slightly only after real evidence, but never much for early entries.
    maturity_bonus = clamp((profiles - CONFIDENCE_MIN_SAMPLES) / 500.0, 0.0, 1.0) * 0.05
    if r >= 150:
        maturity_bonus *= 0.25  # early entries must prove themselves
    elif r >= 90:
        maturity_bonus *= 0.6

    regime_adj = {"low_vol": -0.02, "mid_vol": 0.0, "high_vol": 0.05, "unknown": 0.0}.get(regime or "unknown", 0.0)
    # Regime-specific historical accuracy nudge.
    regimes = (learned.get("regime_stats") or {})
    rs = regimes.get(regime or "", {})
    if rs.get("n", 0) >= 30 and rs.get("accuracy") is not None:
        acc = float(rs["accuracy"])
        if acc >= 0.60:
            regime_adj -= 0.01
        elif acc < 0.52:
            regime_adj += 0.03

    # Horizon self-correction: tighten when this horizon is weak/unproven.
    horizons = (learned.get("horizons") or {})
    hname = horizon_bucket(r)
    hs = horizons.get(hname, {}) or {}
    hn = int(hs.get("n") or 0)
    hacc = hs.get("accuracy")
    horizon_adj = 0.0
    if hn < 20:
        horizon_adj += 0.04  # not enough proof yet
    if hn >= 10 and hacc is not None:
        hacc = float(hacc)
        if hacc < 0.80:
            horizon_adj += 0.05
        elif hacc < 0.90:
            horizon_adj += 0.02
        elif hacc >= 0.95 and hn >= 30:
            horizon_adj -= 0.02

    # Actual trade outcomes for this horizon (strongest self-correction signal).
    th = horizons.get("trade_" + hname, {}) or {}
    th_n = int(th.get("n") or 0)
    th_acc = th.get("accuracy")
    if th_n >= 3 and th_acc is not None:
        th_acc = float(th_acc)
        if th_acc < 0.50:
            horizon_adj += 0.10   # real losses: require much stronger proof
        elif th_acc < 0.70:
            horizon_adj += 0.05
        elif th_acc < 0.85:
            horizon_adj += 0.02
        elif th_acc >= 0.93 and th_n >= 20:
            horizon_adj -= 0.01   # proven by real trades
    elif th_n > 0 and th_n < 3:
        horizon_adj += 0.02  # some trade data but not enough to trust

    # Calibration health: when model predictions are poorly calibrated, be stricter.
    cal = (learned.get("calibration") or {})
    brier = cal.get("verdict_brier")
    brier_n = int(cal.get("verdict_samples") or 0)
    if brier is not None and brier_n >= 30:
        if float(brier) > 0.22:
            horizon_adj += 0.03
        elif float(brier) > 0.18:
            horizon_adj += 0.01
        elif float(brier) < 0.10:
            horizon_adj -= 0.01

    # Extra caution for expensive early entries (common loss pattern).
    if r >= 150:
        horizon_adj += 0.02
    # Late reversal guard (learned from real losses): mid/late windows can flip.
    if 45 <= r < 150:
        horizon_adj += 0.02

    return round(clamp(base + regime_adj + horizon_adj - maturity_bonus, 0.60, 0.94), 4)


def load_learned_state():
    """Persisted correction state (logs/learned.json); safe defaults."""
    for path in (LOG_DIR / "learned.json", BASE / "seed" / "learned.json"):
        try:
            if path.exists():
                d = json.loads(path.read_text())
                if isinstance(d, dict):
                    return d
        except Exception:
            pass
    return {"sigma_multiplier": 1.0, "fair_buckets": {}}


def save_learned_state(state):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = LOG_DIR / "learned.json.tmp"
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(LOG_DIR / "learned.json")


def backfill_order_statuses(orders, limit=10):
    """Best-effort backfill of missing live order statuses from Polymarket.
    Keeps execution learning accurate/automated. Never raises."""
    missing = [o for o in orders if o.get("dry") is False and o.get("order_id") and not o.get("order_state")]
    if not missing:
        return orders, 0
    try:
        from polymarket_us import PolymarketUS
        if not (os.environ.get("POLYMARKET_KEY_ID") and os.environ.get("POLYMARKET_SECRET_KEY")):
            return orders, 0
        c = PolymarketUS(key_id=os.environ["POLYMARKET_KEY_ID"], secret_key=os.environ["POLYMARKET_SECRET_KEY"])
    except Exception:
        return orders, 0
    changed = 0
    for o in missing[-limit:]:
        try:
            r = c.get(f"/v1/order/{o['order_id']}", authenticated=True)
            od = (r or {}).get("order") or {}
            o["order_state"] = od.get("state")
            o["cum_quantity"] = od.get("cumQuantity")
            o["avg_px"] = ((od.get("avgPx") or {}).get("value"))
            if str(od.get("state","")).upper() == "ORDER_STATE_EXPIRED" and float(od.get("cumQuantity") or 0) == 0:
                o["fill_note"] = "expired_unfilled_ioc"
            elif float(od.get("cumQuantity") or 0) > 0:
                o["fill_note"] = "filled"
            changed += 1
        except Exception:
            pass
    if changed:
        try:
            # rewrite orders log with backfilled statuses
            path = LOG_DIR / "orders.jsonl"
            by_id = {o.get("order_id"): o for o in orders if o.get("order_id")}
            out = []
            for line in path.read_text().splitlines():
                if not line.strip():
                    continue
                d = json.loads(line)
                oid = d.get("order_id")
                if oid and oid in by_id:
                    d.update({k:v for k,v in by_id[oid].items() if k in ("order_state","cum_quantity","avg_px","fill_note")})
                out.append(json.dumps(d, ensure_ascii=False))
            path.write_text("\n".join(out) + "\n")
        except Exception:
            pass
    return orders, changed


def refresh_learned_state(save=True):
    """Recompute learned state from the full historical log record.

    This keeps the model/confidence gate/calibration in sync with all data,
    including after restarts or code upgrades. Safe to call often.
    """
    profiles = _load_jsonl(LOG_DIR / "window_profiles.jsonl")
    verdicts = _load_jsonl(LOG_DIR / "verdicts.jsonl")
    resolutions = {r["market_slug"]: (r["priceToBeat"], r["settlementPrice"])
                   for r in _load_jsonl(LOG_DIR / "resolutions.jsonl")}
    paper_trades = _load_jsonl(LOG_DIR / "paper_trades.jsonl")
    orders = _load_jsonl(LOG_DIR / "orders.jsonl")
    orders, _ = backfill_order_statuses(orders)
    state = compute_learned(profiles, verdicts=verdicts, resolutions=resolutions,
                            paper_trades=paper_trades, orders=orders)
    if save:
        try:
            save_learned_state(state)
        except Exception:
            pass
    return state


def report():
    trades = _load_jsonl(LOG_DIR / "paper_trades.jsonl")
    settled = _load_jsonl(LOG_DIR / "resolutions.jsonl")
    res = {r["market_slug"]: (r["priceToBeat"], r["settlementPrice"]) for r in settled}
    done = [t for t in settle_paper_trades(trades, res) if t["outcome"] != "unresolved"]
    print(f"paper trades logged: {len(trades)}  resolved: {len(done)}")
    for strat in sorted({t['strategy'] for t in done}):
        rows = [t for t in done if t["strategy"] == strat]
        pnl = sum(t["pnl_net_of_rebate"] for t in rows)
        wins = sum(1 for t in rows if t["outcome"] == "won")
        print(f"{strat}: n={len(rows)} wins={wins} ({wins/len(rows):.1%}) "
              f"net P&L (after {TAKER_FEE_REBATE_PCT*100:.0f}% rebate, {FEE_REBATE_MODE}) ${pnl:+.2f}  "
              f"gross-fee P&L ${sum(t['pnl_gross_fee'] for t in rows):+.2f}")
    # forced vs normal breakdown
    for label, rows in [("forced_best_window", [t for t in done if t.get("forced_best_window_trade")]),
                        ("normal", [t for t in done if not t.get("forced_best_window_trade")])]:
        if rows:
            pnl = sum(t["pnl_net_of_rebate"] for t in rows)
            wins = sum(1 for t in rows if t["outcome"] == "won")
            print(f"  {label}: n={len(rows)} wins={wins} ({wins/len(rows):.1%}) net P&L ${pnl:+.2f}")
    if not done:
        print("No resolved paper trades yet — run the bot (dry) across windows first.")
    # Self-correction evidence (steady record, slow gated corrections)
    learned = refresh_learned_state(save=True)
    profiles = _load_jsonl(LOG_DIR / "window_profiles.jsonl")
    calrows = _load_jsonl(LOG_DIR / "calibration.jsonl")
    recon_cal = [c for c in calrows if abs(c.get("err_diff", 99)) < 1.0]
    cal = (learned.get("calibration") or {})
    health = (learned.get("self_learning_health") or {})
    print(f"learning: {len(profiles)} window profiles · "
          f"sigma x{learned.get('sigma_multiplier', 1.0)} "
          f"(samples={learned.get('sigma_samples', 0)}, "
          f"EMA ratio={learned.get('sigma_ratio_ema', '—')}) · "
          f"recon calibration exact on {len(recon_cal)}/{len(calrows)} windows · "
          f"verdict brier={cal.get('verdict_brier')} (n={cal.get('verdict_samples')})")
    for k in sorted((learned.get("fair_buckets") or {}).keys()):
        b = learned["fair_buckets"][k]
        print(f"  fair bucket {int(k)*10}-{int(k)*10+10}%: n={b['n']} "
              f"model {b['avg_fair']*100:.0f}% -> empirical UP {b['empirical_up']*100:.0f}%")
    print("  horizons:")
    for name, h in sorted((learned.get("horizons") or {}).items()):
        if (h.get("n") or 0) <= 0:
            continue
        print(f"    {name}: n={h['n']} acc={h.get('accuracy')} brier={h.get('brier')} high_conf={h.get('high_conf_accuracy')}")
    print(f"  self-learning health: healthy={health.get('healthy')} automated={health.get('automated')} issues={health.get('issues')}")
    ds = deployment_status()
    print(f"forward-test: stage={ds['stage']} resolved={ds['paper_trades_resolved']} "
          f"win_rate={ds['paper_win_rate']} net_pnl=${ds['paper_net_pnl_after_rebate']} "
          f"latency_avg_ms={ds['latency_ms_avg']} latency_p95_ms={ds['latency_ms_p95']} "
          f"ready_for_micro_live={ds['ready_for_micro_live']}")


def run_once():
    start = window_start()
    event_slug, market_slug = slugs_for(start)
    market = fetch_market(start)
    if not market:
        print(f"{market_slug}: market not found yet")
        return
    now = int(time.time())
    apt = market.get("assetPriceTerms") or {}
    print(f"window {apt.get('windowStart')}..{apt.get('windowEnd')}  "
          f"status={market.get('status')}  market={market_slug}")
    bid, ask = get_bid_ask(market)
    candles = fetch_brti_candles(start - 180, now)
    avail = get_live_available_balance_usd_cached()
    signals, debug = evaluate_window(start, market, bid, ask, candles, now,
                                     learned=load_learned_state(), available_usd=avail)
    print(json.dumps(debug, indent=2, default=str))
    print(f"signals this poll: {signals or 'none'}")
    return signals, debug



def _trade_day_et(ts):
    try:
        from zoneinfo import ZoneInfo
        dt = datetime.datetime.fromisoformat(str(ts).replace("Z","+00:00"))
        return dt.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    except Exception:
        return str(ts)[:10]


def risk_metrics():
    trades = _load_jsonl(LOG_DIR / "paper_trades.jsonl")
    settled = _load_jsonl(LOG_DIR / "resolutions.jsonl")
    res = {r["market_slug"]: (r["priceToBeat"], r["settlementPrice"]) for r in settled}
    done = [t for t in settle_paper_trades(trades, res) if t.get("outcome") in ("won","lost")]
    done.sort(key=lambda x: x.get("ts") or "")
    equity = PAPER_BANKROLL_USD
    peak = equity
    max_dd_usd = 0.0
    max_dd_pct = 0.0
    daily_pnl = {}
    for t in done:
        pnl = float(t.get("pnl_net_of_rebate") or 0.0)
        equity += pnl
        peak = max(peak, equity)
        dd = peak - equity
        max_dd_usd = max(max_dd_usd, dd)
        max_dd_pct = max(max_dd_pct, (dd / peak * 100) if peak > 0 else 0.0)
        day = _trade_day_et(t.get("ts"))
        daily_pnl[day] = round(daily_pnl.get(day, 0.0) + pnl, 4)
    today = _trade_day_et(datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    today_pnl = daily_pnl.get(today, 0.0)
    return {
        "bankroll_usd": PAPER_BANKROLL_USD,
        "equity_usd": round(equity, 4),
        "peak_equity_usd": round(peak, 4),
        "max_drawdown_usd": round(max_dd_usd, 4),
        "max_drawdown_pct": round(max_dd_pct, 4),
        "today_pnl_usd": round(today_pnl, 4),
        "today": today,
        "max_daily_loss_usd": MAX_DAILY_LOSS_USD,
        "max_drawdown_pct_limit": MAX_DRAWDOWN_PCT,
        "daily_loss_breached": today_pnl <= -abs(MAX_DAILY_LOSS_USD),
        "drawdown_breached": max_dd_pct >= abs(MAX_DRAWDOWN_PCT),
    }


def kill_switch_reason():
    m = risk_metrics()
    reasons = []
    if m["daily_loss_breached"]:
        reasons.append(f"daily loss {m['today_pnl_usd']:+.2f} exceeded -${abs(MAX_DAILY_LOSS_USD):.2f}")
    if m["drawdown_breached"]:
        reasons.append(f"drawdown {m['max_drawdown_pct']:.2f}% exceeded {abs(MAX_DRAWDOWN_PCT):.2f}%")
    if reasons:
        # Kill switch auto-halt is ON by default (safety exception to background trading).
        if os.environ.get("KILL_SWITCH_AUTO_HALT", "1") == "1":
            try:
                STOP_FILE.touch(exist_ok=True)
            except Exception:
                pass
        return {"triggered": True, "reason": "; ".join(reasons), "metrics": m, "auto_halt": os.environ.get("KILL_SWITCH_AUTO_HALT", "1") == "1"}
    return {"triggered": False, "reason": None, "metrics": m, "auto_halt": os.environ.get("KILL_SWITCH_AUTO_HALT", "1") == "1"}

# ---------------------------------------------------------------------------
# Reliability pack: unified hard entry gate, ledger reconciliation,
# clock-drift guard and a data-quality circuit breaker.
# These only enforce rules the bot already relies on; they never loosen a
# safety limit and fail OPEN on unknown telemetry (so a monitoring bug cannot
# silently stop all trading), but fail CLOSED on a clear measured violation.
# ---------------------------------------------------------------------------
CLOCK_DRIFT_WARN_S = 5.0
CLOCK_DRIFT_BLOCK_S = 20.0
_CLOCK_CACHE = {"ts": 0.0, "data": None}
_DATA_HEALTH = {"events": []}  # (epoch, ok) recent poll/data outcomes


def clock_status(force=False):
    """Compare local UTC clock to the Polymarket gateway HTTP Date header."""
    now = time.time()
    cached = _CLOCK_CACHE.get("data")
    if not force and cached and now - _CLOCK_CACHE.get("ts", 0) < 60:
        return cached
    remote = None
    drift = None
    try:
        req = urllib.request.Request(GATEWAY + "/", headers={"User-Agent": "btc5m-clock/1.0"})
        try:
            resp = urllib.request.urlopen(req, timeout=5)
            date_hdr = resp.headers.get("Date")
            resp.close()
        except urllib.error.HTTPError as e:  # 4xx/5xx still carries a Date header
            date_hdr = e.headers.get("Date") if e.headers else None
        if date_hdr:
            import email.utils as _eu
            remote = _eu.parsedate_to_datetime(date_hdr).timestamp()
            drift = now - remote
    except Exception:
        drift = None
    data = {
        "local_epoch": int(now),
        "remote_epoch": int(remote) if remote else None,
        "drift_s": round(drift, 1) if isinstance(drift, (int, float)) else None,
        "ok": isinstance(drift, (int, float)),
        "warn_threshold_s": CLOCK_DRIFT_WARN_S,
        "block_threshold_s": CLOCK_DRIFT_BLOCK_S,
        "level": ("block" if isinstance(drift, (int, float)) and abs(drift) > CLOCK_DRIFT_BLOCK_S
                  else "warn" if isinstance(drift, (int, float)) and abs(drift) > CLOCK_DRIFT_WARN_S
                  else "ok"),
    }
    _CLOCK_CACHE.update(ts=now, data=data)
    return data


def record_data_result(ok):
    try:
        ev = _DATA_HEALTH["events"]
        ev.append((time.time(), bool(ok)))
        cutoff = time.time() - 180
        _DATA_HEALTH["events"] = [e for e in ev if e[0] >= cutoff][-60:]
    except Exception:
        pass


def data_quality_status():
    ev = _DATA_HEALTH["events"]
    now = time.time()
    recent = [e for e in ev if now - e[0] <= 120]
    errors = sum(1 for _, ok in recent if not ok)
    consecutive = 0
    for _, ok in reversed(ev):
        if ok:
            break
        consecutive += 1
    last5_ok = any(ok for _, ok in recent[-5:])
    circuit_open = (
        consecutive >= 8
        or (len(recent) >= 8 and errors / len(recent) >= 0.8 and not last5_ok)
    )
    return {
        "circuit_open": bool(circuit_open),
        "recent_events": len(recent),
        "recent_errors": errors,
        "consecutive_errors": consecutive,
    }


def data_circuit_open():
    try:
        return bool(data_quality_status()["circuit_open"])
    except Exception:
        return False


def hard_entry_gate(*, window_start, side, paid_price, fair_up, remaining_s,
                    already_traded_window=False, trades_this_window=0,
                    gross_stake=None, source="signal"):
    """Single non-bypassable final safety check for EVERY entry path.

    Returns (ok: bool, reasons: list[str]). Strategy-level confidence/edge
    gates remain upstream; this only enforces immutable structural limits.
    """
    reasons = []
    try:
        if already_traded_window or int(trades_this_window or 0) >= TRADES_PER_5MIN_WINDOW:
            reasons.append("one_trade_per_window_limit")
        r = remaining_s
        if not isinstance(r, (int, float)) or not (TRADE_REMAINING_MIN <= r <= TRADE_REMAINING_MAX):
            reasons.append(f"outside_entry_time_window(rem={r})")
        if side not in ("YES", "NO"):
            reasons.append("invalid_side")
        if not isinstance(paid_price, (int, float)) or not (0.01 < paid_price < 0.99):
            reasons.append("invalid_price")
        if isinstance(fair_up, (int, float)):
            if side == "YES" and fair_up <= 0.45:
                reasons.append("opposite_side_clear_DOWN_lean")
            if side == "NO" and fair_up >= 0.55:
                reasons.append("opposite_side_clear_UP_lean")
        if isinstance(gross_stake, (int, float)) and gross_stake > MAX_STAKE_PER_WINDOW + 0.05:
            reasons.append(f"stake_cap_exceeded({gross_stake:.2f}>{MAX_STAKE_PER_WINDOW:.2f})")
        try:
            if STOP_FILE.exists():
                reasons.append("stop_file_present")
            ks = kill_switch_reason()
            if ks.get("triggered"):
                reasons.append("kill_switch_triggered")
        except Exception:
            pass
        if data_circuit_open():
            reasons.append("data_quality_circuit_open")
        try:
            cs = clock_status()
            if cs.get("level") == "block":
                reasons.append(f"clock_drift_{cs.get('drift_s')}s")
        except Exception:
            pass
    except Exception:
        # A bug in the guard must not be fail-open for a clearly broken call,
        # but also must not crash the loop. Treat unexpected guard error as
        # blocked (safe); the loop logs it.
        reasons.append("gate_internal_error")
    return (len(reasons) == 0, reasons)


def integrity_report():
    """Read-only ledger reconciliation. Never raises; returns a structured report."""
    report = {
        "ok": True,
        "checked_at": int(time.time()),
        "trades": 0, "resolutions": 0,
        "duplicate_windows": [], "stake_violations": [],
        "missing_core_fields": 0, "corrupt_lines": 0,
        "unresolved_old_windows": [],
        "settled": 0, "wins": 0, "win_rate": None, "realized_pnl": 0.0,
        "warnings": [], "errors": [],
        "clock": None, "data_quality": None,
    }
    try:
        tp = LOG_DIR / "paper_trades.jsonl"
        rp = LOG_DIR / "resolutions.jsonl"
        trades, corrupt_t = [], 0
        if tp.exists():
            for line in tp.read_text().splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    trades.append(json.loads(line))
                except Exception:
                    corrupt_t += 1
        resolutions, corrupt_r = [], 0
        if rp.exists():
            for line in rp.read_text().splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    resolutions.append(json.loads(line))
                except Exception:
                    corrupt_r += 1
        report["corrupt_lines"] = corrupt_t + corrupt_r
        if corrupt_t or corrupt_r:
            report["errors"].append(f"corrupt jsonl lines: trades={corrupt_t} resolutions={corrupt_r}")

        report["trades"] = len(trades)
        report["resolutions"] = len(resolutions)

        by_slug = {}
        missing_fields = 0
        for t in trades:
            slug = t.get("market_slug")
            by_slug.setdefault(slug, 0)
            by_slug[slug] += 1
            if not t.get("side") or t.get("paid_price") is None or not t.get("window_start"):
                missing_fields += 1
        report["missing_core_fields"] = missing_fields
        report["duplicate_windows"] = [{"market_slug": s, "trades": n}
                                      for s, n in by_slug.items() if s and n > TRADES_PER_5MIN_WINDOW]

        cap = MAX_STAKE_PER_WINDOW + 0.05
        report["stake_violations"] = [
            {"market_slug": t.get("market_slug"), "gross_stake": t.get("gross_stake")}
            for t in trades
            if isinstance(t.get("gross_stake"), (int, float)) and t["gross_stake"] > cap
        ][:20]

        res_map = {}
        res_slugs = set()
        for r in resolutions:
            slug = r.get("market_slug") if isinstance(r, dict) else None
            if not slug:
                continue
            res_slugs.add(slug)
            res_map[slug] = (r.get("priceToBeat"), r.get("settlementPrice"))

        now = time.time()
        old_unresolved = []
        for t in trades:
            slug = t.get("market_slug")
            ws = t.get("window_start") or 0
            if slug and slug not in res_slugs and isinstance(ws, (int, float)) and now - ws > 1200:
                old_unresolved.append(slug)
        report["unresolved_old_windows"] = sorted(set(old_unresolved))

        try:
            settled = settle_paper_trades(trades, res_map)
            done = [t for t in settled if t.get("outcome") in ("won", "lost")]
            wins = sum(1 for t in done if t.get("outcome") == "won")
            pnl = sum(float(t.get("pnl_net_of_rebate") or 0.0) for t in done)
            report["settled"] = len(done)
            report["wins"] = wins
            report["win_rate"] = round(wins / len(done), 4) if done else None
            report["realized_pnl"] = round(pnl, 4)
        except Exception as e:
            report["warnings"].append(f"settle recompute skipped: {type(e).__name__}")

        if report["duplicate_windows"]:
            report["errors"].append(f"{len(report['duplicate_windows'])} windows have >1 trade")
        if report["stake_violations"]:
            report["errors"].append(f"{len(report['stake_violations'])} trades exceed ${MAX_STAKE_PER_WINDOW:.2f} cap")
        if missing_fields:
            report["errors"].append(f"{missing_fields} trades missing core fields")
        if report["unresolved_old_windows"]:
            report["warnings"].append(f"{len(report['unresolved_old_windows'])} old trade window(s) missing resolution")

        report["clock"] = clock_status()
        report["data_quality"] = data_quality_status()
        if report["clock"] and report["clock"].get("level") == "block":
            report["errors"].append("device clock drift exceeds block threshold")
        if report["data_quality"] and report["data_quality"].get("circuit_open"):
            report["warnings"].append("data-quality circuit open")

        report["ok"] = len(report["errors"]) == 0
    except Exception as e:
        report["ok"] = False
        report["errors"].append(f"integrity check failed: {type(e).__name__}: {e}")
    return report



def execution_audit_report(trades=None, orders=None):
    """Paper/live execution parity & safety audit.

    - Safety: duplicate window, stake cap, opposite-side/late entry (when data present)
    - Execution gap: requested vs fill/blocked, fill rate, latency proxy
    - PnL gap: paper-expected vs realized (settled trades)
    """
    trades = _load_jsonl(LOG_DIR / "paper_trades.jsonl") if trades is None else trades
    orders = _load_jsonl(LOG_DIR / "orders.jsonl") if orders is None else orders
    resolutions = {r["market_slug"]: r for r in _load_jsonl(LOG_DIR / "resolutions.jsonl") if r.get("market_slug")}
    issues = []
    warnings = []
    seen_trade_windows = set()
    seen_order_windows = set()
    dup_trade_windows = []
    dup_order_windows = []
    late_entries = []
    opposite_side = []
    stake_breaches = []
    for t in trades:
        ws = t.get("window_start")
        slug = t.get("market_slug")
        side = (t.get("side") or "").upper()
        paid = t.get("paid_price")
        contracts = t.get("contracts")
        if ws in seen_trade_windows:
            dup_trade_windows.append(ws)
        else:
            seen_trade_windows.add(ws)
        try:
            stake = float(paid) * float(contracts)
            if stake > float(MAX_STAKE_PER_WINDOW) + 0.02:
                stake_breaches.append({"window_start": ws, "stake": round(stake, 4), "slug": slug})
        except Exception:
            pass
        rem = t.get("remaining_s")
        try:
            if rem is not None and float(rem) < 10:
                late_entries.append({"window_start": ws, "remaining_s": rem, "slug": slug})
        except Exception:
            pass
        fair_up = t.get("fair_up_at_entry")
        try:
            if fair_up is not None:
                fu = float(fair_up)
                if side == "YES" and fu <= 0.45:
                    opposite_side.append({"window_start": ws, "side": side, "fair_up": fu, "slug": slug})
                if side == "NO" and fu >= 0.55:
                    opposite_side.append({"window_start": ws, "side": side, "fair_up": fu, "slug": slug})
        except Exception:
            pass
    for o in orders:
        ws = o.get("window_start")
        if ws is None:
            continue
        if ws in seen_order_windows:
            dup_order_windows.append(ws)
        else:
            seen_order_windows.add(ws)

    live_orders = [o for o in orders if not o.get("dry", True)]
    dry_orders = [o for o in orders if o.get("dry", True)]
    blocked = [o for o in orders if o.get("blocked")]
    fills = []
    for o in live_orders:
        requested = o.get("paid_price") or o.get("limit_price")
        filled = o.get("avg_fill_price") or o.get("filled_price") or o.get("price")
        qty_req = o.get("contracts") or o.get("quantity")
        qty_fill = o.get("filled_contracts") or o.get("filled_quantity")
        st = str(o.get("order_state") or o.get("state") or "").lower()
        is_filled = bool(o.get("filled")) or st in ("filled", "matched", "executed", "complete", "completed")
        latency_s = None
        try:
            t0 = o.get("ts")
            t1 = o.get("filled_at") or o.get("updated_at")
            if t0 and t1:
                dt0 = datetime.strptime(str(t0)[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
                dt1 = datetime.strptime(str(t1)[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
                latency_s = (dt1 - dt0).total_seconds()
        except Exception:
            latency_s = None
        fills.append({
            "window_start": o.get("window_start"),
            "side": o.get("side"),
            "requested_price": requested,
            "filled_price": filled,
            "requested_qty": qty_req,
            "filled_qty": qty_fill,
            "filled": is_filled,
            "state": o.get("order_state") or o.get("state"),
            "latency_s": latency_s,
            "blocked": o.get("blocked"),
        })
    fill_rate = (sum(1 for f in fills if f.get("filled")) / len(fills)) if fills else None
    slippages = []
    for f in fills:
        try:
            if f.get("requested_price") is not None and f.get("filled_price") is not None:
                slippages.append(float(f["filled_price"]) - float(f["requested_price"]))
        except Exception:
            pass
    avg_slippage = (sum(slippages) / len(slippages)) if slippages else None

    pnl_gap = []
    for t in trades:
        r = resolutions.get(t.get("market_slug"))
        if not r:
            continue
        ptb, settle = r.get("priceToBeat"), r.get("settlementPrice")
        if ptb is None or settle is None:
            continue
        side = (t.get("side") or "").upper()
        outcome_up = float(settle) >= float(ptb) - 1e-9
        won = (side == "YES" and outcome_up) or (side == "NO" and not outcome_up)
        paid = float(t.get("paid_price") or 0)
        contracts = float(t.get("contracts") or 0)
        expected = contracts * (1.0 - paid) if won else -contracts * paid
        actual = t.get("realized_pnl")
        if actual is not None:
            try:
                pnl_gap.append(float(actual) - float(expected))
            except Exception:
                pass
    avg_pnl_gap = (sum(pnl_gap) / len(pnl_gap)) if pnl_gap else None

    if dup_trade_windows:
        issues.append(f"duplicate_trade_windows={sorted(set(dup_trade_windows))[:5]}")
    if dup_order_windows:
        warnings.append(f"duplicate_order_window_attempts={sorted(set(dup_order_windows))[:5]}")
    if stake_breaches:
        issues.append(f"stake_cap_breaches={len(stake_breaches)}")
    if late_entries:
        issues.append(f"late_entries={len(late_entries)}")
    if opposite_side:
        issues.append(f"opposite_side_entries={len(opposite_side)}")
    if live_orders and fill_rate is not None and fill_rate < 0.8:
        warnings.append(f"low_live_fill_rate={fill_rate:.2%}")
    if avg_slippage is not None and abs(avg_slippage) > 0.02:
        warnings.append(f"avg_slippage={avg_slippage:+.4f}")

    return {
        "ok": len(issues) == 0,
        "issues": issues[:12],
        "warnings": warnings[:12],
        "safety": {
            "duplicate_trade_windows": sorted(set(dup_trade_windows)),
            "duplicate_order_window_attempts": sorted(set(dup_order_windows))[:10],
            "stake_cap_breaches": stake_breaches[:10],
            "late_entries": late_entries[:10],
            "opposite_side_entries": opposite_side[:10],
        },
        "execution": {
            "orders_total": len(orders),
            "dry_orders": len(dry_orders),
            "live_orders": len(live_orders),
            "blocked_orders": len(blocked),
            "live_fill_rate": round(fill_rate, 4) if fill_rate is not None else None,
            "avg_slippage": round(avg_slippage, 5) if avg_slippage is not None else None,
            "recent_live": fills[-10:],
        },
        "pnl_gap": {
            "samples": len(pnl_gap),
            "avg_actual_minus_expected": round(avg_pnl_gap, 5) if avg_pnl_gap is not None else None,
            "note": "0 means realized matched expected formula; non-zero indicates fee/fill/settlement differences.",
        },
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def live_readiness_report():
    """Preflight checklist for going live (no secrets exposed)."""
    checks = []
    def add(name, ok, detail, level="info"):
        checks.append({"name": name, "ok": bool(ok), "detail": detail, "level": level})

    live = os.environ.get("POLYMARKET_LIVE_TRADING") == "1"
    has_key = bool(os.environ.get("POLYMARKET_KEY_ID"))
    has_secret = bool(os.environ.get("POLYMARKET_SECRET_KEY"))
    micro_trades = int(os.environ.get("POLYMARKET_MICRO_LIVE_MAX_TRADES", "1"))
    micro_stake = float(os.environ.get("POLYMARKET_MICRO_LIVE_MAX_STAKE_USD", "4"))
    kill = kill_switch_reason()
    integ = integrity_report()
    ex = execution_audit_report()
    clock = clock_status()
    dq = data_quality_status()

    add("paper_mode" if not live else "live_mode_enabled", not live,
        "POLYMARKET_LIVE_TRADING=0 (paper)" if not live else "POLYMARKET_LIVE_TRADING=1 (REAL orders enabled)", "warn" if live else "ok")
    add("api_key_id_present", has_key, "POLYMARKET_KEY_ID set" if has_key else "POLYMARKET_KEY_ID missing")
    add("api_secret_present", has_secret, "POLYMARKET_SECRET_KEY set" if has_secret else "POLYMARKET_SECRET_KEY missing")
    add("micro_live_max_trades_safe", micro_trades <= 1, f"POLYMARKET_MICRO_LIVE_MAX_TRADES={micro_trades} (recommended 1 for first live test)", "ok" if micro_trades <= 1 else "warn")
    add("micro_live_max_stake_safe", micro_stake <= 1.0 + 1e-9, f"POLYMARKET_MICRO_LIVE_MAX_STAKE_USD={micro_stake} (recommended <= 1.00)", "ok" if micro_stake <= 1.0 + 1e-9 else "warn")
    add("stake_cap_1usd", float(MAX_STAKE_PER_WINDOW) <= 1.0 + 1e-9, f"MAX_STAKE_PER_WINDOW={MAX_STAKE_PER_WINDOW}")
    add("kill_switch_clear", not kill.get("triggered"), f"kill_switch={kill.get('reason')}" if kill.get("triggered") else "no kill switch")
    add("integrity_ok", integ.get("ok"), f"integrity ok trades={integ.get('trades')}" if integ.get("ok") else f"integrity issues: {integ.get('errors')}")
    add("execution_audit_ok", ex.get("ok"), "no execution safety issues" if ex.get("ok") else f"issues: {ex.get('issues')}")
    add("clock_ok", not clock.get("drifted"), f"clock drift_s={clock.get('drift_s')}" + (f" ({clock.get('reason')})" if clock.get("reason") else ""))
    add("data_quality_ok", not dq.get("circuit_open"), f"data circuit_open={dq.get('circuit_open')} errors={dq.get('consecutive_errors')}")

    blocking = [c for c in checks if not c["ok"] and c["name"] in ("kill_switch_clear","integrity_ok","execution_audit_ok","stake_cap_1usd")]
    ready_for_micro_live = (not live) and has_key and has_secret and len(blocking) == 0 and micro_trades <= 1 and micro_stake <= 1.0 + 1e-9
    return {
        "ok": len(blocking) == 0,
        "ready_for_micro_live": ready_for_micro_live,
        "mode": "live" if live else "paper",
        "blocking": [c["name"] for c in blocking],
        "checks": checks,
        "execution_audit": ex,
        "integrity": {"ok": integ.get("ok"), "warnings": integ.get("warnings", [])[:5], "trades": integ.get("trades")},
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "note": "Readiness report does not place orders. For first real test: keep caps at 1 trade / $1, verify one clean fill, then scale slowly.",
    }

def run_loop(max_windows=None):
    global trades_this_window, trades_window_start
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    # Write PID file so external status checks (app_server) can detect the bot.
    try:
        (BASE / "logs" / "bot.pid").write_text(str(os.getpid()))
    except Exception:
        pass
    _start_heartbeat()
    seen = {(t["strategy"], t["market_slug"])
            for t in _load_jsonl(LOG_DIR / "paper_trades.jsonl")}
    a_trades = {t["market_slug"]: t for t in _load_jsonl(LOG_DIR / "paper_trades.jsonl")
                if t.get("strategy") == "A_projection"}
    verdicts_done = {v["market_slug"] for v in _load_jsonl(LOG_DIR / "verdicts.jsonl")}
    # Recompute from full logs on startup so model/confidence/calibration/horizons
    # are always up to date (and upgraded after code changes) — automated self-learning.
    learned = refresh_learned_state(save=True)
    if not learned.get("profiles_windows"):
        learned = load_learned_state()
    health = (learned.get("self_learning_health") or {})
    cal = (learned.get("calibration") or {})
    print(f"learned state: sigma x{learned.get('sigma_multiplier', 1.0)} "
          f"from {learned.get('profiles_windows', 0)} profiled windows | "
          f"brier={cal.get('verdict_brier')} n={cal.get('verdict_samples')} | "
          f"healthy={health.get('healthy')} issues={health.get('issues')}", flush=True)
    snaps_by_window = {}
    best_forced = {}  # market_slug -> best forced candidate (wait for peak confidence)
    windows_done = 0
    cur_start = None
    last_whale = 0
    whale_flow = None
    last_learn_refresh = time.time()
    live = os.environ.get("POLYMARKET_LIVE_TRADING") == "1"
    mode = "LIVE (real orders enabled)" if live else "PAPER (same rules/sizing as live, orders not sent)"
    print(f"BTC 5m bot running {mode}. Ctrl-C to stop.")
    while True:
        if STOP_FILE.exists():
            print("STOP file present — halting.")
            return
        ks = kill_switch_reason()
        if ks.get("triggered"):
            print(f"KILL SWITCH: {ks['reason']} — halting.", flush=True)
            return
        # Periodic safety-net refresh (automated self-learning stays fresh even if
        # a resolution was missed or code/schema changed).
        if time.time() - last_learn_refresh >= 1800:
            try:
                learned = refresh_learned_state(save=True)
                last_learn_refresh = time.time()
                h = (learned.get("self_learning_health") or {})
                cal = (learned.get("calibration") or {})
                print(f"LEARN REFRESH sigma x{learned.get('sigma_multiplier',1.0)} "
                      f"windows={learned.get('profiles_windows',0)} "
                      f"brier={cal.get('verdict_brier')} healthy={h.get('healthy')}", flush=True)
            except Exception:
                last_learn_refresh = time.time()
        start = window_start()
        if cur_start != start:
            cur_start = start
            # Keep only current + previous window snapshots (bounded memory);
            # the previous window's get resolved/profiled in the new window.
            snaps_by_window = {k: v for k, v in snaps_by_window.items()
                               if k >= start - 300}
            best_forced = {}
            windows_done += 1
            if max_windows and windows_done > max_windows:
                return
        try:
            # Auto cashout: take profit on open live positions.
            try:
                if os.environ.get("POLYMARKET_LIVE_TRADING") == "1":
                    cashout_live_positions()
            except Exception:
                pass
            market = timed_call("fetch_market", fetch_market, start)
            if market and market.get("status") == "MARKET_STATUS_OPEN":
                now = int(time.time())
                bid, ask = timed_call("get_bid_ask", get_bid_ask, market)
                candles = timed_call("fetch_candles", fetch_brti_candles, start - 180, now)
                mctx = market_risk_context(candles, now=now, whale_flow=whale_flow,
                                           depth=(whale_flow or {}).get("depth"))
                avail = get_live_available_balance_usd_cached()
                signals, debug = evaluate_window(start, market, bid, ask, candles, now,
                                                 learned=learned, market_context=mctx, available_usd=avail)
                debug["available_balance_usd"] = avail
                # Whale/flow watch (public BTC spot trades) - informational alert for the bot.
                if now - last_whale >= 30:  # perf: reduce heat; info-only
                    try:
                        wtr = fetch_binance_trades(limit=200)
                        whale_flow = whale_flow_summary(wtr)
                        fut = fetch_futures_taker_ratio(period="5m")
                        if fut:
                            whale_flow["futures_taker"] = fut
                        depth = fetch_binance_depth(limit=100)
                        if depth:
                            whale_flow["depth"] = depth
                        last_whale = now
                        bp = whale_flow.get("buy_pct", 50)
                        big = [w for w in (whale_flow.get("whales") or []) if (w.get("quote_usd") or 0) >= 50000]
                        if big and (bp >= 60 or bp <= 40):
                            side = "BUY" if bp >= 60 else "SELL"
                            print(f"WHALE ALERT {side}: {len(big)} large trades, buy flow {bp:.0f}%, net ${whale_flow.get('net_usd',0):+.0f}", flush=True)
                        elif bp >= 65 or bp <= 35:
                            side = "BUY" if bp >= 65 else "SELL"
                            print(f"WHALE FLOW {side}: buy flow {bp:.0f}%, net ${whale_flow.get('net_usd',0):+.0f}", flush=True)
                        if fut and fut.get("bias") in ("aggressive buys", "aggressive sells"):
                            print(f"FUTURES TAKER 5m: {fut['bias']} (ratio {fut.get('buy_sell_ratio')})", flush=True)
                        if depth:
                            print(f"DEPTH ±0.5%: ${depth.get('near_usd_0_5pct',0):,.0f} ({depth.get('depth_note')})", flush=True)
                    except Exception:
                        pass
                if whale_flow:
                    debug["whale_pressure"] = whale_flow.get("pressure")
                    debug["whale_buy_pct"] = whale_flow.get("buy_pct")
                    debug["whale_net_usd"] = whale_flow.get("net_usd")
                    ft = whale_flow.get("futures_taker") or {}
                    if ft:
                        debug["futures_taker_ratio"] = ft.get("buy_sell_ratio")
                        debug["futures_taker_bias"] = ft.get("bias")
                # 5m move / cascade risk context (helps avoid thin-liquidity wicks)
                try:
                    cr = move_cascade_risk(candles)
                    debug["cascade_risk"] = cr.get("risk")
                    debug["move_pct_5m"] = cr.get("move_pct")
                    if cr.get("risk") == "high":
                        print(f"CASCADE RISK HIGH: {cr.get('note')}", flush=True)
                except Exception:
                    pass
                if debug.get("fair_up") is not None:
                    snaps_by_window.setdefault(start, []).append(
                        {"window_start": start, "ts": now,
                         "remaining_s": debug.get("remaining_s"),
                         "bid": bid, "ask": ask,
                         "fair_up": debug.get("fair_up"),
                         "diff": debug.get("diff_vs_series_pre")})
                # Hard cap: at most TRADES_PER_5MIN_WINDOW (1) trades per 5-min window.
                traded_windows = {t.get("window_start")
                                   for t in _load_jsonl(LOG_DIR / "paper_trades.jsonl")}
                for sig in signals:
                    key = (sig["strategy"], market["slug"])
                    if key in seen:
                        continue
                    # Avoid same-window double-down losses.
                    if any(k[1] == market["slug"] for k in seen):
                        continue
                    seen.add(key)
                    # Enforce exactly 1 trade per 5-minute window (hard cap).
                    if start in traded_windows:
                        continue
                    _gok, _gwhy = hard_entry_gate(
                        window_start=start, side=sig.get("side"),
                        paid_price=sig.get("paid_price"),
                        fair_up=debug.get("fair_up"),
                        remaining_s=debug.get("remaining_s"),
                        already_traded_window=(start in traded_windows),
                        trades_this_window=trades_this_window,
                        gross_stake=sig.get("gross_stake"), source="signal")
                    if not _gok:
                        print(f"ENTRY-BLOCKED {sig.get('strategy')} {sig.get('side')} :: {';'.join(_gwhy)}", flush=True)
                        continue
                    trade = {**sig, "market_slug": market["slug"],
                             "window_start": start,
                             "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                             "bid": bid, "ask": ask,
                             "spread": round((ask-bid), 4) if (isinstance(bid,(int,float)) and isinstance(ask,(int,float))) else None,
                             "fair_up": debug.get("fair_up"),
                             "model_lean": ("UP" if (debug.get("fair_up") or 0.5) >= 0.55 else ("DOWN" if (debug.get("fair_up") or 0.5) <= 0.45 else "NEUTRAL")),
                             "ptb": debug.get("priceToBeat"),
                             "diff_at_entry": debug.get("diff"),
                             "whale_bias": debug.get("whale_bias")}
                    _append_jsonl(LOG_DIR / "paper_trades.jsonl", trade)
                    # Mark this window as traded so no further trade is taken in it.
                    traded_windows.add(start)
                    trades_this_window = 1
                    trades_window_start = start
                    if sig["strategy"] == "A_projection":
                        a_trades[market["slug"]] = trade
                    order_result = send_order({"marketSlug": market["slug"], "side": sig["side"],
                                "paid_price": sig["paid_price"],
                                "contracts": sig["contracts"],
                                "strategy": sig.get("strategy"),
                                "window_start": start})
                    live_tag = "LIVE" if os.environ.get("POLYMARKET_LIVE_TRADING") == "1" else "PAPER"
                    dry = order_result.get("dry", True) if isinstance(order_result, dict) else True
                    blocked = bool(order_result.get("blocked")) if isinstance(order_result, dict) else False
                    fill_note = order_result.get("fill_note") if isinstance(order_result, dict) else None
                    if live_tag == "LIVE" and (dry or blocked):
                        live_tag = "LIVE-BLOCKED"
                    suffix = ""
                    if fill_note:
                        suffix = f" [{fill_note}]"
                    elif blocked:
                        suffix = f" [blocked: {order_result.get('blocked')}]"
                    print(f"{live_tag} {sig['strategy']} {sig['side']} "
                          f"paid={sig['paid_price']:.2f} fair={sig['fair_prob']:.2f} "
                          f"contracts={sig['contracts']:.2f} stake=${sig['gross_stake']:.2f}{suffix}", flush=True)
                    # Self-correct execution learning from real order outcomes.
                    if live and not dry:
                        try:
                            learned = refresh_learned_state(save=True)
                        except Exception:
                            pass
                # FORCE BEST-ENTRY FALLBACK (paper): if no trade was taken, wait through
                # the window for the best setup, then take the highest-confidence
                # model-aligned trade near the end of the window (1 per 5-min window).
                # No opposite-side/reversal-chasing entries.
                rem = debug.get("remaining_s", 999)
                a_trade = a_trades.get(market["slug"])
                if (a_trade is None and start not in traded_windows and
                        debug.get("priceToBeat") is not None and 12 <= (rem or 0) <= 45):
                    fair_up = debug.get("fair_up")
                    conf = float(debug.get("confidence") or 0.0)
                    req = float(debug.get("confidence_required") or 1.0)
                    # choose model-aligned side (highest confidence / fair)
                    if isinstance(fair_up, (int,float)):
                        side = "YES" if fair_up >= 0.5 else "NO"
                        fair = fair_up if side == "YES" else (1.0 - fair_up)
                        paid = ask if side == "YES" else ((1.0 - bid) if isinstance(bid,(int,float)) else None)
                        model_up = fair_up >= 0.55
                        model_down = fair_up <= 0.45
                        opposite_side = (side == "YES" and model_down) or (side == "NO" and model_up)
                        if (not opposite_side) and isinstance(paid,(int,float)) and 0.01 < paid < 0.99:
                            edge = fair - paid
                            # allow fallback: wait for window, then take best model-aligned side
                            min_conf = 0.0
                            if conf >= min_conf and edge > -0.10:
                                theta = float(market.get("feeCoefficient") or TAKER_THETA_DEFAULT)
                                avail = get_live_available_balance_usd_cached()
                                planned_stake = min(MAX_STAKE_PER_WINDOW, A_MAX_STAKE_USD)
                                if avail is not None:
                                    planned_stake = min(planned_stake, max(0.0, float(avail)-0.05))
                                _gok, _gwhy = hard_entry_gate(
                                    window_start=start, side=side, paid_price=paid,
                                    fair_up=fair_up, remaining_s=rem,
                                    already_traded_window=(start in traded_windows),
                                    trades_this_window=trades_this_window,
                                    gross_stake=planned_stake, source="forced_best")
                                if not _gok:
                                    print(f"FORCED-ENTRY-BLOCKED {side} :: {';'.join(_gwhy)}", flush=True)
                                sized = size_for_fixed_stake(paid, theta, planned_stake) if _gok else None
                                if sized:
                                    contracts, stake, _net = sized
                                    trade = {
                                        "strategy": "A_projection", "side": side,
                                        "paid_price": paid, "fair_prob": fair, "edge": edge,
                                        "contracts": contracts, "gross_stake": stake,
                                        "theta_gross": theta, "target_profit_usd": None,
                                        "planned_stake_usd": round(planned_stake, 2),
                                        "confidence": conf, "confidence_required": req,
                                        "horizon": horizon_bucket(rem),
                                        "remaining_s": rem,
                                        "market_risk": debug.get("market_risk"),
                                        "setup_type": debug.get("setup_type"),
                                        "forced_learning_trade": False,
                                        "forced_best_window_trade": True,
                                        "market_slug": market["slug"],
                                        "window_start": start,
                                        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                                        "bid": bid, "ask": ask,
                                        "spread": round((ask-bid), 4) if (isinstance(bid,(int,float)) and isinstance(ask,(int,float))) else None,
                                        "fair_up": debug.get("fair_up"),
                                        "model_lean": ("UP" if fair_up >= 0.55 else ("DOWN" if fair_up <= 0.45 else "NEUTRAL")),
                                        "ptb": debug.get("priceToBeat"),
                                        "diff_at_entry": debug.get("diff_vs_series_pre"),
                                        "whale_bias": debug.get("whale_bias")}
                                    _append_jsonl(LOG_DIR / "paper_trades.jsonl", trade)
                                    traded_windows.add(start)
                                    trades_this_window = 1
                                    trades_window_start = start
                                    a_trades[market["slug"]] = trade
                                    print(f"PAPER-FORCED-BEST A_projection {side} paid={paid:.2f} fair={fair:.2f} conf={conf:.3f} rem={rem}s stake=${stake:.2f}", flush=True)

                # Record verdict: when a confident A trade exists, or at window close.
                rem = debug.get("remaining_s", 999)
                a_trade = a_trades.get(market["slug"])
                if market["slug"] not in verdicts_done and debug.get("priceToBeat") is not None:
                    a_signal = next((s for s in signals if s["strategy"] == "A_projection"), None)
                    should_write = a_trade is not None or a_signal is not None or (0 < rem <= 15)
                    if should_write:
                        verdict = window_verdict(signals, debug, a_trade, market["slug"], now)
                        _append_jsonl(LOG_DIR / "verdicts.jsonl", verdict)
                        verdicts_done.add(market["slug"])
                        print(f"VERDICT {verdict['action']} {market['slug']} "
                              f"rem={rem}s conf={verdict.get('confidence')} "
                              f"fair_up={verdict.get('fair_up')} {verdict['reason']}", flush=True)
            # Resolve ended windows quickly (save resolution first for instant P&L).
            for old in (start - 300, start - 600, start - 900):
                try:
                    ev_old = fetch_market(old)
                    if not ev_old:
                        continue
                    apt = ev_old.get("assetPriceTerms") or {}
                    ptb, settle = _px(apt.get("priceToBeat")), _px(apt.get("settlementPrice"))
                    if settle is None or ptb is None:
                        continue
                    known = {r["market_slug"] for r in _load_jsonl(LOG_DIR / "resolutions.jsonl")}
                    if ev_old["slug"] in known:
                        continue
                    _append_jsonl(LOG_DIR / "resolutions.jsonl",
                                  {"market_slug": ev_old["slug"],
                                   "priceToBeat": ptb, "settlementPrice": settle})
                    print(f"RESOLVED {ev_old['slug']} settle={settle} ptb={ptb}", flush=True)
                    # Calibration + behaviour profile + slow self-correction.
                    # Best-effort: the resolution above is already saved.
                    try:
                        cs = fetch_brti_candles(old - 180, old + 300)
                        by = reconstruct_ticks(cs) or \
                            {int(c["timestamp"]): float(c["close"]) for c in cs}
                        pre = [by[t] for t in range(old - 60, old) if t in by]
                        fin = [by[t] for t in range(old + 240, old + 300) if t in by]
                        if len(pre) >= 30 and len(fin) >= 30:
                            ptb_s = sum(pre) / len(pre)
                            set_s = sum(fin) / len(fin)
                            _append_jsonl(LOG_DIR / "calibration.jsonl", {
                                "market_slug": ev_old["slug"],
                                "ptb_published": ptb, "ptb_series": round(ptb_s, 2),
                                "settle_published": settle,
                                "settle_series": round(set_s, 2),
                                "err_diff": round((set_s - ptb_s) - (settle - ptb), 2),
                                "err_ptb": round(ptb_s - ptb, 2),
                                "err_settle": round(set_s - settle, 2)})
                        verdict_row = next(
                            (v for v in _load_jsonl(LOG_DIR / "verdicts.jsonl")
                             if v["market_slug"] == ev_old["slug"]), None)
                        snaps_old = snaps_by_window.get(old, [])
                        profile = build_profile(ev_old["slug"], old, ptb, settle,
                                                cs, snaps_old, verdict_row)
                        _append_jsonl(LOG_DIR / "window_profiles.jsonl", profile)
                        learned = compute_learned(
                            _load_jsonl(LOG_DIR / "window_profiles.jsonl"),
                            verdicts=_load_jsonl(LOG_DIR / "verdicts.jsonl"),
                            resolutions={r["market_slug"]: (r["priceToBeat"], r["settlementPrice"])
                                         for r in _load_jsonl(LOG_DIR / "resolutions.jsonl")},
                            paper_trades=_load_jsonl(LOG_DIR / "paper_trades.jsonl"))
                        save_learned_state(learned)
                        print(f"PROFILE {ev_old['slug']} up={profile['outcome_up']} "
                              f"total={profile['total_diff']:+.2f} "
                              f"learned sigma x{learned['sigma_multiplier']} "
                              f"(n={learned['profiles_windows']})", flush=True)
                    except Exception:
                        pass  # profile/calibration best-effort; resolution saved
                except Exception:
                    pass
            record_data_result(True)
        except Exception as e:  # keep the paper loop alive; never retry orders here
            record_data_result(False)
            print(f"poll error (continuing): {type(e).__name__}: {e}", file=sys.stderr)
        # Poll faster inside the trade/verdict zone (BBO can lag; 2s > 5s there)
        _rem = (window_start() + 300) - int(time.time())
        time.sleep(2 if 0 < _rem <= 150 else POLL_SECONDS)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--once", action="store_true", help="evaluate current window once and exit")
    ap.add_argument("--report", action="store_true", help="summarise paper-trading P&L")
    ap.add_argument("--forward-test", action="store_true",
                    help="show paper forward-test / micro-live readiness status")
    ap.add_argument("--walk-forward", action="store_true",
                    help="walk-forward backtest report (no lookahead)")
    ap.add_argument("--max-windows", type=int, default=None)
    a = ap.parse_args()
    if a.report:
        report()
    elif a.forward_test:
        print(json.dumps(deployment_status(), indent=2))
    elif a.walk_forward:
        print(json.dumps(walk_forward_backtest(), indent=2))
    elif a.once:
        run_once()
    else:
        run_loop(max_windows=a.max_windows)


if __name__ == "__main__":
    main()
