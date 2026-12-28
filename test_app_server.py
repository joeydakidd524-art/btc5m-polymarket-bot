import json
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import app_server as app
import btc5m_bot as bot


def fake_candles(start):
    # Real shape: close = trailing 60-tick mean; ticks 100 pre / 110 in-window.
    ticks = {t: (100.0 if t < start else 110.0)
             for t in range(start - 300, start + 200)}
    out = []
    for t in range(start - 180, start + 200):
        m = sum(ticks[t - 59 + i] for i in range(60)) / 60.0
        out.append({"timestamp": t, "close": f"{m:.6f}"})
    return out


class TestStatus(unittest.TestCase):
    def setUp(self):
        app._cache.update(ts=0.0, data=None)
        self.start = bot.window_start()
        self.market = {
            "slug": "cpc-btc-updown-5m-test", "status": "MARKET_STATUS_OPEN",
            "feeCoefficient": 0.0695,
            "assetPriceTerms": {"priceToBeat": {"value": "100.0", "currency": "USD"}},
        }

    def test_status_snapshot_with_fake_gateway(self):
        with mock.patch.object(bot, "fetch_market", return_value=self.market), \
             mock.patch.object(bot, "fetch_bbo", return_value=(0.80, 0.82)), \
             mock.patch.object(bot, "fetch_brti_candles",
                               side_effect=lambda f, t, timeout=20: fake_candles(self.start)):
            d = app.status_snapshot(force=True)
        live = d["live"]
        self.assertEqual(live["price_to_beat"], 100.0)
        self.assertAlmostEqual(live["current_brti"], 110.0, places=2)
        self.assertEqual(live["bid_yes"], 0.80)
        self.assertEqual(live["ask_yes"], 0.82)
        self.assertGreater(live["fair_up"], 0.5)
        self.assertTrue(live["series"])
        self.assertEqual(d["settings"]["max_stake_per_window_usd"], 5.00)
        self.assertIn("bot", d)

    def test_paper_summary(self):
        with TemporaryDirectory() as td:
            logs = Path(td)
            (logs / "paper_trades.jsonl").write_text("\n".join(json.dumps(r) for r in [
                {"strategy": "A_projection", "side": "YES", "paid_price": 0.5,
                 "contracts": 2.0, "theta_gross": 0.0695, "market_slug": "m1", "ts": "2026-12-28T05:01:00Z"},
                {"strategy": "B_cheap_yes", "side": "YES", "paid_price": 0.4,
                 "contracts": 1.3, "theta_gross": 0.0695, "market_slug": "m2", "ts": "2026-12-28T05:06:00Z"},
            ]) + "\n")
            (logs / "resolutions.jsonl").write_text("\n".join(json.dumps(r) for r in [
                {"market_slug": "m1", "priceToBeat": 100.0, "settlementPrice": 101.0},
                {"market_slug": "m2", "priceToBeat": 100.0, "settlementPrice": 99.0},
            ]) + "\n")
            with mock.patch.object(app, "LOGS", logs):
                s = app.paper_summary()
        # A-only mode: B/C/D/F results are excluded.
        self.assertEqual(s["resolved"], 1)
        self.assertEqual(s["per_strategy"]["A_projection"]["wins"], 1)
        self.assertGreater(s["per_strategy"]["A_projection"]["pnl_net"], 0.9)
        self.assertNotIn("B_cheap_yes", s["per_strategy"])


class TestVerdictSummary(unittest.TestCase):
    def test_verdicts_and_calibration(self):
        with TemporaryDirectory() as td:
            logs = Path(td)
            (logs / "verdicts.jsonl").write_text("\n".join(json.dumps(r) for r in [
                {"market_slug": "m1", "action": "BUY_UP", "ts": "2026-12-28T05:04:25Z"},
                {"market_slug": "m2", "action": "BUY_DOWN", "ts": "2026-12-28T05:09:25Z"},
                {"market_slug": "m3", "action": "NO_TRADE", "ts": "2026-12-28T05:14:25Z"},
            ]) + "\n")
            (logs / "resolutions.jsonl").write_text("\n".join(json.dumps(r) for r in [
                {"market_slug": "m1", "priceToBeat": 100.0, "settlementPrice": 101.0},
                {"market_slug": "m2", "priceToBeat": 100.0, "settlementPrice": 101.0},
                {"market_slug": "m3", "priceToBeat": 100.0, "settlementPrice": 99.0},
            ]) + "\n")
            (logs / "calibration.jsonl").write_text("\n".join(json.dumps(r) for r in [
                {"err_diff": 2.0, "err_ptb": -1.0, "err_settle": 1.0},
                {"err_diff": -4.0, "err_ptb": 3.0, "err_settle": -1.0},
            ]) + "\n")
            with mock.patch.object(app, "LOGS", logs):
                v = app.verdict_summary()
                c = app.calibration_summary()
        self.assertEqual(v["total"], 3)
        self.assertEqual(v["trade_signals"], 2)
        self.assertEqual(v["trade_wins"], 1)          # BUY_UP won, BUY_DOWN lost
        self.assertEqual(v["trade_win_rate"], 0.5)
        self.assertEqual(v["no_trade"], 1)
        self.assertEqual(v["recent"][0]["action"], "NO_TRADE")  # newest first
        self.assertEqual(c["mae_diff_usd"], 3.0)
        self.assertEqual(c["mae_ptb_usd"], 2.0)


class TestDataCoverage(unittest.TestCase):
    def test_rows(self):
        d = app.data_coverage()
        self.assertEqual(len(d["rows"]), 5)
        by = {r["category"]: r for r in d["rows"]}
        self.assertEqual(by["OHLCV"]["available"], True)
        self.assertEqual(by["Liquidity"]["available"], True)
        self.assertEqual(by["Transactions"]["available"], True)
        self.assertEqual(by["Token metadata"]["available"], True)
        self.assertEqual(by["Holder data"]["available"], False)
        self.assertIsNotNone(by["OHLCV"]["source"])
        self.assertIsNotNone(by["Liquidity"]["source"])
        self.assertIsNotNone(by["Transactions"]["source"])
        self.assertIsNone(by["Holder data"]["source"])


class TestWhaleWatch(unittest.TestCase):
    def setUp(self):
        app._WHALE_CACHE["ts"] = 0.0
        app._WHALE_CACHE["data"] = None

    def test_whale_watch(self):
        trades = [{"id": i, "price": 100.0, "qty": q, "time": i}
                  for i, q in enumerate([0.001, 0.001, 0.05, 0.001])]
        with mock.patch.object(app.bot, "fetch_binance_trades", return_value=trades):
            w = app.whale_watch()
        self.assertEqual(w["n"], 4)
        self.assertEqual(len(w["whales"]), 1)
        self.assertAlmostEqual(w["median_qty"], 0.001, places=4)
        self.assertEqual(w["whales"][0]["id"], 2)


class TestProfileSummary(unittest.TestCase):
    def test_regimes_continuation_winner_ask(self):
        rows = [
            {"outcome_up": True, "priceToBeat": 48000.0, "total_diff": 20.0,
             "range_final": 48.0, "seg_avgs": [100, 102, 104, 106, 108, 115],
             "winner_ask_at": {"35": {"ask": 0.7}}, "time_above_ptb_frac": 0.9,
             "flips_5s": 4},
            {"outcome_up": False, "priceToBeat": 48000.0, "total_diff": -30.0,
             "range_final": 192.0, "seg_avgs": [100, 98, 96, 94, 92, 85],
             "winner_ask_at": {"35": {"ask": 0.8}}, "time_above_ptb_frac": 0.1,
             "flips_5s": 6},
            {"outcome_up": True, "priceToBeat": 48000.0, "total_diff": 5.0,
             "range_final": 38.0, "seg_avgs": [100, 101, 102, 101, 100, 105],
             "winner_ask_at": {"35": {"ask": 0.6}}, "time_above_ptb_frac": 0.6,
             "flips_5s": 8},
        ]
        with TemporaryDirectory() as td:
            import json as _j
            Path(td, "window_profiles.jsonl").write_text(
                "\n".join(_j.dumps(r) for r in rows) + "\n")
            with mock.patch.object(app, "LOGS", Path(td)):
                s = app.profile_summary()
        self.assertEqual(s["windows"], 3)
        # ranges/ptb: 10bps, 40bps, 8bps -> low:0? 10bps=mid, 40=high, 8=mid
        self.assertEqual(s["regimes"]["mid (5-15bps)"]["n"], 2)
        self.assertEqual(s["regimes"]["high (>15bps)"]["n"], 1)
        self.assertEqual(s["continuation_n"], 3)
        self.assertAlmostEqual(s["continuation_rate"], 2/3, places=4)
        self.assertAlmostEqual(s["winner_ask_mean"]["35"]["mean"], 0.7)


class TestBotControl(unittest.TestCase):
    def test_start_and_stop_with_fake_process(self):
        class FakePopen:
            def __init__(self, *a, **kw):
                self.pid = 424242
        with TemporaryDirectory() as td:
            td = Path(td)
            stop_file = td / "STOP"
            pid_file = td / "bot.pid"
            with mock.patch.object(app, "PID_FILE", pid_file), \
                 mock.patch.object(app, "BOT_OUT", td / "bot.out"), \
                 mock.patch.object(bot, "STOP_FILE", stop_file), \
                 mock.patch.object(app.subprocess, "Popen", FakePopen):
                out = app.start_bot()
                self.assertTrue(out["started"])
                self.assertEqual(int(pid_file.read_text()), 424242)
                # pid 424242 is not a real process here -> stop just flips STOP
                with mock.patch.object(app, "pid_alive", return_value=False):
                    st = app.stop_bot(timeout_s=0)
                self.assertTrue(st["stopped"])
                self.assertTrue(stop_file.exists())


class TestHttp(unittest.TestCase):
    def setUp(self):
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.srv.shutdown()

    def _get(self, path):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=10) as r:
            return r.status, r.read().decode()

    def test_shell_manifest_health_and_404(self):
        code, body = self._get("/")
        self.assertEqual(code, 200)
        self.assertIn("BTC 5m", body)
        self.assertIn("manifest.webmanifest", body)
        code, body = self._get("/manifest.webmanifest")
        self.assertEqual(json.loads(body)["short_name"], "BTC 5m Bot")
        code, body = self._get("/api/health")
        self.assertTrue(json.loads(body)["ok"])
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/health", timeout=10) as r:
            self.assertEqual(r.headers.get("Access-Control-Allow-Origin"), "*")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self._get("/api/nope")
        self.assertEqual(cm.exception.code, 404)


class TestSelfRefresh(unittest.TestCase):
    def setUp(self):
        app._cache.update(ts=0.0, data=None, window=None)
        self.start = bot.window_start()
        self.market = {
            "slug": "cpc-btc-updown-5m-test", "status": "MARKET_STATUS_OPEN",
            "feeCoefficient": 0.0695,
            "assetPriceTerms": {"priceToBeat": {"value": "100.0", "currency": "USD"}},
        }

    def _patch_gateway(self):
        patches = [
            mock.patch.object(bot, "fetch_market", return_value=self.market),
            mock.patch.object(bot, "fetch_bbo", return_value=(0.80, 0.82)),
            mock.patch.object(bot, "fetch_brti_candles",
                              side_effect=lambda f, t, timeout=20: fake_candles(self.start)),
        ]
        mocks = [p.start() for p in patches]
        self.addCleanup(lambda: [p.stop() for p in reversed(patches)])
        return mocks

    def test_cache_never_reuses_previous_window(self):
        fm, _, _ = self._patch_gateway()
        first = app.status_snapshot(force=True)
        self.assertEqual(first["live"]["window_start"], self.start)
        # Same window -> cache hit (no extra gateway calls)
        self.assertIs(app.status_snapshot(), first)
        self.assertEqual(fm.call_count, 1)
        # New 5m window -> must not serve the old window's chart
        with mock.patch.object(bot, "window_start", return_value=self.start + 300):
            second = app.status_snapshot()
        self.assertIsNot(second, first)
        self.assertEqual(second["live"]["window_start"], self.start + 300)

    def test_bounded_gateway_timeout_and_force_refresh(self):
        fm, fb, _ = self._patch_gateway()
        first = app.status_snapshot(force=True)
        self.assertIs(app.status_snapshot(), first)
        forced = app.status_snapshot(force=True)
        self.assertIsNot(forced, first)
        fm.assert_called_with(self.start, timeout=app.GATEWAY_TIMEOUT)
        fb.assert_called_with(self.market["slug"], timeout=app.GATEWAY_TIMEOUT)

    def test_background_refresh_and_sse_stream(self):
        self._patch_gateway()
        stop = threading.Event()
        t = threading.Thread(target=app.background_refresh, args=(stop,), daemon=True)
        t.start()
        deadline = time.time() + 5
        while app._cache["data"] is None and time.time() < deadline:
            time.sleep(0.05)
        stop.set()
        t.join(timeout=2)
        self.assertIsNotNone(app._cache["data"])

        srv = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            import socket
            with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                sock.settimeout(5)
                sock.sendall(b"GET /api/stream HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
                buf = b""
                while not (b"event: snapshot" in buf and
                           b"data: " in buf.split(b"event: snapshot", 1)[1] and
                           b"\n\n" in buf.split(b"event: snapshot", 1)[1]):
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                self.assertIn(b"event: snapshot", buf)
                self.assertIn(b"window_start", buf)
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main(verbosity=2)
