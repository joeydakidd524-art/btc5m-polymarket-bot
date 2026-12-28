import unittest
from pathlib import Path
import tempfile, os
import btc5m_bot as b


class TestSizing(unittest.TestCase):
    def test_50c_targets_about_1_dollar(self):
        sized = b.size_for_target(0.50, 0.0695)
        self.assertIsNotNone(sized)
        contracts, stake = sized
        win_profit = contracts * (1 - 0.50) - contracts * b.fee_per_contract(0.50, 0.0695, rebate=True)
        self.assertAlmostEqual(win_profit, 1.00, places=2)
        self.assertLessEqual(stake, b.MAX_STAKE_PER_WINDOW + 1e-9)

    def test_90c_skipped_by_5_dollar_cap(self):
        # $1 profit at 90c needs ~$9 stake -> must be skipped under the $5 cap
        self.assertIsNone(b.size_for_target(0.90, 0.0695))

    def test_20c_small_stake(self):
        sized = b.size_for_target(0.20, 0.0695)
        self.assertIsNotNone(sized)
        self.assertLess(sized[1], 1.0)

    def test_bad_prices_rejected(self):
        for p in (None, 0.0, 1.0, 1.5):
            self.assertIsNone(b.size_for_target(p, 0.0695))


class TestMath(unittest.TestCase):
    def test_sigma_grows_with_horizon_and_shrinks_when_locked(self):
        s_far = b.sigma_projected(1.0, locked_n=0, gap_seconds=120)
        s_now = b.sigma_projected(1.0, locked_n=0, gap_seconds=0)
        s_locked = b.sigma_projected(1.0, locked_n=59, gap_seconds=0)
        self.assertGreater(s_far, s_now)
        self.assertGreater(s_now, s_locked)
        self.assertEqual(b.sigma_projected(1.0, locked_n=60, gap_seconds=0), 0.0)

    def test_norm_cdf(self):
        self.assertAlmostEqual(b.norm_cdf(0.0), 0.5)
        self.assertGreater(b.norm_cdf(2.0), 0.97)
        self.assertLess(b.norm_cdf(-2.0), 0.03)

    def test_yes_no_price_conversion(self):
        self.assertEqual(b.yes_price_for("YES", 0.83), 0.83)
        self.assertAlmostEqual(b.yes_price_for("NO", 0.83), 0.17)


class TestProjection(unittest.TestCase):
    def _candles(self, start):
        out = []
        for i in range(60):  # pre-window minute at 100.0
            out.append({"timestamp": start - 60 + i, "close": "100.0"})
        for i in range(240):  # window minutes at 110.0
            out.append({"timestamp": start + i, "close": "110.0"})
        for i in range(30):  # final minute locked at 110.0
            out.append({"timestamp": start + 240 + i, "close": "110.0"})
        return out

    def test_projection_diff(self):
        import time
        start = 1_700_000_100 - (1_700_000_100 % 300)
        now = start + 270
        proj = b.project_settlement(self._candles(start), start, now)
        self.assertIsNotNone(proj)
        self.assertAlmostEqual(proj["series_pre_avg"], 100.0)
        self.assertAlmostEqual(proj["projected_settlement"], 110.0)
        self.assertAlmostEqual(proj["diff_vs_series_pre"], 10.0)
        self.assertEqual(proj["locked_n"], 30)


class TestDryFunnel(unittest.TestCase):
    def test_default_is_dry_and_fake_client_never_called(self):
        class FakeOrders:
            def preview(self, *a): raise AssertionError("must not preview in dry")
            def create(self, *a): raise AssertionError("must not create in dry")
        class FakeClient: orders = FakeOrders()
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "orders.jsonl"
            self.assertNotEqual(os.environ.get("POLYMARKET_LIVE_TRADING"), "1")
            resp = b.send_order(
                {"marketSlug": "cpc-btc-updown-5m-x", "side": "NO",
                 "paid_price": 0.40, "contracts": 2.0},
                client=FakeClient(), log_path=log)
            self.assertTrue(resp["dry"])
            self.assertIn("DRY", resp["id"])
            text = log.read_text()
            self.assertIn("ORDER_INTENT_BUY_SHORT", text)
            self.assertIn('"price.value": "0.6000"', text)  # NO at 0.40 -> YES price 0.60


class TestPaperPnl(unittest.TestCase):
    def test_win_and_loss(self):
        trades = [
            {"strategy": "A_projection", "side": "YES", "paid_price": 0.50,
             "contracts": 2.0, "theta_gross": 0.0695, "market_slug": "m1"},
            {"strategy": "A_projection", "side": "YES", "paid_price": 0.50,
             "contracts": 2.0, "theta_gross": 0.0695, "market_slug": "m2"},
        ]
        res = {"m1": (100.0, 101.0), "m2": (100.0, 99.0)}  # m1 up (win), m2 down (loss)
        out = b.settle_paper_trades(trades, res)
        self.assertEqual(out[0]["outcome"], "won")
        self.assertAlmostEqual(out[0]["pnl_net_of_rebate"], 0.99, places=2)
        self.assertEqual(out[1]["outcome"], "lost")
        self.assertLess(out[1]["pnl_net_of_rebate"], -0.99)


if __name__ == "__main__":
    unittest.main(verbosity=2)
