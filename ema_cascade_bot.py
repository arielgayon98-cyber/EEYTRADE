"""EEYCASCADE — confirmed selected-timeframe EMA2/EMA4 long-only position-lock worker.

BUY: confirmed closed selected-timeframe EMA2 crossover above EMA4 while flat.
EXIT: confirmed closed selected-timeframe EMA2 crossover below EMA4 while long.
Emergency stop loss is independent. No short entries, no other entry filters."""

import csv
import json
import os
import time
from datetime import datetime, timezone

import ccxt

EXCHANGE = os.getenv("EXCHANGE", "bybit").lower()
API_KEY = os.getenv("API_KEY", os.getenv(EXCHANGE.upper() + "_API_KEY", ""))
API_SECRET = os.getenv("API_SECRET", os.getenv(EXCHANGE.upper() + "_API_SECRET", ""))
API_PASS = os.getenv("API_PASSPHRASE", os.getenv(EXCHANGE.upper() + "_API_PASSPHRASE", ""))
SYMBOL = os.getenv("SYMBOL", "BTC/USDT:USDT")
DRY_RUN = os.getenv("DRY_RUN", "true").lower() == "true"
TESTNET = os.getenv("TESTNET", "true").lower() == "true"
LIVE_TRADING_ENABLED = os.getenv("LIVE_TRADING_ENABLED", "false").lower() == "true"
FAST, SLOW = 2, 4
POLL_SECONDS = max(1, int(os.getenv("POLL_SECONDS", "3")))
PAPER_BALANCE = float(os.getenv("PAPER_BALANCE", "1000"))
MIN_LIVE_BALANCE = float(os.getenv("MIN_LIVE_BALANCE", "100"))
POSITION_PCT = float(os.getenv("POSITION_PCT", "10"))
LEVERAGE = int(os.getenv("LEVERAGE", "3"))
STOP_LOSS_PCT = 0.75  # fixed 0.75% price movement (audit R:R fix)
TAKE_PROFIT_PCT = 1.50  # fixed 1.50% price movement (audit R:R fix)
FEE_RATE = float(os.getenv("FEE_RATE", "0.0006"))
TRADE_LOG = os.getenv("TRADE_LOG", "trades.csv")
STATE_FILE = os.getenv("BOT_STATE_FILE", "bot_state.json")
TIMEFRAME = os.getenv("BOT_TIMEFRAME", "4h").lower()
TF_MS = {"5m":300_000,"15m":900_000,"30m":1_800_000,"1h":3_600_000,"2h":7_200_000,"4h":14_400_000}
if TIMEFRAME not in TF_MS:
    raise SystemExit("BOT_TIMEFRAME must be one of: 5m, 15m, 30m, 1h, 2h, 4h")


def ema(values, period):
    if not values:
        raise ValueError("EMA requires candle values")
    alpha = 2.0 / (period + 1.0)
    out = [float(values[0])]
    for value in values[1:]:
        out.append(float(value) * alpha + out[-1] * (1.0 - alpha))
    return out


def candle_set(exchange, timeframe, now_ms=None, limit=100):
    """Return validated closed 4H candles and the optional forming candle."""
    now_ms = now_ms or int(time.time() * 1000)
    raw = exchange.fetch_ohlcv(SYMBOL, timeframe=timeframe, limit=limit)
    if not isinstance(raw, list) or len(raw) < SLOW + 2:
        raise ValueError(f"Insufficient {timeframe} candles")
    raw = sorted(raw, key=lambda x: x[0])
    if any(len(c) < 6 or not all(float(v) == float(v) for v in c[:6]) for c in raw):
        raise ValueError(f"Invalid {timeframe} candle data")
    if any(raw[i][0] >= raw[i + 1][0] for i in range(len(raw) - 1)):
        raise ValueError(f"Duplicate/out-of-order {timeframe} candles")
    tf_ms = TF_MS[timeframe]
    # Exchange feeds may omit the currently forming candle; never infer one.
    forming = raw[-1] if raw[-1][0] + tf_ms > now_ms else None
    closed = raw[:-1] if forming else raw[:]
    if not closed or now_ms - (closed[-1][0] + tf_ms) > tf_ms * 2:
        raise ValueError(f"Stale {timeframe} candle data")
    return closed, forming


def ema_state(closed):
    closes = [float(c[4]) for c in closed]
    f, s = ema(closes, FAST), ema(closes, SLOW)
    direction = 1 if f[-1] > s[-1] else -1 if f[-1] < s[-1] else 0
    cross = 1 if f[-2] <= s[-2] and f[-1] > s[-1] else -1 if f[-2] >= s[-2] and f[-1] < s[-1] else 0
    return {"direction": direction, "cross": cross, "fast": f[-1], "slow": s[-1], "price": closes[-1], "ts": int(closed[-1][0])}




class Bot:
    def __init__(self, exchange=None):
        if not DRY_RUN and not LIVE_TRADING_ENABLED:
            raise SystemExit("LIVE BLOCKED: set LIVE_TRADING_ENABLED=true explicitly")
        if not DRY_RUN and (not API_KEY or not API_SECRET):
            raise SystemExit("LIVE BLOCKED: API_KEY/API_SECRET missing")
        self.ex = exchange or self.make_exchange()
        self.balance = PAPER_BALANCE if DRY_RUN else self.live_balance()
        if not DRY_RUN and self.balance < MIN_LIVE_BALANCE:
            raise SystemExit(f"LIVE BLOCKED: balance below {MIN_LIVE_BALANCE:.2f} USDT")
        if not DRY_RUN:
            try:
                self.ex.set_leverage(LEVERAGE, SYMBOL)
            except Exception as exc:
                print("Leverage setup warning:", exc)
        self.pos = None
        self.last_signal = None
        self.last_exit_cross_ts = 0
        self.last_status = 0
        self.load_state()
        self.sync_live_position()
        print(f"EEYCASCADE started | {EXCHANGE} {SYMBOL} | mode={'DRY_RUN' if DRY_RUN else 'LIVE'} | TESTNET={TESTNET}")

    def make_exchange(self):
        cls = getattr(ccxt, EXCHANGE)
        kwargs = {"apiKey": API_KEY, "secret": API_SECRET, "enableRateLimit": True, "options": {"defaultType": "swap"}}
        if API_PASS:
            kwargs["password"] = API_PASS
        ex = cls(kwargs)
        if TESTNET:
            ex.set_sandbox_mode(True)
        ex.load_markets()
        return ex

    def live_balance(self):
        bal = self.ex.fetch_balance()
        return float((bal.get("USDT") or {}).get("free") or 0)

    def load_state(self):
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                data = json.load(f)
            self.pos = data.get("position") if DRY_RUN else None
            self.last_signal = data.get("last_signal", data.get("last_5m_signal"))
        except (OSError, ValueError, TypeError):
            self.pos = None

    def save_state(self):
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"position": self.pos if DRY_RUN else None, "last_signal": self.last_signal}, f)
        os.replace(tmp, STATE_FILE)

    def sync_live_position(self):
        if DRY_RUN:
            return
        if not self.ex.has.get("fetchPositions"):
            raise RuntimeError("Live mode requires exchange fetchPositions support for duplicate-order protection")
        try:
            positions = self.ex.fetch_positions([SYMBOL])
            active = [p for p in positions if p.get("symbol") == SYMBOL and float(p.get("contracts") or 0) > 0]
            if active:
                if len(active) > 1:
                    raise RuntimeError("Multiple live positions detected; refusing new entries")
                p = active[0]
                self.pos = {"dir": 1 if p.get("side") == "long" else -1, "entry": float(p.get("entryPrice") or 0), "size": float(p.get("contracts") or 0), "sl": 0, "entry_ts": int(time.time()*1000), "synced": True}
                print("[SYNC] Existing exchange position adopted; new entries locked")
        except Exception as exc:
            raise RuntimeError(f"Live position sync failed; safe stop: {exc}")

    def log_trade(self, event, side, amount, price, pnl=0.0, fee=0.0):
        new = not os.path.exists(TRADE_LOG)
        with open(TRADE_LOG, "a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["time", "event", "side", "amount", "price", "pnl", "fee", "balance"])
            w.writerow([datetime.now(timezone.utc).isoformat(), event, side, f"{amount:.8f}", f"{price:.8f}", f"{pnl:.6f}", f"{fee:.6f}", f"{self.balance:.4f}"])

    def order(self, side, amount, reduce=False, params=None):
        amount = float(self.ex.amount_to_precision(SYMBOL, amount))
        if amount <= 0:
            raise ValueError("Order amount rounded to zero")
        print(f"[ORDER] {side} {amount} {SYMBOL} reduce={reduce} dry={DRY_RUN}")
        if DRY_RUN:
            return {"id": "paper"}
        payload = {"reduceOnly": True} if reduce else {}
        payload.update(params or {})
        return self.ex.create_order(SYMBOL, "market", side, amount, None, payload)

    def open(self, direction, price, signal_key):
        if self.pos:
            print("[BLOCK] Existing position; duplicate entry prevented")
            return
        side = "buy" if direction == 1 else "sell"
        if not DRY_RUN:
            self.balance = self.live_balance()
        notional = self.balance * POSITION_PCT / 100.0 * LEVERAGE
        size = notional / price
        size = float(self.ex.amount_to_precision(SYMBOL, size))
        if size <= 0:
            raise ValueError("Calculated order size is zero")
        sl = price * (1 - STOP_LOSS_PCT / 100.0) if direction == 1 else price * (1 + STOP_LOSS_PCT / 100.0)
        tp = price * (1 + TAKE_PROFIT_PCT / 100.0) if direction == 1 else price * (1 - TAKE_PROFIT_PCT / 100.0)
        self.order(side, size)
        if not DRY_RUN:
            try:
                protective_side = "sell" if direction == 1 else "buy"
                self.order(protective_side, size, reduce=True, params={"stopLossPrice": sl})
            except Exception as exc:
                # Do not leave a live entry unprotected if the venue rejects its stop.
                try:
                    self.order("sell" if direction == 1 else "buy", size, reduce=True)
                finally:
                    raise RuntimeError(f"Exchange-side stop placement failed; attempted emergency flatten: {exc}")
        if DRY_RUN:
            fee = notional * FEE_RATE
            self.balance -= fee
            self.log_trade("OPEN", "LONG" if direction == 1 else "SHORT", size, price, fee=fee)
        self.pos = {"dir": direction, "entry": price, "size": size, "sl": sl, "tp": tp, "entry_ts": int(time.time()*1000), "signal_key": signal_key}
        self.last_signal = signal_key
        self.save_state()
        print(f"[OPEN] {'LONG' if direction == 1 else 'SHORT'} @ {price:.8f} TP={tp:.8f} SL={sl:.8f}")

    def close(self, reason, price):
        if not self.pos:
            return
        p = self.pos
        self.order("sell" if p["dir"] == 1 else "buy", p["size"], reduce=True)
        pnl = (price - p["entry"]) * p["size"] * p["dir"]
        fee = price * p["size"] * FEE_RATE
        if DRY_RUN:
            self.balance += pnl - fee
            self.log_trade(reason, "LONG" if p["dir"] == 1 else "SHORT", p["size"], price, pnl, fee)
        else:
            try:
                self.ex.cancel_all_orders(SYMBOL)
            except Exception as exc:
                print("Cancel protective orders warning:", exc)
        print(f"[CLOSE] {reason} @ {price:.8f} PnL={pnl:+.4f}")
        self.pos = None
        self.save_state()

    def snapshot(self):
        now = int(time.time() * 1000)
        closed, _forming = candle_set(self.ex, TIMEFRAME, now, limit=150)
        state = ema_state(closed)
        price = float(self.ex.fetch_ticker(SYMBOL)["last"])
        return {"price": price, "closed_price": state["price"],
                "cross": state["cross"], "candle_ts": state["ts"]}

    def step(self):
        s = self.snapshot()
        price = s["price"]
        # Fixed price-movement exits are checked before the confirmed EMA exit.
        if self.pos:
            direction = self.pos["dir"]
            if self.pos.get("tp") and (price - self.pos["tp"]) * direction >= 0:
                self.close(f"FIXED TAKE PROFIT +{TAKE_PROFIT_PCT}%", price)
                return
            if self.pos.get("sl") and (price - self.pos["sl"]) * direction <= 0:
                self.close(f"FIXED STOP LOSS -{STOP_LOSS_PCT}%", price)
                return
        ts = s["candle_ts"]
        if self.pos:
            # Position lock: ignore every crossover except a valid closed SELL EXIT.
            if s["cross"] == -1 and ts != self.last_exit_cross_ts:
                self.last_exit_cross_ts = ts
                self.close("selected-timeframe EMA2/EMA4 BEARISH CROSS", price)
            return
        # One BUY evaluation per confirmed 4H candle; never enter on a forming candle.
        key = f"{ts}:BUY"
        if ts and s["cross"] == 1 and self.last_signal != key:
            self.last_signal = key
            self.open(1, price, key)
        if time.time() - self.last_status >= 30:
            self.last_status = time.time()
            print(f"[STATUS] 4H close={s['closed_price']:.8f} cross={s['cross']} pos={self.pos}")

    def run(self):
        # Warm-up and avoid trading a crossover already present at startup.
        initial = self.snapshot()
        if initial["cross"]:
            self.last_signal = f"{initial['candle_ts']}:BUY"
            self.save_state()
        while True:
            try:
                self.step()
            except Exception as exc:
                print(f"[SAFE HOLD] {type(exc).__name__}: {exc}; no new order sent")
            time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    Bot().run()
