# BTC 5-minute Polymarket US bot — paper first

Built for **one market only**: Polymarket US `BTC Up or Down 5m`.
Dry-run by default. This code has never placed a live order.

## Share as a live web app (no app store, $0)

1. Open: https://render.com/deploy?repo=https://github.com/joeydakidd524-art/btc5m-polymarket-bot
2. Click **Deploy** (free plan).
3. Share your Render URL (example: `https://btc5m-polymarket-bot.onrender.com`). Anyone can open it on phone/desktop and "Add to Home Screen".

The live page shows charts/numbers from that hosted server. (Free Render services may sleep when idle; first open can take ~30-60s.)

## Connect Polymarket API key on Render (real trading) — step by step

> **Safety first**
> - Use a **trade-only** Polymarket API key with **withdrawals disabled**.
> - Never put the secret in GitHub, `render.yaml`, the APK, or the app UI.
> - If a secret was shared in chat/screenshots, **revoke/rotate it first**.
> - Live mode places **real-money** orders. Start small.

### Step by step (Render)
1. Go to **https://dashboard.render.com** and log in.
2. Click your service name: **btc5m-polymarket-bot**.
3. In the left menu, click **Environment**.
4. Click **Add Environment Variable** (or **Edit**) and add these one by one:

   | Key | Value |
   |---|---|
   | `POLYMARKET_KEY_ID` | your Polymarket API key id |
   | `POLYMARKET_SECRET_KEY` | your Polymarket secret (keep private) |
   | `POLYMARKET_LIVE_TRADING` | `1` (enables real orders) |
   | `POLYMARKET_MICRO_LIVE_CONFIRMED` | `1` (required safety confirmation) |
   | `POLYMARKET_MICRO_LIVE_MAX_STAKE_USD` | `5` (recommended cap) |
   | `POLYMARKET_MICRO_LIVE_MAX_TRADES` | `100` (recommended cap) |

5. Click **Save Changes**. Render will redeploy the service.
6. Wait until deploy status is **Live**.
7. Open your app URL (example: `https://btc5m-polymarket-bot.onrender.com`).
8. Open **Settings** in the app and confirm it shows:
   - `Polymarket API key: Configured (hidden)`
   - `Live trading: ENABLED (real orders)`
9. Press the top-right bot button to turn the bot **ON**.

### Important
- The app never shows your secret. It only shows "configured/not configured".
- To go back to paper-only: set `POLYMARKET_LIVE_TRADING` to `0` (or remove it) and redeploy.
- The bot/server must be restarted/redeployed after env var changes (Render redeploy does this).
- For local use, copy `.env.example` to `.env`, fill values, run `pip install polymarket-us`, then start `python3 app_server.py`. (`.env` is gitignored.)

## Extracted facts (docs.polymarket.us, verified live 2026-12-28)

| Item | Value |
|---|---|
| Event slug | `btc-updown-5m-YYYY-MM-DD-HHMMz` (UTC window start) |
| Market slug | `cpc-btc-updown-5m-YYYY-MM-DD-HHMMz` |
| Pays | YES $1 if settlement ≥ priceToBeat, else $0 (tie → Up/YES) |
| priceToBeat | Mean of 60 BRTI 1-second prices in the minute **before** open |
| Settlement | Mean of 60 BRTI 1-second prices in the **last minute** of the window |
| Index | CF Benchmarks BRTI (same prices via `/v1/asset-prices/history?assets=crypto:btc&bucket=ASSET_PRICE_BUCKET_1S`) |
| Tick / min qty | $0.01 / 0.01 contracts |
| Trading | 24/7; Thu 6–8am ET maintenance cancels orders, API 503 |
| Taker fee | `θ × C × p × (1−p)` (Polymarket US crypto taker). Theta is tiered `0.11` down to `0.0695`; the bot prefers the market's `feeCoefficient` and falls back to `POLYMARKET_TAKER_THETA_DEFAULT` (default `0.0695`). Rebate is configurable: default API promo `70%` through 2026-12-31 (`POLYMARKET_TAKER_REBATE_PCT=0.70`, net keep `30%`); manual taker tiers are `3%`–`30%` by qualifying volume. Bot sizes with gross fee, credits rebate only in P&L. |
| Public data | `gateway.polymarket.us`: `/events/slug/{slug}`, `/markets/{slug}/bbo`, `/asset-prices/history` — no keys |
| Live orders | `api.polymarket.us`, SDK `polymarket-us` (PyPI), keys `POLYMARKET_KEY_ID` / `POLYMARKET_SECRET_KEY` from polymarket.us/developer. **No sandbox — every order is real money** |

Exact-chart reconstruction (verified live): every 1S asset-price candle has
open=high=low=close with tickCount=60 — the close is a **trailing 60-tick
mean** of BRTI, not the tick itself, so raw candle averages deviate from
published stamps by up to ~$35 in fast moves. The bot reconstructs the exact
ticks via `x[t] = 60·(M[t] − M[t−1]) + x[t−60]`; the unknown initialisation
constant cancels against the published priceToBeat. Live calibration
(`logs/calibration.jsonl`) shows settlement-diff error **0.00** on
reconstructed windows vs −$29/+$37 before. Quotes come from the dedicated
`/bbo` endpoint (the quotes embedded in the event payload are a
start-of-window snapshot and go stale — verified live).

## The $1-per-5-minutes math (read this before going live)

Targeting **$1 profit on a win**:

| Paid price | Contracts for $1 win | Stake at risk if it loses |
|---|---|---|
| $0.20 | ~1.3 | ~$0.27 |
| $0.50 | ~2.0 | ~$1.02 |
| $0.80 | ~5.1 | ~$4.10 |
| $0.90 | ~10.2 | ~$9.20 → **skipped** by the $5 cap |

So at the $5/window cap the bot only takes $1-target trades at prices ≲0.80.
**No strategy can guarantee $1 every 5 minutes** ($288/day). What this bot
does instead: only trades when its estimated true probability beats the ask
by ≥8¢ after fees, sizes to $1 profit, risks at most $5/window, one trade
per strategy per window, never doubles down. Losing windows lose the stake.

## Strategies (both paper-logged, neither assumed profitable)

- **A — settlement projection** (last 130s→20s): projects the settlement
  average from locked final-minute BRTI ticks + current price, converts the
  distance vs baseline into a probability (random-walk sigma, $3 floor),
  buys YES or NO only if `fair − ask ≥ 0.08`, |diff| ≥ ~0.02% of BTC price,
  published/series baselines agree on sign, price ≤ 0.85.
- **B — cheap YES** (docs quickstart example rule): buys YES when ask ≤ $0.40.
- **C — cheap NO** (mirror of B on the NO side): buys NO when `1 − bid` ≤ $0.40.
- **D — fade** (contrarian probe): when |z| ≥ 2.0 (projection stretched
  beyond the behavior sigma), bets the *opposite* of the stretched
  direction (z > 0 → NO; z < 0 → YES). No edge gate — it is an aggressive
  probe to gather evidence; the paper record shows whether it helps.
- **F — vol gate**: strategy A and D are skipped while the current 1s
  vol (stdev of the last 60 candle diffs) exceeds 2× the median vol of
  the series; B and C (pure price triggers) are not gated.

Run all in paper for **200+ windows**, then `python3 btc5m_bot.py --report`
and only consider live if a strategy's net P&L after fees is positive with
a real sample. Expect A to be very selective; B/C may lose — that is the
point of testing cheaply.

## Data coverage (informational)

The app/API surface each data category mapped onto a real source:
OHLCV → asset-price 1s candles (`/v1/asset-prices/history`),
Liquidity → BBO quotes (`/v1/markets/{slug}/bbo`), Token metadata →
event/market metadata, Transactions (whale detection) → Binance public
data mirror (`https://data-api.binance.vision/api/v3/trades?symbol=BTCUSDT`).
Holder data (copy trading) has no public source, so it is reported
unavailable.

Whale watch: `/api/status` and `/api/report` include a `whales` block —
recent BTC spot trades (last 50) from the Binance mirror, with whale flags
(qty > 3× median) and the median qty. The app shows a "Whale watch" card.

## Run it (dry / paper — no keys, no SDK needed)

```bash
cd btc5m-polymarket-bot
python3 btc5m_bot.py --once      # one keyless check of the current window
python3 btc5m_bot.py             # paper loop, polls every 5s, logs to logs/
python3 btc5m_bot.py --report    # paper P&L per strategy
python3 -m unittest -v           # sizing/projection/dry-funnel tests (fake client)
touch STOP                       # kill switch: halts new paper trades
```

Logs: `logs/paper_trades.jsonl`, `logs/resolutions.jsonl`, `logs/orders.jsonl` (dry would-sends).

## Android app (APK)

Installable Android app (`BTC 5m Bot`, package `com.btc5mpaperbot.app`) wrapping
the dashboard below in a WebView. It bundles the page and talks to the local
bot server at `http://127.0.0.1:8765` — so `app_server.py` still needs to be
running in Termux (one command: `cd ~/projects/btc5m-polymarket-bot && python3 app_server.py`)
for live data. If it isn't, the app opens and tells you exactly that.

```bash
sh android-app/build-apk.sh   # -> android-app/build-local/BTC5mBot-debug.apk
```

Debug-signed sideload APK for this device (same javac/aapt2/d8 pipeline as
AMGPICKZ); install by tapping the APK, or from `/sdcard/Download/BTC5mBot.apk`
after a build. Updates install over the previous build (same signing key in
`android-app/build-local/debug.keystore` — keep that file with the project).

## Signals (every window)

At **0:35 remaining** the bot locks one verdict per 5-minute window —
`BUY_UP`, `BUY_DOWN`, or `NO_TRADE` with a reason — logged to
`logs/verdicts.jsonl` and shown in the app's signal card + history, every
window, whether or not a paper trade fired. An earlier entry whose side the
current projection rates below 50% at lock is **invalidated** (no signal).
Trade verdicts carry entry price, max pay, fair %, edge, contracts and stake
for the $1 target, plus `entry_still_valid` if the price already ran away.
The app fires a phone notification (native Android notification in the APK,
browser notification in the PWA) and vibration on each new verdict —
allow notifications when the app asks.

## Self-correction (steady record, slow learning)

Every resolved window appends one behaviour profile to
`logs/window_profiles.jsonl` (segment averages/diffs of the exact ticks,
ranges per minute, 1s vol, direction flips, time above priceToBeat,
excursions, the eventual winner's ask at 130/90/65/35/15s remaining from
live bid/ask snapshots, and the lock-time forecast error). From that record
`logs/learned.json` recomputes two corrections — deliberately slow and
sample-gated so the bot cannot overthink noise:

- **Sigma multiplier** — EMA (5%/window) of |lock error|/sigma, clamped
  [0.7, 1.8], inactive (×1.0) below 30 samples.
- **Fair-probability buckets** — empirical UP rate per 0.1 fair bucket,
  shrunk toward the model; applied only at ≥50 samples per bucket.

Stake caps, the $1 target, and the 8¢ edge floor never change automatically.
The app's **Market learning** card shows profile count, correction state,
volatility regimes, final-minute continuation rate, winner-ask lag, and
bucket calibration. `python3 btc5m_bot.py --report` prints the same summary.

## Mobile app (PWA)

```bash
python3 app_server.py            # serves the app on http://127.0.0.1:8765
```

Open that address in this phone's browser, then **Install app** (or browser menu →
Add to Home screen). Screens: live 5-minute window (countdown, BRTI vs
priceToBeat, projected settlement, fair %, bid/ask, chart, current signal),
paper results per strategy + recent trades, bot Start/Stop (STOP kill switch,
two-tap confirm), and the read-only settings table.

Notes:

- **Live self-refresh / background resume:** `app_server.py` refreshes the
  current window every ~2 s on its own (even with no client polling), never
  caches across a 5m window rollover, and pushes snapshots over
  `GET /api/stream` (SSE). The dashboard ticks its countdown from the server
  clock locally, rolls to the new window automatically, and uses a
  timeout-guarded poll watchdog as SSE fallback. On Android, leaving the app
  pauses WebView timers (`pauseTimers()`); `MainActivity.onResume()` calls
  `window.btc5mResume()` to force an immediate fresh snapshot and reconnect
  the stream (reloading the page for older APKs), so returning to the app
  never leaves you staring at the chart from the window you left.
- The server binds to `127.0.0.1` only — same phone. `BOT_APP_HOST=0.0.0.0`
  exposes it on your LAN with **no authentication**; never expose it to the internet.
- The paper bot keeps running in the background after you close the app;
  the app server only needs to run while you use the app.
- There is deliberately **no live-trading control** in the app.

## Going live (manual, operator-only — not done by any agent)

1. Polymarket US account with KYC complete, funded; API keys from
   https://polymarket.us/developer into your shell env only (never chat/code).
2. `pip install polymarket-us`
3. Re-confirm the parameter table at the top of `btc5m_bot.py`
   (target $1, $5 cap, 8¢ min edge, one trade/window/strategy).
4. Start the bot yourself with `POLYMARKET_LIVE_TRADING=1` in your shell.
   Orders go through the single `send_order()` funnel: limit IOC,
   `MANUAL_ORDER_INDICATOR_AUTOMATIC`, preview before create, no auto-retry.
   Re-check the configured fee/rebate model (US API promo 70% ends 2026-12-31; manual taker tiers 3%–30% depend on qualifying volume).
