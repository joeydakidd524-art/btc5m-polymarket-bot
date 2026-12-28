import json
import threading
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
                               side_effect=lambda f, t: fake_candles(self.start)):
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
        self.assertEqual(s["resolved"], 2)
        self.assertEqual(s["per_strategy"]["A_projection"]["wins"], 1)
        self.assertGreater(s["per_strategy"]["A_projection"]["pnl_net"], 0.9)
        self.assertLess(s["per_strategy"]["B_cheap_yes"]["pnl_net"], 0)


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


if __name__ == "__main__":
    unittest.main(verbosity=2)
