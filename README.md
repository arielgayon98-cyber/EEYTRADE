# EEYCASCADE — Hybrid EMA 9/26 Bot

The dashboard paper bot uses a multi-timeframe EMA 9/26 hybrid strategy. Keep it in PAPER mode while validating.

## Active dashboard strategy
- **1H trend filter:** EMA9 above EMA26 permits LONG setups; EMA9 below EMA26 permits SHORT setups.
- **15M entry:** closed-candle Type 5 EMA 9/26 Breakout or Type 2 Pullback & Bounce setup. Both directions are supported.
- **15M confirmation:** EMA9/26 direction must agree with the proposed trade before entry.
- **Chop filter:** ADX(14) calculated from closed 15M candles; when enabled, values below 20 block entries.
- **Exit:** close the open bot position only after a confirmed, closed 15M EMA9/26 crossover against it.
- **Protection:** emergency stop-loss remains independent. TP1 is off in the recommended preset.
- **Positions:** configurable max open positions (1–5). Default 1.
- **Entry quality:** the daily support/resistance distance and minimum R:R filter still apply.

## Recommended starting preset
- EMA: 9/26
- Entry timeframe: 15M
- Entry types: Type 2 (Pullback) and Type 5 (EMA Breakout)
- ADX(14): ON, threshold 20
- 15M alignment: required
- TP1: OFF
- Max positions: 1 (raise up to 5 if you want more concurrent trades)
- Leverage: 3x (testing suggestion, not a guarantee of safety)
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
