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
                                     "exit_tf": "5m", "leverage": 3, "margin_pct": 10, "sl_pct": 1, "tp_pct": 1.5}, cur)
        self.assertEqual(updated["gate"], "ema_hybrid")
        self.assertEqual(updated["max_positions"], 5)
        self.assertEqual(updated["timeframe"], "15m")
        with self.assertRaises(ValueError):
            pe.clean_settings({"max_positions": 9, "leverage": 3, "margin_pct": 10, "sl_pct": 1}, cur)
        # R:R is now derived from tp/sl; lock is user-configurable (default True)
        self.assertAlmostEqual(updated["rr"], 1.5)
        self.assertTrue(updated["lock"])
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
        strategy.set_ema(9, 26)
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
        # 0.7% favorable for short (past default lock_at 0.6%) — avoid float edge at exactly 0.6%
        pe.MARKS[("okx", "LOCK")] = 99.3
        pe._apply_exits(d)
        self.assertEqual(pos["stopLoss"], 100)
        self.assertTrue(pos.get("locked"))
        self.assertEqual(len(d["positions"]), 1)

    def test_custom_ema_is_saved_and_validated(self):
        import strategy
        base = {"leverage": 3, "margin_pct": 10, "sl_pct": 1}
        s = pe.clean_settings(dict(base, ema_fast="12", ema_slow="50"), pe._defaults())
        self.assertEqual((s["ema_fast"], s["ema_slow"], s["ema"]), (12, 50, "12/50"))
        self.assertEqual(pe._settings({"settings": s})["ema"], "12/50")
        for fast, slow in ((26, 9), (9, 9), (1, 26), (9, 101), (9.5, 26)):
            with self.assertRaises(ValueError):
                pe.clean_settings(dict(base, ema_fast=fast, ema_slow=slow), pe._defaults())
        strategy.set_ema(12, 50)
        self.assertEqual((strategy.FAST, strategy.SLOW, strategy.candle_limit()), (12, 50, 200))
        strategy.set_ema(9, 26)

    def test_no_filters_every_setup_is_ready(self):
        c = [[i * 900_000, 100, 100.2, 99.8, 100, 1] for i in range(40)]
        c.append([40 * 900_000, 100, 102, 100, 102, 1])  # wide stop: was blocked by max SL before
        old = pe._fetch, pe.CTX.get("make_exchange")
        pe._fetch = lambda ex, sym, tf, *a, **k: c if tf == "15m" else c[:12]
        pe.CTX["make_exchange"] = lambda *a, **k: None
        try:
            a = pe.analyze("okx", "X", cfg=dict(pe._defaults(), types=[5]))
        finally:
            pe._fetch, pe.CTX["make_exchange"] = old
        self.assertTrue(a["ready"])
        self.assertEqual(a["blockers"], [])
        # Default SL 0.75%; pattern SL may be tighter — must be within max pattern cap
        self.assertLessEqual(abs(a["sl"] - a["price"]) / a["price"] * 100, pe.MAX_PATTERN_SL_PCT + 1e-9)

    def test_ema_breakout_both_directions_and_is_default(self):
        import strategy
        strategy.set_ema(9, 26)
        for sign in (1, -1):
            c = [[i, 100, 100.2, 99.8, 100, 1] for i in range(40)]
            c.append([40, 100, max(100, 100 + sign * 2), min(100, 100 + sign * 2), 100 + sign * 2, 1])
            self.assertEqual(strategy.signal(c, [5])[:2], (sign, 5))
        self.assertIsNone(strategy.signal(c[:-1], [5]))
        self.assertEqual(pe._defaults()["types"], [2])  # Type 2 only by default (audit)
        self.assertEqual(pe._defaults()["timeframe"], "15m")
        self.assertEqual(pe._settings({"settings": {"types": [2, 4]}})["types"], [2, 4])  # keeps user types


    def test_default_brackets_are_150_percent_tp_and_075_percent_sl(self):
        for direction in (1, -1):
            entry = 100.0
            tp = entry * (1 + direction * pe.DEFAULT_TP_PCT / 100.0)
            sl = entry * (1 - direction * pe.DEFAULT_SL_PCT / 100.0)
            if direction == 1:
                self.assertAlmostEqual(tp, 101.50)
                self.assertAlmostEqual(sl, 99.25)
            else:
                self.assertAlmostEqual(tp, 98.50)
                self.assertAlmostEqual(sl, 100.75)
        # TP/SL are now configurable — user values are kept
        forced = pe.clean_settings({"sl_pct": 0.8, "tp_pct": 1.6, "leverage": 3, "margin_pct": 10}, pe._defaults())
        self.assertEqual(forced["sl_pct"], 0.8)
        self.assertEqual(forced["tp_pct"], 1.6)
        self.assertAlmostEqual(forced["rr"], 2.0)
        self.assertFalse(forced["tp1"])
        self.assertTrue(forced["lock"])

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
        strategy.set_ema(9, 26)
        self.assertEqual(strategy.cross_state(falling)[1], 0)  # the cross is many candles old
        old = pe._fetch, pe.CTX.get("make_exchange")
        pe._fetch = lambda *a, **k: falling
        pe.CTX["make_exchange"] = lambda *a, **k: None
        try:
            pe._exit_cross_cycle()
        finally:
            pe._fetch, pe.CTX["make_exchange"] = old
        self.assertEqual(pe._load()["positions"], [])


    def test_counter_ema_entry_waits_for_new_cross(self):
        import strategy
        strategy.set_ema(9, 26)
        def bars(v):
            return [[i * 900_000, x, x, x, x, 1] for i, x in enumerate(v)]
        down = [200 - i for i in range(60)]
        pos = {"side": "long", "openedAt": 58 * 900_000}
        self.assertFalse(pe.crossed_against(bars(down), 900_000, pos))  # never aligned yet
        up = down + [141 + i * 4 for i in range(20)]
        self.assertFalse(pe.crossed_against(bars(up), 900_000, pos))
        back = up + [217 - i * 8 for i in range(1, 15)]
        self.assertTrue(pe.crossed_against(bars(back), 900_000, pos))

    def test_entry_reason_explains_type(self):
        import strategy
        strategy.set_ema(9, 26)
        c = [[i, 100, 100.2, 99.8, 100, 1] for i in range(40)]
        for sign, word in ((1, "itaas"), (-1, "ilalim")):
            bar = [40, 100, max(100, 100 + sign * 2), min(100, 100 + sign * 2), 100 + sign * 2, 1]
            text = strategy.explain(c + [bar], sign, 5)
            self.assertIn(word, text)
            self.assertIn("EMA26", text)
            self.assertNotIn("-", text)
        for t in (1, 2, 3, 4):
            self.assertTrue(strategy.explain(c, 1, t))

    def test_entry_timeframe_options(self):
        cur = pe._defaults()
        for tf in ("15m", "1h", "4h", "12h"):
            s = pe.clean_settings({"timeframe": tf, "leverage": 3, "margin_pct": 10, "sl_pct": 1, "types": [2, 5]}, cur)
            self.assertEqual(s["timeframe"], tf)
            self.assertEqual(s["exit_tf"], tf)
        with self.assertRaises(ValueError):
            pe.clean_settings({"timeframe": "5m", "leverage": 3, "margin_pct": 10, "sl_pct": 1, "types": [2]}, cur)

    def test_recommended_preset_is_accepted(self):
        rec = {"types": [2, 4], "ema_fast": 9, "ema_slow": 26, "tp1": False, "leverage": 3, "sl_pct": 1.0}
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
