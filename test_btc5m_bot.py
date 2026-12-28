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
        # Real shape: candle close = trailing 60-tick mean of BRTI ticks.
        # Synthetic ticks: 100 before window, 110 from window start on.
        ticks = {t: (100.0 if t < start else 110.0)
                 for t in range(start - 240, start + 270)}
        out = []
        for t in range(start - 60, start + 270):
            m = sum(ticks[t - 59 + i] for i in range(60)) / 60.0
            out.append({"timestamp": t, "close": f"{m:.6f}"})
        return out

    def test_reconstruct_ticks_diff_is_exact(self):
        # Ticks with per-second variation; closes are trailing-60 means.
        # Reconstruction has an unknown constant offset, but 60s-average
        # DIFFERENCES must cancel it exactly.
        start = 1_700_000_100 - (1_700_000_100 % 300)
        ticks = {}
        v = 100.0
        for t in range(start - 300, start + 300):
            v += ((t * 7919) % 11) - 5  # deterministic wiggle in [-5, +5]
            ticks[t] = v
        candles = [{"timestamp": t,
                    "close": f"{sum(ticks[t-59+i] for i in range(60))/60.0:.10f}"}
                   for t in range(start - 180, start + 300)]
        recon = b.reconstruct_ticks(candles)
        self.assertIsNotNone(recon)
        def avg(mp, a, b):
            vals = [mp[t] for t in range(a, b)]
            return sum(vals) / len(vals)
        true_diff = avg(ticks, start + 240, start + 300) - avg(ticks, start - 60, start)
        recon_diff = avg(recon, start + 240, start + 300) - avg(recon, start - 60, start)
        self.assertAlmostEqual(recon_diff, true_diff, places=6)

    def test_projection_diff(self):
        import time
        start = 1_700_000_100 - (1_700_000_100 % 300)
        now = start + 270
        proj = b.project_settlement(self._candles(start), start, now)
        self.assertIsNotNone(proj)
        self.assertAlmostEqual(proj["series_pre_avg"], 100.0)
        self.assertAlmostEqual(proj["projected_settlement"], 110.0, places=2)
        self.assertAlmostEqual(proj["diff_vs_series_pre"], 10.0, places=2)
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


class TestVerdict(unittest.TestCase):
    def _debug(self, **kw):
        d = {"remaining_s": 35, "priceToBeat": 100.0,
             "projected_settlement_corrected": 110.0, "diff_vs_series_pre": 10.0,
             "fair_up": 0.9, "bid_yes": 0.8, "ask_yes": 0.82, "min_abs_diff": 9.0}
        d.update(kw); return d

    def test_buy_up_from_a_paper_trade(self):
        trade = {"side": "YES", "paid_price": 0.60, "fair_prob": 0.85, "edge": 0.25,
                 "contracts": 2.5, "gross_stake": 1.6}
        v = b.window_verdict([], self._debug(), trade, "m1", 1_700_000_000)
        self.assertEqual(v["action"], "BUY_UP")
        self.assertEqual(v["source"], "A_paper_trade_this_window")
        self.assertAlmostEqual(v["max_paid_price"], 0.62)

    def test_buy_down_from_signal_at_lock(self):
        sig = {"strategy": "A_projection", "side": "NO", "paid_price": 0.70,
               "fair_prob": 0.85, "edge": 0.15, "contracts": 3.0, "gross_stake": 2.2}
        v = b.window_verdict([sig], self._debug(fair_up=0.15), None, "m2", 1_700_000_000)
        self.assertEqual(v["action"], "BUY_DOWN")
        self.assertEqual(v["source"], "A_signal_at_lock")

    def test_earlier_entry_invalidated_at_lock(self):
        trade = {"side": "NO", "paid_price": 0.34, "fair_prob": 0.67, "edge": 0.33,
                 "contracts": 1.5, "gross_stake": 0.56}
        v = b.window_verdict([], self._debug(fair_up=0.53, ask_yes=0.22, bid_yes=0.21),
                             trade, "mX", 1_700_000_000)
        self.assertEqual(v["action"], "NO_TRADE")  # NO fair now 1-.53=.47 < 50%
        self.assertEqual(v["source"], "invalidated_at_lock")

    def test_entry_still_valid_flag(self):
        trade = {"side": "YES", "paid_price": 0.60, "fair_prob": 0.85, "edge": 0.25,
                 "contracts": 2.5, "gross_stake": 1.6}
        v = b.window_verdict([], self._debug(fair_up=0.9, ask_yes=0.95, bid_yes=0.9),
                             trade, "mY", 1_700_000_000)
        self.assertEqual(v["action"], "BUY_UP")
        self.assertFalse(v["entry_still_valid"])  # ask ran to 0.95 > max pay 0.62

    def test_no_trade_too_close(self):
        v = b.window_verdict([], self._debug(diff_vs_series_pre=1.0, fair_up=0.55),
                             None, "m3", 1_700_000_000)
        self.assertEqual(v["action"], "NO_TRADE")
        self.assertIn("Too close", v["reason"])

    def test_no_trade_no_edge(self):
        v = b.window_verdict([], self._debug(), None, "m4", 1_700_000_000)
        self.assertEqual(v["action"], "NO_TRADE")
        self.assertIn("edge-after-fees", v["reason"])


class TestLearning(unittest.TestCase):
    def _window(self, start, settle_tick=115.0):
        # Ticks: pre 100, window minutes ramp 100->settle_tick; closes = trailing60 means.
        ticks = {}
        for t in range(start - 240, start + 300):
            if t < start:
                ticks[t] = 100.0
            else:
                ticks[t] = 100.0 + (settle_tick - 100.0) * ((t - start) / 299.0)
        candles = [{"timestamp": t,
                    "close": f"{sum(ticks[t-59+i] for i in range(60))/60.0:.6f}"}
                   for t in range(start - 180, start + 300)]
        return ticks, candles

    def test_build_profile_features(self):
        start = 1_700_000_100 - (1_700_000_100 % 300)
        ticks, candles = self._window(start, settle_tick=115.0)
        settle = sum(ticks[t] for t in range(start + 240, start + 300)) / 60.0
        snaps = [{"remaining_s": 35, "bid": 0.70, "ask": 0.72},
                 {"remaining_s": 130, "bid": 0.55, "ask": 0.57}]
        verdict = {"fair_up": 0.9, "diff_vs_series": 12.0,
                   "projected_settlement_corrected": settle + 5.0,
                   "sigma_used": 10.0, "action": "BUY_UP"}
        p = b.build_profile("slug-x", start, 100.0, settle, candles, snaps, verdict)
        self.assertTrue(p["outcome_up"])
        self.assertEqual(len(p["seg_avgs"]), 6)
        self.assertAlmostEqual(p["seg_avgs"][0], 100.0, places=1)
        self.assertAlmostEqual(p["seg_avgs"][5], settle, delta=0.5)
        self.assertAlmostEqual(p["lock_error"], 5.0, places=2)
        self.assertAlmostEqual(p["winner_ask_at"]["130"]["ask"], 0.57)
        self.assertGreater(p["time_above_ptb_frac"], 0.9)

    def test_compute_learned_sigma_gated_and_clamped(self):
        few = [{"lock_error": 20.0, "lock_sigma": 10.0,
                "lock_fair_up": 0.9, "outcome_up": True}] * 10
        st = b.compute_learned(few)
        self.assertEqual(st["sigma_multiplier"], 1.0)  # below 30 samples: inactive
        many = [{"lock_error": 20.0, "lock_sigma": 10.0,
                 "lock_fair_up": 0.9, "outcome_up": i % 5 != 0} for i in range(60)]
        st = b.compute_learned(many)
        self.assertEqual(st["sigma_samples"], 60)
        self.assertEqual(st["sigma_multiplier"], 1.8)  # ratio 2.0 EMA -> clamped
        bk = st["fair_buckets"]["9"]
        self.assertEqual(bk["n"], 60)
        self.assertAlmostEqual(bk["empirical_up_raw"], 0.8)

    def test_apply_learned_fair_gating_and_blend(self):
        small = {"fair_buckets": {"9": {"n": 10, "empirical_up": 0.6}}}
        fair, n, applied = b.apply_learned_fair(0.95, small)
        self.assertFalse(applied); self.assertAlmostEqual(fair, 0.95)
        big = {"fair_buckets": {"9": {"n": 100, "empirical_up": 0.6}}}
        fair, n, applied = b.apply_learned_fair(0.95, big)
        self.assertTrue(applied)
        self.assertAlmostEqual(fair, (1 - 100/150) * 0.95 + (100/150) * 0.6, places=6)

    def test_evaluate_sigma_multiplier_widens(self):
        start = 1_700_000_100 - (1_700_000_100 % 300)
        # Volatile ticks so raw sigma clears the $10 floor and the
        # multiplier is observable.
        ticks = {}
        for t in range(start - 240, start + 300):
            base = 100.0 if t < start else 115.0
            ticks[t] = base + (((t * 104729) % 9) - 4) * 4.0
        candles = [{"timestamp": t,
                    "close": f"{sum(ticks[t-59+i] for i in range(60))/60.0:.6f}"}
                   for t in range(start - 180, start + 300)]
        market = {"feeCoefficient": 0.0695,
                  "assetPriceTerms": {"priceToBeat": {"value": "100.0"}}}
        now = start + 270
        _, d1 = b.evaluate_window(start, market, 0.80, 0.82, candles, now)
        _, d3 = b.evaluate_window(start, market, 0.80, 0.82, candles, now,
                                  learned={"sigma_multiplier": 3.0})
        self.assertEqual(d3["sigma_multiplier"], 1.8)  # clamped even if file says 3
        self.assertLess(d3["z"], d1["z"])


class TestNewStrategies(unittest.TestCase):
    def _market(self):
        return {"feeCoefficient": 0.0695,
                "assetPriceTerms": {"priceToBeat": {"value": "100.0"}}}

    def _flat_candles(self, start, end_val=115.0):
        ticks = {}
        for t in range(start - 240, start + 300):
            ticks[t] = 100.0 if t < start else 100.0 + (end_val - 100.0) * ((t - start) / 299.0)
        return [{"timestamp": t, "close": f"{ticks[t]:.6f}"} for t in sorted(ticks)]

    def test_cheap_no_c(self):
        start = 1_700_000_100 - (1_700_000_100 % 300)
        candles = self._flat_candles(start)
        signals, debug = b.evaluate_window(start, self._market(), 0.65, 0.95,
                                            candles, start + 270)
        cs = [s for s in signals if s["strategy"] == "C_cheap_no"]
        self.assertEqual(len(cs), 1)
        self.assertEqual(cs[0]["side"], "NO")
        self.assertAlmostEqual(cs[0]["paid_price"], 0.35)  # 1 - bid
        self.assertTrue(debug["vol_gate_ok"])

    def test_fade_d_when_overextended(self):
        start = 1_700_000_100 - (1_700_000_100 % 300)
        ticks = {}
        for t in range(start - 240, start + 300):
            if t < start:
                ticks[t] = 100.0
            else:
                ticks[t] = 100.0 + 60.0 * ((t - start) / 299.0)
        candles = [{"timestamp": t, "close": f"{ticks[t]:.6f}"} for t in sorted(ticks)]
        signals, debug = b.evaluate_window(start, self._market(), 0.50, 0.55,
                                            candles, start + 270)
        self.assertIsNotNone(debug.get("z"))
        self.assertGreaterEqual(abs(debug["z"]), b.FADE_Z_MIN)
        ds = [s for s in signals if s["strategy"] == "D_fade"]
        self.assertEqual(len(ds), 1)
        # z > 0 (over-extended UP projection) -> fade is NO, paid = 1 - bid
        self.assertEqual(ds[0]["side"], "NO")
        self.assertAlmostEqual(ds[0]["paid_price"], 0.50)
        self.assertTrue(debug["vol_gate_ok"])

    def test_vol_gate_skips_model_trading(self):
        start = 1_700_000_100 - (1_700_000_100 % 300)
        ticks = {}
        t = start - 240
        while t < start + 240:
            ticks[t] = 100.0
            t += 1
        for i in range(30):
            ticks[start + 240 + i] = 100.0 + 1000.0 * (i + 1)
        candles = [{"timestamp": t, "close": f"{ticks[t]:.6f}"} for t in sorted(ticks)]
        signals, debug = b.evaluate_window(start, self._market(), 0.55, 0.95,
                                            candles, start + 270)
        self.assertFalse(debug["vol_gate_ok"])
        model = [s for s in signals if s["strategy"] in ("A_projection", "D_fade")]
        self.assertEqual(model, [])
        # B/C (price-triggered) are not vol-gated
        self.assertEqual([s["strategy"] for s in signals if s["strategy"].startswith(("B", "C"))],
                         [])


class TestWhaleDetection(unittest.TestCase):
    def test_detect_whales_flags_large_qty(self):
        trades = [{"id": i, "price": 100.0, "qty": q, "time": i}
                  for i, q in enumerate([0.001, 0.001, 0.05, 0.001])]
        med, whales = b.detect_whales(trades)
        self.assertAlmostEqual(med, 0.001, places=4)
        self.assertEqual([w["id"] for w in whales], [2])
        self.assertEqual(b.detect_whales([]), (0.0, []))


if __name__ == "__main__":
    unittest.main(verbosity=2)
