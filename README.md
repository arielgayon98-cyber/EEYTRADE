# EEYCASCADE — Hybrid EMA Bot

The dashboard paper bot trades fresh 1M EMA4/EMA8 crosses in the direction of the 1H and 5M trend. Keep it in PAPER mode while validating.

## Active dashboard strategy
- **1H main trend (live):** EMA4 above EMA8 = LONG, below = SHORT, equal = NEUTRAL. Uses the latest price; no crossover or candle close needed.
- **5M alignment (live):** same rule; must agree with 1H.
- **Entry trigger:** fresh EMA4/8 cross on the last closed 1M candle, only in the agreed direction.
- **EMA:** 4 and 8, built in (not editable).
- **Filters:** only the 1H + 5M direction.
- **Exit:** TP +0.85% or SL -1.00% from actual entry price (price movement, not leveraged ROI). No EMA cross exit, breakeven move or partial TP. Paper liquidation still applies.
- **Coins:** top 30 by 24h volume, all checked every cycle.
- **Positions:** max open positions 1–5 (default 1).

## Deployment
The dashboard keeps a backup of the paper account in the browser (every 15s while open) and restores it if the server restarts with empty files. It does not keep the bot running while a free host is asleep, and it is per browser; a persistent disk is still the reliable option.

Configure exchange credentials and live-trading flags only as server-side environment variables. Keep paper mode enabled while validating the strategy.

## Files
- `paper_engine.py` — active dashboard paper trading engine.
- `strategy.py` — EMA and entry pattern calculations used by the dashboard engine.
- `server.py` — exchange market data, dashboard API, and scanner.
- `index.html` — dashboard, settings and chart.

Set `PAPER_STATE_FILE=/var/data/paper_state.json` on Render. The included `render.yaml` configures the persistent disk path so paper balance and records survive service restarts and redeploys, provided the disk remains attached.
