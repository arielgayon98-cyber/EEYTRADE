import json, os, sys, tempfile, unittest, types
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
                                     "exit_tf": "5m", "timeframe": "1h", "ema_fast": 9, "leverage": 3, "margin_pct": 10, "sl_pct": 1}, cur)
        self.assertEqual(updated["gate"], "ema_hybrid")
        self.assertEqual(updated["max_positions"], 5)
        self.assertEqual(updated["timeframe"], "1m")
        with self.assertRaises(ValueError):
            pe.clean_settings({"max_positions": 9, "leverage": 3, "margin_pct": 10, "sl_pct": 1}, cur)
        self.assertEqual(updated["rr"], 0)
        self.assertNotIn("lock", updated)
        self.assertNotIn("exit_tf", updated)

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

    def test_type2_needs_pullback_both_directions(self):
        import strategy
        base = [[i, 100 + i, 101.2 + i, 99.8 + i, 101 + i, 1] for i in range(40)]
        pull = [[40, 140, 140.1, 138.9, 139, 1], [41, 139, 139.1, 137.9, 138, 1], [42, 138, 138.1, 136.9, 137, 1],
                [43, 137, 138.7, 135.5, 138.5, 1]]
        c = base + pull
        self.assertEqual(strategy.signal(c, [2])[:2], (1, 2))
        flip = [[x[0], 300 - x[1], 300 - x[3], 300 - x[2], 300 - x[4], 1] for x in c]
        self.assertEqual(strategy.signal(flip, [2])[:2], (-1, 2))
        self.assertIsNone(strategy.signal(base, [2]))

    def test_built_in_values_override_old_saved_settings(self):
        s = pe._settings({"settings": {"ema_fast": 9, "ema_slow": 26, "timeframe": "4h", "types": [1, 3, 4],
                                       "lock": True, "exit_tf": "4h"}})
        self.assertEqual((s["ema"], s["timeframe"], s["types"]), ("4/8", "1m", [2, 5]))
        self.assertEqual(pe._settings({"settings": {"types": [5]}})["types"], [5])

    def test_ema_breakout_both_directions_and_is_default(self):
        import strategy
        for sign in (1, -1):
            c = [[i, 100, 100.2, 99.8, 100, 1] for i in range(40)]
            c.append([40, 100, max(100, 100 + sign * 2), min(100, 100 + sign * 2), 100 + sign * 2, 1])
            self.assertEqual(strategy.signal(c, [5])[:2], (sign, 5))
            self.assertIn("EMA8", strategy.explain(c, sign, 5))
        self.assertIsNone(strategy.signal(c[:-1], [5]))
        self.assertEqual(pe._defaults()["types"], [2, 5])
        self.assertEqual(pe._defaults()["timeframe"], "1m")

    def test_only_tp_or_sl_closes_bot_position(self):
        for side, sign in (("long", 1), ("short", -1)):
            d = pe._blank()
            pos = pe._open(d, "okx", "B" + side, side, 100, 50, 3, 100 + sign * .85, 100 - sign, "bot", ["t"])
            pe.MARKS[("okx", "B" + side)] = 100 + sign * .5  # in profit: no breakeven move, no close
            self.assertFalse(pe._apply_exits(d))
            self.assertEqual(pos["stopLoss"], 100 - sign)
            pe.MARKS[("okx", "B" + side)] = 100 - sign * 1.1
            self.assertTrue(pe._apply_exits(d))
            self.assertIn("STOP LOSS", d["trades"][-1]["exitReason"])

    def test_fixed_bot_brackets_are_085_percent_tp_and_1_percent_sl(self):
        for direction in (1, -1):
            entry = 100.0
            tp = entry * (1 + direction * pe.FIXED_TP_PCT / 100.0)
            sl = entry * (1 - direction * pe.FIXED_SL_PCT / 100.0)
            if direction == 1:
                self.assertAlmostEqual(tp, 100.85)
                self.assertAlmostEqual(sl, 99.0)
            else:
                self.assertAlmostEqual(tp, 99.15)
                self.assertAlmostEqual(sl, 101.0)
        forced = pe.clean_settings({"sl_pct": 0.8, "leverage": 3, "margin_pct": 10}, pe._defaults())
        self.assertEqual(forced["sl_pct"], 1.0)
        self.assertEqual(forced["tp_pct"], 0.85)
        self.assertFalse(forced["tp1"])

    def test_manual_take_profit_closes_both_sides(self):
        for side, tp, mark in (("long", 105, 106), ("short", 95, 94)):
            d = pe._blank()
            pe._open(d, "okx", "TP" + side, side, 100, 50, 3, tp, 0, "manual", ["t"])
            pe.MARKS[("okx", "TP" + side)] = mark
            self.assertTrue(pe._apply_exits(d))
            self.assertEqual(d["positions"], [])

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


def series(step, values):
    """Closed candles ending just before the current bucket."""
    now = pe._ts() // step * step
    return [[now - (len(values) - i) * step, v, v, v, v, 1] for i, v in enumerate(values)]


def trigger(sign):
    c = [[0, 100, 100.2, 99.8, 100, 1] for _ in range(40)]
    c.append([0, 100, max(100, 100 + sign * 2), min(100, 100 + sign * 2), 100 + sign * 2, 1])
    now = pe._ts() // 60_000 * 60_000
    return [[now - (len(c) - i) * 60_000] + x[1:] for i, x in enumerate(c)]


class MultiTimeframeTests(unittest.TestCase):
    def run_analyze(self, h1, m5, sign=1, price=100.0):
        """h1/m5: +1 rising closes, -1 falling, 0 flat."""
        feeds = {"1h": series(3_600_000, [100 - h1 * (30 - i) * .5 for i in range(30)]),
                 "5m": series(300_000, [100 - m5 * (30 - i) * .5 for i in range(30)]),
                 "1m": trigger(sign) if sign else series(60_000, [100] * 40)}

        class Ex:
            def fetch_ticker(self, s):
                return {"last": price + 0.0}
        old = pe._fetch, pe.CTX.get("make_exchange")
        pe._fetch = lambda ex, sym, tf, *a, **k: feeds.get(tf) or series(86_400_000, [100] * 20)
        pe.CTX["make_exchange"] = lambda *a, **k: Ex()
        with pe.LOCK:
            pe._save(pe._blank())
        try:
            return pe.analyze("okx", "X", cfg=dict(pe._defaults(), mode="bot"))
        finally:
            pe._fetch, pe.CTX["make_exchange"] = old

    def test_aligned_trend_allows_trigger(self):
        for sign, word in ((1, "BUY"), (-1, "SELL")):
            a = self.run_analyze(sign, sign, sign, 100 + sign)
            self.assertEqual((a["h1"], a["m5"], a["final"], a["trigger"], a["status"]), (sign, sign, sign, word, "READY"))

    def test_opposite_or_neutral_blocks(self):
        for h1, m5 in ((1, -1), (-1, 1), (0, 1), (0, -1)):
            a = self.run_analyze(h1, m5, 1)
            self.assertEqual((a["final"], a["status"], a["ready"]), (0, "BLOCKED", False), (h1, m5))
            self.assertTrue(a["blockers"][0])

    def test_trigger_against_final_direction_is_blocked(self):
        a = self.run_analyze(-1, -1, 1, 99)
        self.assertEqual(a["status"], "BLOCKED")
        self.assertIn("SHORT", a["blockers"][0])

    def test_higher_trend_alone_never_enters(self):
        a = self.run_analyze(1, 1, 0, 101)
        self.assertEqual((a["trigger"], a["status"], a["ready"]), ("WAITING", "WAITING", False))

    def test_live_price_flips_direction_without_candle_close(self):
        rising = series(3_600_000, [100 + i for i in range(30)])
        old = pe._fetch
        pe._fetch = lambda *a, **k: rising
        try:
            self.assertEqual(pe.live_direction(None, "X", "1h", 135), 1)
            self.assertEqual(pe.live_direction(None, "X", "1h", 60), -1)
            pe._fetch = lambda *a, **k: series(3_600_000, [100] * 30)
            self.assertEqual(pe.live_direction(None, "X", "1h", 100), 0)
            pe._fetch = lambda *a, **k: series(3_600_000, [100] * 3)
            self.assertEqual(pe.live_direction(None, "X", "1h", 120), 0)
        finally:
            pe._fetch = old


class UniverseTests(unittest.TestCase):
    def test_bot_checks_all_top_30_every_cycle(self):
        seen = []
        old = pe.analyze, pe.CTX.get("get_top_coins")
        pe.analyze = lambda exid, sym, **k: seen.append(sym) or {"dir": 0}
        pe.CTX["get_top_coins"] = lambda exid: [{"symbol": f"C{i}"} for i in range(200)]
        with pe.LOCK:
            pe._save(pe._blank())
        try:
            for _ in range(2):
                pe._entry_cycle(dict(pe._defaults(), exchange="okx"))
        finally:
            pe.analyze, pe.CTX["get_top_coins"] = old
        self.assertEqual(seen, [f"C{i}" for i in range(30)] * 2)


class BackupTests(unittest.TestCase):
    def wipe(self):
        pe._MEM["d"] = None
        if os.path.exists(pe.FILE):
            os.remove(pe.FILE)

    def account(self):
        with pe.LOCK:
            d = pe._blank()
            pos = pe._open(d, "okx", "A", "long", 100, 50, 3, 101, 99, "bot", ["t"])
            pe._close(d, pos, 101, "TAKE PROFIT")
            pe._open(d, "okx", "B", "short", 100, 50, 3, 99, 101, "bot", ["t"])
            d["settings"] = {"leverage": 5}
            pe._save(d)
        return pe.backup()

    def test_restores_after_server_files_are_lost(self):
        saved = json.loads(json.dumps(self.account()))
        self.assertFalse(pe.restore(saved))  # server still has it
        self.wipe()
        self.assertEqual(pe.backup()["sid"], pe.backup()["sid"])
        self.assertTrue(pe.restore(saved))
        now = pe.backup()
        self.assertAlmostEqual(now["balance"], saved["balance"])
        self.assertEqual((len(now["trades"]), len(now["positions"]), now["settings"]), (1, 1, {"leverage": 5}))
        self.assertFalse(pe.restore(saved))

    def test_keeps_trades_made_before_restore(self):
        saved = self.account()
        self.wipe()
        with pe.LOCK:
            d = pe._load()
            pos = pe._open(d, "okx", "C", "long", 100, 50, 3, 101, 99, "bot", ["t"])
            pe._close(d, pos, 101, "TAKE PROFIT")
            gain = d["balance"] - d["start"]
            pe._save(d)
        self.assertTrue(pe.restore(saved))
        now = pe.backup()
        self.assertEqual(len(now["trades"]), 2)
        self.assertAlmostEqual(now["balance"], saved["balance"] + gain)

    def test_reset_is_not_undone_and_bad_backup_rejected(self):
        saved = self.account()
        pe.reset()
        self.assertFalse(pe.restore(saved))
        self.assertEqual(pe.backup()["trades"], [])
        with self.assertRaises(ValueError):
            pe.restore({"sid": "x"})


if __name__ == "__main__":
    unittest.main()
