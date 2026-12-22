import unittest
import sys, types
sys.modules.setdefault("ccxt", types.SimpleNamespace())
from ema_cascade_bot import ema_state

class StrategyTests(unittest.TestCase):
    def test_ema_2_4_bullish_and_bearish_closed_cross(self):
        bullish = [[i, 1, 1, 1, v, 1] for i, v in enumerate([100]*20 + [95,90,85,80,75,72,70,80])]
        bearish = [[i, 1, 1, 1, v, 1] for i, v in enumerate([100]*20 + [105,110,115,120,125,130,135,140,126])]
        up = ema_state(bullish)
        down = ema_state(bearish)
        self.assertEqual(up["cross"], 1)
        self.assertGreater(up["fast"], up["slow"])
        self.assertEqual(down["cross"], -1)
        self.assertLess(down["fast"], down["slow"])

if __name__ == "__main__":
    unittest.main()
