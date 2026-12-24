# EEYCASCADE — Hybrid EMA Bot

The dashboard paper bot uses an EMA hybrid strategy with adjustable fast/slow periods. Keep it in PAPER mode while validating.

## Active dashboard strategy
- **Entry timeframe (selectable):** 15m · 1h · 4h · 12h — closed-candle Type 2 Pullback & Bounce (default; Type 5 optional).
- **EMA:** fast and slow periods are set in Settings (default 9/26; fast from 2, slow up to 100).
- **Higher-TF trend filter:** enabled by default. Long only if EMA fast > slow on the next higher TF (15m→1h, 1h→4h, 4h→12h, 12h→1d); short only if fast < slow.
- **Exit:** confirmed closed EMA fast/slow cross against the position (same TF as entry), **plus** fixed TP/SL.
- **Entry reason:** each trade records which type fired and why. Priority is 3 → 4 → 2 → 5 → 1; only one trade is opened per signal.
- **Fixed exits (configurable):** default **TP +1.50%** / **SL −0.75%** (R:R 2:1) from actual entry price (price movement, not leveraged ROI). Pattern stop from the entry type is preferred when tighter (capped at 1.20%).
- **Breakeven lock:** enabled by default — SL moves to entry after +0.6% favorable move.
- **Positions:** max open positions 1–5 (default 1).

## Recommended starting preset
- EMA: 9/26
- Entry timeframe: 15m (try 1h/4h for fewer, cleaner signals)
- Entry types: Type 2 (Pullback) only — enable Type 5 later if needed
- Fixed TP: **+1.50%** price movement
- Fixed SL: **−0.75%** price movement
- Higher-TF filter: ON
- Breakeven lock: ON @ +0.6%
- Daily S/R TP1: OFF
- Max positions: 1 (up to 5)
- Leverage: 3x (testing only)
- Margin per trade: 10% equity

## Why the R:R change
Previous TP +0.85% / SL −1.00% had negative expectancy at ~50% win rate after fees. With 1.50 / 0.75 even a 50% win rate is positive EV before any filter improvement.

## Deployment
Configure exchange credentials and live-trading flags only as server-side environment variables. Keep paper mode enabled while validating the strategy.

## Files
- `paper_engine.py` — active dashboard paper trading engine.
- `strategy.py` — EMA, entry pattern calculations used by the dashboard engine.
- `server.py` — exchange market data, dashboard API, and scanner.
- `index.html` — dashboard, settings and chart.

Set `PAPER_STATE_FILE=/var/data/paper_state.json` on Render. The included `render.yaml` configures the persistent disk path so paper balance and records survive service restarts and redeploys, provided the disk remains attached.
