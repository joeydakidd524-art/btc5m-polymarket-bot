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
- Taker fee = theta * C * p * (1-p). API promo thru 2026-12-31: theta 0.0695
  with 70% of taker fees rebated (net theta = gross * 0.30). The market object
  also carries feeCoefficient; we size conservatively with the gross rate
  from the market when present and credit the rebate only in paper P&L.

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
import json
import math
import os
import statistics
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent
LOG_DIR = BASE / "logs"
STOP_FILE = BASE / "STOP"
GATEWAY = "https://gateway.polymarket.us/v1"

# ---- enforced parameter table (change here, nowhere else) ----
TARGET_PROFIT = 1.00            # USD profit targeted per winning trade
MAX_STAKE_PER_WINDOW = 5.00     # USD max gross stake (price*qty + gross fee)
MAX_CONTRACTS = 100.0
MIN_EDGE = 0.08                 # fair_prob - ask(paid) must exceed this
TRADE_REMAINING_MIN = 20        # seconds left: open trade zone at 130s left
TRADE_REMAINING_MAX = 130
MIN_ABS_DIFF_FRAC = 0.0002      # min |proj - baseline| as fraction of priceToBeat
MIN_SIGMA_PROJ = 3.00           # USD floor for projected-settlement sigma
REBATE_KEEP = 0.30              # pay 30% of gross taker fee during 70% rebate promo
POLL_SECONDS = 5
CHEAP_YES_MAX_ASK = 0.40        # strategy B trigger (docs example rule)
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


def fetch_market(start):
    event_slug, _ = slugs_for(start)
    d = http_get_json(f"{GATEWAY}/events/slug/{event_slug}")
    ev = d.get("event") or {}
    markets = ev.get("markets") or []
    return markets[0] if markets else None


def fetch_bbo(market_slug):
    d = http_get_json(f"{GATEWAY}/markets/{urllib.parse.quote(market_slug)}/bbo")
    md = d.get("marketData") or {}
    return _px(md.get("bestBid")), _px(md.get("bestAsk"))


def fetch_brti_candles(frm, to):
    q = urllib.parse.urlencode(
        {"assets": "crypto:btc", "from": int(frm), "to": int(to),
         "bucket": "ASSET_PRICE_BUCKET_1S"})
    d = http_get_json(f"{GATEWAY}/asset-prices/history?{q}")
    series = d.get("series") or []
    if not series:
        return []
    return series[0].get("candles") or []


# ---- pure math (unit-tested) ----

def fee_per_contract(price_paid, theta_gross, rebate=False):
    theta = theta_gross * (REBATE_KEEP if rebate else 1.0)
    return theta * price_paid * (1.0 - price_paid)


def size_for_target(price_paid, theta_gross):
    """Contracts so a win nets ~TARGET_PROFIT after net fees.

    Returns (contracts, gross_stake) or None if the $1 target would
    breach MAX_STAKE_PER_WINDOW / MAX_CONTRACTS at this price.
    """
    if price_paid is None or not (0.0 < price_paid < 1.0):
        return None
    win_pc = 1.0 - price_paid - fee_per_contract(price_paid, theta_gross, rebate=True)
    if win_pc <= 0:
        return None
    contracts = TARGET_PROFIT / win_pc
    if contracts > MAX_CONTRACTS:
        return None
    gross_stake = contracts * price_paid + contracts * fee_per_contract(
        price_paid, theta_gross, rebate=False)
    if gross_stake > MAX_STAKE_PER_WINDOW:
        return None
    return contracts, gross_stake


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


def project_settlement(candles, start, now):
    """Project settlement from BRTI candles. Returns dict or None.

    Baseline uses the series' own pre-window minute average (bias vs the
    published priceToBeat cancels); published priceToBeat is checked for
    sign agreement by the caller.
    """
    closes = {int(c["timestamp"]): float(c["close"]) for c in candles}
    if not closes:
        return None
    pre = [closes[t] for t in range(start - 60, start) if t in closes]
    if len(pre) < 30:
        return None
    series_pre_avg = sum(pre) / len(pre)
    end = start + 300
    locked = [closes[t] for t in range(end - 60, min(now, end)) if t in closes]
    current = closes[max(closes)]
    k = 60 - len(locked)
    proj = (sum(locked) + current * k) / 60.0
    # 1s sigma from recent consecutive diffs (series is smoothed -> floor applied later)
    ts_sorted = sorted(closes)
    diffs = [closes[b] - closes[a] for a, b in zip(ts_sorted, ts_sorted[1:])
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
    }


def yes_price_for(intent_side, paid_price):
    """Polymarket US v1: price.value is always the YES price."""
    return paid_price if intent_side == "YES" else 1.0 - paid_price


# ---- order funnel: the ONLY path that can submit (dry unless operator opts in) ----

def send_order(order, client=None, log_path=None):
    """order: dict with marketSlug, side ('YES'/'NO'), paid_price, contracts.

    Dry by default: logs and returns a fake id, never touches the network
    for order submission. Live path (only when the operator has set
    POLYMARKET_LIVE_TRADING=1 and provided env keys) previews then creates
    a limit IOC via the official SDK. Agents must never run the live path;
    tests pass a fake client and never set the env flag.
    """
    record = {**order, "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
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
        }
        _append_jsonl(log_path or (LOG_DIR / "orders.jsonl"), record)
        return {"id": "DRY-<not-sent>", "dry": True}
    # Live branch: operator-run only. Keys read from env, never printed/logged.
    if client is None:
        from polymarket_us import PolymarketUS  # lazy: dry/paper needs no SDK
        client = PolymarketUS(key_id=os.environ["POLYMARKET_KEY_ID"],
                              secret_key=os.environ["POLYMARKET_SECRET_KEY"])
    sdk_order = {
        "marketSlug": order["marketSlug"],
        "intent": ("ORDER_INTENT_BUY_LONG" if order["side"] == "YES"
                   else "ORDER_INTENT_BUY_SHORT"),
        "type": "ORDER_TYPE_LIMIT",
        "price": {"value": f"{yes_price_for(order['side'], order['paid_price']):.4f}",
                  "currency": "USD"},
        "quantity": order["contracts"],
        "tif": "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL",
        "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC",
    }
    client.orders.preview({"request": sdk_order})  # preview before create
    resp = client.orders.create(sdk_order)
    record["dry"] = False
    record["order_id"] = resp.get("id")
    _append_jsonl(log_path or (LOG_DIR / "orders.jsonl"), record)
    return resp


# ---- persistence / logging ----

def _append_jsonl(path, row):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.write(json.dumps(row) + "\n")


def _load_jsonl(path):
    path = Path(path)
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]


def evaluate_window(start, market, bid, ask, candles, now):
    """Pure-ish decision for one poll. Returns (signals, debug_dict)."""
    apt = market.get("assetPriceTerms") or {}
    ptb = _px(apt.get("priceToBeat"))
    theta = float(market.get("feeCoefficient") or 0.0695)
    end = start + 300
    remaining = end - now
    debug = {"remaining_s": remaining, "bid_yes": bid, "ask_yes": ask,
             "priceToBeat": ptb, "theta_gross": theta}
    proj = project_settlement(candles, start, now) if candles else None
    signals = []
    if ptb is None or proj is None:
        debug["reason"] = "no priceToBeat or no BRTI candles yet"
        return signals, debug
    debug.update(proj)
    min_abs_diff = max(1.0, MIN_ABS_DIFF_FRAC * ptb)
    sigma = max(proj["sigma_projected_raw"], MIN_SIGMA_PROJ)
    diff = proj["diff_vs_series_pre"]
    z = diff / sigma if sigma > 0 else 0.0
    fair_up = norm_cdf(z)
    debug.update({"sigma_used": sigma, "z": z, "fair_up": fair_up,
                  "min_abs_diff": min_abs_diff,
                  "diff_vs_published_ptb": proj["projected_settlement"] - ptb})

    # Strategy A: settlement projection, last TRADE_REMAINING_MAX..MIN seconds
    if TRADE_REMAINING_MIN <= remaining <= TRADE_REMAINING_MAX:
        sides = []
        if ask is not None:
            sides.append(("YES", fair_up, ask))
        if bid is not None:
            sides.append(("NO", 1.0 - fair_up, 1.0 - bid))  # NO ask = 1 - YES bid
        for side, fair, paid in sides:
            edge = fair - paid
            agree = (diff > 0) == (proj["projected_settlement"] - ptb > 0)
            if (edge >= MIN_EDGE and abs(diff) >= min_abs_diff
                    and agree and paid <= 0.85):
                sized = size_for_target(paid, theta)
                if sized:
                    contracts, stake = sized
                    signals.append({
                        "strategy": "A_projection", "side": side,
                        "paid_price": paid, "fair_prob": fair, "edge": edge,
                        "contracts": contracts, "gross_stake": stake,
                        "theta_gross": theta})
                else:
                    debug[f"skip_{side}"] = "size_for_target($1) exceeds stake cap"
    # Strategy B: docs example cheap YES
    if ask is not None and ask <= CHEAP_YES_MAX_ASK and remaining >= 30:
        sized = size_for_target(ask, theta)
        if sized:
            contracts, stake = sized
            signals.append({
                "strategy": "B_cheap_yes", "side": "YES", "paid_price": ask,
                "fair_prob": fair_up, "edge": fair_up - ask,
                "contracts": contracts, "gross_stake": stake,
                "theta_gross": theta})
    return signals, debug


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
              f"net P&L (after 70% rebate) ${pnl:+.2f}  "
              f"gross-fee P&L ${sum(t['pnl_gross_fee'] for t in rows):+.2f}")
    if not done:
        print("No resolved paper trades yet — run the bot (dry) across windows first.")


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
    bid, ask = fetch_bbo(market["slug"])
    candles = fetch_brti_candles(start - 60, now)
    signals, debug = evaluate_window(start, market, bid, ask, candles, now)
    print(json.dumps(debug, indent=2, default=str))
    print(f"signals this poll: {signals or 'none'}")
    return signals, debug


def run_loop(max_windows=None):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    seen = {(t["strategy"], t["market_slug"])
            for t in _load_jsonl(LOG_DIR / "paper_trades.jsonl")}
    windows_done = 0
    cur_start = None
    print("BTC 5m paper bot running DRY (no live orders will be sent). "
          "Ctrl-C to stop.")
    while True:
        if STOP_FILE.exists():
            print("STOP file present — halting.")
            return
        start = window_start()
        if cur_start != start:
            cur_start = start
            windows_done += 1
            if max_windows and windows_done > max_windows:
                return
        try:
            market = fetch_market(start)
            if market and market.get("status") == "MARKET_STATUS_OPEN":
                now = int(time.time())
                bid, ask = fetch_bbo(market["slug"])
                candles = fetch_brti_candles(start - 60, now)
                signals, debug = evaluate_window(start, market, bid, ask, candles, now)
                for sig in signals:
                    key = (sig["strategy"], market["slug"])
                    if key in seen:
                        continue
                    seen.add(key)
                    trade = {**sig, "market_slug": market["slug"],
                             "window_start": start,
                             "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))}
                    _append_jsonl(LOG_DIR / "paper_trades.jsonl", trade)
                    send_order({"marketSlug": market["slug"], "side": sig["side"],
                                "paid_price": sig["paid_price"],
                                "contracts": sig["contracts"]})
                    print(f"PAPER {sig['strategy']} {sig['side']} "
                          f"paid={sig['paid_price']:.2f} fair={sig['fair_prob']:.2f} "
                          f"contracts={sig['contracts']:.2f} stake=${sig['gross_stake']:.2f}")
            # resolve windows that ended ~75s ago
            old = start - 300
            ev_old = fetch_market(old)
            if ev_old:
                apt = ev_old.get("assetPriceTerms") or {}
                ptb, settle = _px(apt.get("priceToBeat")), _px(apt.get("settlementPrice"))
                if settle is not None and ptb is not None:
                    known = {r["market_slug"] for r in
                             _load_jsonl(LOG_DIR / "resolutions.jsonl")}
                    if ev_old["slug"] not in known:
                        _append_jsonl(LOG_DIR / "resolutions.jsonl",
                                      {"market_slug": ev_old["slug"],
                                       "priceToBeat": ptb, "settlementPrice": settle})
        except Exception as e:  # keep the paper loop alive; never retry orders here
            print(f"poll error (continuing): {type(e).__name__}: {e}", file=sys.stderr)
        time.sleep(POLL_SECONDS)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--once", action="store_true", help="evaluate current window once and exit")
    ap.add_argument("--report", action="store_true", help="summarise paper-trading P&L")
    ap.add_argument("--max-windows", type=int, default=None)
    a = ap.parse_args()
    if a.report:
        report()
    elif a.once:
        run_once()
    else:
        run_loop(max_windows=a.max_windows)


if __name__ == "__main__":
    main()
