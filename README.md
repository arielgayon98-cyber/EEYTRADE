# EEYCASCADE — Hybrid EMA 9/26 Bot

The dashboard paper bot uses a multi-timeframe EMA 9/26 hybrid strategy. Keep it in PAPER mode while validating.

## Active dashboard strategy
- **Entry timeframe (selectable):** 15m · 1h · 4h · 12h — closed-candle Type 2 Pullback & Bounce or Type 5 EMA Breakout.
- **Trend filter (auto-scaled higher):**
  - 15m entry → **1H** trend
  - 1h entry → **4H** trend
  - 4h entry → **12H** trend
  - 12h entry → **1D** trend
- **Confirmation:** entry-TF EMA9/26 direction must agree with the trade.
- **Chop filter:** ADX(14) on entry-TF candles; below 20 blocks entries when enabled.
- **Exit:** confirmed closed EMA9/26 crossover **on the same TF as entry**.
- **Protection:** emergency stop-loss remains independent. TP1 off in recommended preset.
- **Positions:** max open positions 1–5 (default 1).
- **Entry quality:** daily S/R distance + minimum R:R filter.

## Recommended starting preset
- EMA: 9/26
- Entry timeframe: 15m (try 1h/4h for fewer, cleaner signals)
- Entry types: Type 2 (Pullback) and Type 5 (EMA Breakout)
- ADX(14): ON, threshold 20
- TP1: OFF
- Max positions: 1 (up to 5)
- Leverage: 3x (testing only)
- Margin per trade: 10% equity
- Emergency stop: 0.8% price
- Minimum R:R to daily S/R: 1.0

## Deployment
Configure exchange credentials and live-trading flags only as server-side environment variables. Keep paper mode enabled while validating the strategy.

## Files
- `paper_engine.py` — active dashboard paper trading engine.
- `strategy.py` — EMA, entry pattern and ADX calculations used by the dashboard engine.
- `server.py` — exchange market data, dashboard API, and scanner.
- `index.html` — dashboard, settings and chart.

Set `PAPER_STATE_FILE=/var/data/paper_state.json` on Render. The included `render.yaml` configures the persistent disk path so paper balance and records survive service restarts and redeploys, provided the disk remains attached.
