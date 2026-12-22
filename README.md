# EEYCASCADE — Hybrid EMA Bot

The dashboard paper bot uses an EMA hybrid strategy with adjustable fast/slow periods. Keep it in PAPER mode while validating.

## Active dashboard strategy
- **Entry timeframe (selectable):** 15m · 1h · 4h · 12h — closed-candle Type 2 Pullback & Bounce or Type 5 EMA Breakout.
- **EMA:** fast and slow periods are set in Settings (default 9/26; fast from 2, slow up to 100).
- **Filters:** none. No higher-TF trend, ADX, R:R or daily S/R blocking.
- **Exit:** confirmed closed EMA fast/slow cross against the position that happens after entry, on the same TF as entry.
- **Entry reason:** each trade records which type fired and why. If several types match, priority is 3, 4, 2, 5, 1 and only one trade is opened.
- **Protection:** emergency stop-loss remains independent; wider pattern stops are capped to it. TP1 off in recommended preset.
- **Positions:** max open positions 1–5 (default 1).

## Recommended starting preset
- EMA: 9/26
- Entry timeframe: 15m (try 1h/4h for fewer, cleaner signals)
- Entry types: Type 2 (Pullback) and Type 5 (EMA Breakout)
- TP1: OFF
- Max positions: 1 (up to 5)
- Leverage: 3x (testing only)
- Margin per trade: 10% equity
- Emergency stop: 0.8% price

## Deployment
Configure exchange credentials and live-trading flags only as server-side environment variables. Keep paper mode enabled while validating the strategy.

## Files
- `paper_engine.py` — active dashboard paper trading engine.
- `strategy.py` — EMA, entry pattern and ADX calculations used by the dashboard engine.
- `server.py` — exchange market data, dashboard API, and scanner.
- `index.html` — dashboard, settings and chart.

Set `PAPER_STATE_FILE=/var/data/paper_state.json` on Render. The included `render.yaml` configures the persistent disk path so paper balance and records survive service restarts and redeploys, provided the disk remains attached.
