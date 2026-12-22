import os, sys, tempfile, unittest, types
sys.modules.setdefault("ccxt", types.SimpleNamespace())
os.environ["PAPER_STATE_FILE"] = os.path.join(tempfile.mkdtemp(), "paper.json")
import paper_engine as pe


def ema_series(values, period):
    alpha = 2.0 / (period + 1.0)
    out = [float(values[0])]
    for value in values[1:]:
        out.append(float(value) * alpha + out[-1] * (1.0 - alpha))
    return out


def candles(values):
    return [[i * 14_400_000, v, v, v, v, 1.0] for i, v in enumerate(values)]


class HybridStrategyTests(unittest.TestCase):
    def test_fixed_settings_ignore_legacy_gate_tp_and_multiple_positions(self):
        cur = pe._defaults()
        updated = pe.clean_settings({"gate": "strict", "max_positions": 5, "rr": 3, "lock": True,
                                     "exit_tf": "5m", "leverage": 3, "margin_pct": 10, "sl_pct": 1}, cur)
        self.assertEqual(updated["gate"], "ema_hybrid")
        self.assertEqual(updated["max_positions"], 5)
        self.assertEqual(updated["timeframe"], "15m")
        with self.assertRaises(ValueError):
            pe.clean_settings({"max_positions": 9, "leverage": 3, "margin_pct": 10, "sl_pct": 1}, cur)
        self.assertEqual(updated["rr"], 0)
        self.assertFalse(updated["lock"])
        self.assertEqual(updated["exit_tf"], "15m")

    def test_paper_state_survives_process_cache_reload(self):
        with pe.LOCK:
            d = pe._blank()
            d["balance"] = 876.54
            d["trades"].append({"id": "persist-check", "pnl": 2.0, "result": "WIN", "source": "manual"})
            pe._save(d)
            pe._MEM["d"] = None  # simulate a fresh process reading the mounted disk
            loaded = pe._load()
        self.assertAlmostEqual(loaded["balance"], 876.54)
        self.assertEqual(loaded["trades"][0]["id"], "persist-check")
        self.assertTrue(pe._PERSISTENCE["ok"])

    def test_long_and_short_crossover(self):
        import strategy
        strategy.set_ema("9/26")
        for sign in (1, -1):
            # decline/rise then reverse so EMA9 crosses EMA26 on the final closed bar
            v = [100 - sign * i * 0.3 for i in range(60)]
            for i in range(1, 30):
                v.append(v[-1] + sign * 1.5)
            v = v[:66]  # truncate at the cross bar
            hit = strategy.signal(candles(v), [1])
            self.assertIsNotNone(hit, f"no cross for sign={sign}")
            self.assertEqual(hit[0], sign)

    def test_type2_needs_pullback_both_directions(self):
        import strategy
        base = [[i, 100 + i, 101.2 + i, 99.8 + i, 101 + i, 1] for i in range(40)]
        pull = [[40, 140, 140.1, 138.9, 139, 1], [41, 139, 139.1, 137.9, 138, 1], [42, 138, 138.1, 136.9, 137, 1],
                [43, 137, 138.7, 135.5, 138.5, 1]]
        c = base + pull
        self.assertEqual(strategy.signal(c, [2])[:2], (1, 2))
        flip = [[x[0], 300 - x[1], 300 - x[3], 300 - x[2], 300 - x[4], 1] for x in c]
        self.assertEqual(strategy.signal(flip, [2])[:2], (-1, 2))
        self.assertIsNone(strategy.signal(base, [2, 4]))

    def test_no_fill_after_price_passed_stop(self):
        s = pe._defaults()
        a = {"dir": 1, "price": 3.967, "sl": 3.95272, "tp1": 4.32}
        self.assertIsNotNone(pe.entry_block(a, 3.925, s))
        self.assertIsNone(pe.entry_block(a, 3.968, s))

    def test_min_stop_and_lock_at_entry(self):
        self.assertAlmostEqual(pe.min_stop(100, 99.9, 1), 99.6)
        d = pe._blank()
        pos = pe._open(d, "okx", "LOCK", "short", 100, 50, 3, 0, 100.5, "bot", ["t"])
        pe.MARKS[("okx", "LOCK")] = 99.4
        pe._apply_exits(d)
        self.assertEqual(pos["stopLoss"], 100)
        self.assertEqual(len(d["positions"]), 1)

    def test_adx_separates_trend_from_chop(self):
        import strategy
        trend = [[i, 0, 101 + i, 99 + i, 100 + i, 1] for i in range(100)]
        chop = [[i, 0, 101 + i % 2, 99 + i % 2, 100 + i % 2, 1] for i in range(100)]
        self.assertGreater(strategy.adx(trend), 20)
        self.assertLess(strategy.adx(chop), 20)

    def test_ema_9_26_period_is_available(self):
        import strategy
        strategy.set_ema("9/26")
        self.assertEqual((strategy.FAST, strategy.SLOW), (9, 26))

    def test_ema_breakout_both_directions_and_is_default(self):
        import strategy
        strategy.set_ema("9/26")
        for sign in (1, -1):
            c = [[i, 100, 100.2, 99.8, 100, 1] for i in range(40)]
            c.append([40, 100, max(100, 100 + sign * 2), min(100, 100 + sign * 2), 100 + sign * 2, 1])
            self.assertEqual(strategy.signal(c, [5])[:2], (sign, 5))
        self.assertIsNone(strategy.signal(c[:-1], [5]))
        self.assertEqual(pe._defaults()["types"], [2, 5])
        self.assertEqual(pe._defaults()["timeframe"], "15m")
        self.assertEqual(pe._settings({"settings": {"types": [2, 4]}})["types"], [2, 4])  # keeps user types
        self.assertEqual(pe._settings({"settings": {"types": [2, 4], "preset": 4, "timeframe": "4h"}})["trend_tf"], "12h")

    def test_manual_take_profit_closes_both_sides(self):
        for side, tp, mark in (("long", 105, 106), ("short", 95, 94)):
            d = pe._blank()
            pe._open(d, "okx", "TP" + side, side, 100, 50, 3, tp, 0, "manual", ["t"])
            pe.MARKS[("okx", "TP" + side)] = mark
            self.assertTrue(pe._apply_exits(d))
            self.assertEqual(d["positions"], [])

    def test_missed_15m_cross_still_exits(self):
        import strategy
        with pe.LOCK:
            d = pe._blank()
            pos = pe._open(d, "okx", "MISS", "long", 100, 50, 3, 0, 90, "bot", ["t"])
            pos["openedAt"] = 0
            pe._save(d)
        falling = [[i * 900_000, 200 - i, 201 - i, 199 - i, 200 - i, 1] for i in range(60)]
        strategy.set_ema("9/26")
        self.assertEqual(strategy.cross_state(falling)[1], 0)  # the cross is many candles old
        old = pe._fetch, pe.CTX.get("make_exchange")
        pe._fetch = lambda *a, **k: falling
        pe.CTX["make_exchange"] = lambda *a, **k: None
        try:
            pe._exit_cross_cycle()
        finally:
            pe._fetch, pe.CTX["make_exchange"] = old
        self.assertEqual(pe._load()["positions"], [])


    def test_entry_timeframe_options(self):
        cur = pe._defaults()
        for tf, trend in (("15m", "1h"), ("1h", "4h"), ("4h", "12h"), ("12h", "1d")):
            s = pe.clean_settings({"timeframe": tf, "leverage": 3, "margin_pct": 10, "sl_pct": 1, "types": [2, 5]}, cur)
            self.assertEqual(s["timeframe"], tf)
            self.assertEqual(s["trend_tf"], trend)
            self.assertEqual(s["exit_tf"], tf)
        with self.assertRaises(ValueError):
            pe.clean_settings({"timeframe": "5m", "leverage": 3, "margin_pct": 10, "sl_pct": 1, "types": [2]}, cur)

    def test_recommended_preset_is_accepted(self):
        rec = {"types": [2, 4], "ema": "9/26", "adx": True, "adx_live": False, "f15": True, "tp1": False, "leverage": 3, "sl_pct": 0.8, "min_rr": 1}
        saved = pe.clean_settings(rec, pe._defaults())
        for k, v in rec.items():
            self.assertEqual(saved[k], v)

    def test_scanner_status_matches_dashboard_filters(self):
        import server
        vals = [100 - i * 0.3 for i in range(60)]
        for i in range(1, 30):
            vals.append(vals[-1] + 1.5)
        vals = vals[:66]  # cross on final closed bar
        bullish = server.classify(candles(vals), 14_400_000,
                                  now_ms=(len(vals) * 14_400_000))
        self.assertEqual(bullish["status"], "BULLISH")
        self.assertTrue(bullish["live"])


if __name__ == "__main__":
    unittest.main()
