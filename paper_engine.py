"""EEYCASCADE paper account + hybrid EMA9/26 1H/5M/15M long/short bot.

Entry: closed entry-TF Type 2/5 setups filtered by higher-TF trend + entry-TF EMA alignment + ADX.
Exit: confirmed closed 15M EMA9/26 crossover against the position.
Emergency SL is independent. One bot position at a time."""
import csv
import io
import json
import os
import tempfile
import threading
import time
import uuid
import strategy
from collections import deque

LOCK = threading.RLock()
def _pick_file():
    """Use PAPER_STATE_FILE if writable, else fall back to the app folder (Render free plan has no /var/data)."""
    p = os.getenv("PAPER_STATE_FILE", "paper_state.json")
    try:
        folder = os.path.dirname(p)
        if folder:
            os.makedirs(folder, exist_ok=True)
        with open(p + ".probe", "w") as f:
            f.write("")
        os.remove(p + ".probe")
        return p
    except OSError:
        return os.path.join(os.path.dirname(os.path.abspath(__file__)), "paper_state.json")


FILE = _pick_file()
_MEM = {"d": None}   # in-memory state is authoritative; the file only survives restarts
START = float(os.getenv("PAPER_START_BALANCE", "1000"))
FEE = float(os.getenv("FEE_RATE", "0.0006"))
POLL = max(2, int(os.getenv("BOT_POLL_SECONDS", "5")))
EVAL_PER_CYCLE = int(os.getenv("BOT_EVAL_PER_CYCLE", "12"))
TF_MS = {"5m":300_000,"15m":900_000,"30m":1_800_000,"1h":3_600_000,"2h":7_200_000,
         "4h":14_400_000,"12h":43_200_000,"1d":86_400_000}
TIMEFRAMES = tuple(TF_MS)
ENTRY_TFS = ("15m", "1h", "4h", "12h")
# Higher-TF trend filter for each entry timeframe (more accurate, less noise)
TREND_TF = {"15m": "1h", "1h": "4h", "4h": "12h", "12h": "1d"}
GATES = {"ema_hybrid": TIMEFRAMES}
GATE_TEXT = {"ema_hybrid": "Higher-TF EMA9/26 trend · entry TF pullback/breakout · same-TF exit · ADX14"}

CTX = {}          # injected by server.attach(): make_exchange, get_top_coins, ensure_scanner, classify, ema_series
MARKS = {}        # (exchange, symbol) -> last price seen by the engine
EVAL = {}         # "exchange:symbol" -> last bot evaluation (for scanner tags)
LOG = deque(maxlen=150)
BOT = {"started": False, "cycle": 0, "last": 0, "state": "starting", "error": None, "live": 0,
       "scanned": 0, "total": 0, "evaluated": 0, "opened": 0, "blocks": {}, "mark_error": None}
_last_block = {}
_last_exit_cross = {}
_scan_cursor = 0
# First observation after process start is a warm-up only. This prevents a stale
# crossover already present at boot from being treated as a brand-new entry.
_startup_seen = set()
_PERSISTENCE = {"ok": True, "path": FILE, "error": None}


def _ts():
    return int(time.time() * 1000)


def log(kind, text, sym=None):
    LOG.appendleft({"t": _ts(), "kind": kind, "symbol": sym, "text": text})


# ------------------------------------------------------------------ state file
def _blank():
    return {"v": 2, "start": START, "balance": START, "realized": 0.0, "fees": 0.0,
            "positions": [], "history": [], "trades": [], "signals": {}, "settings": {}}


def _load():
    if _MEM["d"] is not None:
        return json.loads(_MEM["d"])
    try:
        with open(FILE, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return _blank()
    if not isinstance(d, dict) or "balance" not in d:
        return _blank()
    if d.get("v") != 2:  # migrate the old v1.1 paper file
        realized = float(d.get("realized", 0) or 0)
        n = _blank()
        n["balance"] = float(d["balance"]) + realized
        n["realized"] = realized
        for p in d.get("positions") or []:
            try:
                q, e = float(p["qty"]), float(p["entryPrice"])
                p.update({"leverage": 1, "margin": q * e, "notional": q * e, "source": "manual",
                          "entryReason": ["Manual order (opened before v1.2)"], "entryFee": 0.0,
                          "locked": False, "liqPrice": 0.0, "initialStop": p.get("stopLoss")})
                n["positions"].append(p)
            except (KeyError, TypeError, ValueError):
                pass
        return n
    for k, v in _blank().items():
        d.setdefault(k, v)
    return d


def _save(d):
    d["history"] = d["history"][-300:]
    d["trades"] = d["trades"][-1000:]
    if len(d["signals"]) > 400:
        d["signals"] = dict(sorted(d["signals"].items(), key=lambda kv: kv[1])[-300:])
    raw = json.dumps(d, separators=(",", ":"))
    tmp = FILE + ".tmp"
    try:
        folder = os.path.dirname(os.path.abspath(FILE))
        os.makedirs(folder, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, FILE)
        # Persist the directory entry too, so an atomic replace survives a host crash.
        try:
            fd = os.open(folder, os.O_RDONLY)
            try: os.fsync(fd)
            finally: os.close(fd)
        except OSError:
            pass
        _MEM["d"] = raw
        _PERSISTENCE.update(ok=True, path=FILE, error=None)
    except OSError as exc:
        _PERSISTENCE.update(ok=False, path=FILE, error=str(exc)[:180])
        log("error", f"Paper state could not be saved to disk: {exc}")
        raise RuntimeError(f"Paper persistence failed; refusing to report a durable save: {exc}")


# ------------------------------------------------------------------ settings
def _defaults():
    return {"mode": os.getenv("BOT_MODE", "bot").lower(), "exchange": CTX.get("default_exchange", "okx"),
            "gate": "ema_hybrid", "leverage": int(os.getenv("BOT_LEVERAGE", "3")),
            "margin_pct": float(os.getenv("BOT_MARGIN_PCT", "10")), "max_positions": 1,
            "sl_pct": float(os.getenv("BOT_SL_PCT", "0.8")), "rr": 0.0,
            "lock": False, "lock_at": 0.6, "exit15": True, "exit_tf": "15m", "timeframe": "15m", "types": [2, 5], "preset": 4, "f15": True, "min_rr": 1.0, "tp1": False, "ema": "9/26", "adx": True, "adx_live": False}

def _settings(d):
    s = _defaults()
    saved = d.get("settings") or {}
    s.update(saved)
    if saved and saved.get("preset", 0) < 4:  # migrate to selectable entry TF preset
        if s.get("timeframe") not in ENTRY_TFS:
            s["timeframe"] = "15m"
        s.update(types=s.get("types") or [2, 5], preset=4)
        if not s.get("types"):
            s["types"] = [2, 5]
    # Enforce fixed strategy pieces; timeframe + max_positions + types are user-configurable.
    entry = s.get("timeframe") if s.get("timeframe") in ENTRY_TFS else "15m"
    s.update({"gate": "ema_hybrid", "rr": 0.0, "lock": False, "exit15": True,
              "timeframe": entry, "exit_tf": entry, "f15": True, "adx_live": False, "ema": "9/26",
              "trend_tf": TREND_TF[entry]})
    try:
        s["max_positions"] = max(1, min(5, int(s.get("max_positions", 1))))
    except (TypeError, ValueError):
        s["max_positions"] = 1
    return s

def clean_settings(patch, cur):
    s = dict(cur)
    for k, v in (patch or {}).items():
        if k in ("mode", "exchange", "leverage", "margin_pct", "sl_pct", "types", "f15", "min_rr", "tp1", "ema", "adx", "adx_live", "max_positions", "timeframe"):
            s[k] = v
    try:
        s["mode"] = str(s["mode"]).lower()
        s["exchange"] = str(s["exchange"]).lower()
        s["leverage"] = int(float(s["leverage"]))
        s["margin_pct"] = float(s["margin_pct"])
        s["sl_pct"] = float(s["sl_pct"])
        s["min_rr"] = float(s["min_rr"])
        s["types"] = sorted({int(x) for x in s["types"]} & {1, 2, 3, 4, 5})
        s["f15"] = bool(s["f15"])
        s["tp1"] = bool(s["tp1"])
        s["adx"] = bool(s["adx"])
        s["adx_live"] = bool(s["adx_live"])
        s["max_positions"] = int(float(s.get("max_positions", 1)))
        s["timeframe"] = str(s.get("timeframe", "15m")).lower()
    except (TypeError, ValueError):
        raise ValueError("Invalid number in bot settings")
    if s["timeframe"] not in ENTRY_TFS:
        raise ValueError("Entry TF must be 15m, 1h, 4h, or 12h")
    s.update({"gate": "ema_hybrid", "rr": 0.0, "lock": False, "exit15": True,
              "exit_tf": s["timeframe"], "f15": True, "adx_live": False, "ema": "9/26",
              "trend_tf": TREND_TF[s["timeframe"]]})
    if s["ema"] not in strategy.PERIODS: raise ValueError("EMA must be 9/15 or 9/26")
    if not s["types"]: raise ValueError("Pumili ng kahit isang entry type")
    if not 0 <= s["min_rr"] <= 10: raise ValueError("Min R:R must be 0-10")
    if not 1 <= s["max_positions"] <= 5: raise ValueError("Max positions must be 1-5")
    if s["mode"] not in ("bot", "manual"):
        raise ValueError("mode must be bot or manual")
    ex_ok = CTX.get("exchanges")
    if ex_ok and s["exchange"] not in ex_ok:
        raise ValueError("Unsupported exchange")
    if not 1 <= s["leverage"] <= 125: raise ValueError("Leverage must be 1-125x")
    if not 1 <= s["margin_pct"] <= 100: raise ValueError("Margin per trade must be 1-100% of equity")
    if not 0.1 <= s["sl_pct"] <= 20: raise ValueError("Emergency SL must be 0.1-20%")
    if s["sl_pct"] >= 100.0 / s["leverage"] * 0.9:
        raise ValueError("Emergency SL is too wide for the selected leverage")
    return s

def update_settings(patch):
    with LOCK:
        d = _load()
        s = clean_settings(patch, _settings(d))
        d["settings"] = s
        _save(d)
    log("info", f"Settings saved: {s['mode'].upper()} · EMA{s['ema']} 1H/5M/15M · {s['leverage']}x · {s['margin_pct']}% margin · max 1 position · emergency SL {s['sl_pct']}%")
    return s


# ------------------------------------------------------------------ account maths
def _account(d):
    unreal = sum(float(p.get("unrealizedPnl") or 0) for p in d["positions"])
    used = sum(float(p["margin"]) for p in d["positions"])
    equity = d["balance"] + unreal
    return {"equity": equity, "unrealized": unreal, "used": used,
            "available": max(0.0, min(d["balance"], equity) - used)}


def _dir(side):
    return 1 if side == "long" else -1


def _event(d, typ, pos, text, pnl=None):
    d["history"].append({"t": _ts(), "type": typ, "symbol": pos["symbol"], "side": pos["side"], "text": text, "pnl": pnl})


def _open(d, exid, sym, side, price, margin, lev, tp, sl, source, reasons):
    if price <= 0:
        raise ValueError("Valid market price unavailable")
    if margin <= 0:
        raise ValueError("Margin must be greater than 0")
    if any(p["exchange"] == exid and p["symbol"] == sym for p in d["positions"]):
        raise ValueError("You already have a paper position on this symbol. Close it first.")
    acc = _account(d)
    if margin > acc["available"] + 1e-9:
        raise ValueError(f"Not enough available margin ({acc['available']:.2f} USDT)")
    dirn = _dir(side)
    if tp and (tp - price) * dirn <= 0:
        raise ValueError("TP must be beyond the entry price in the profit direction")
    if sl and (price - sl) * dirn <= 0:
        raise ValueError("SL must be on the loss side of the entry price")
    notional = margin * lev
    qty = notional / price
    fee = notional * FEE
    d["balance"] -= fee
    d["fees"] += fee
    liq = price * (1 - 1.0 / lev + 0.005) if dirn == 1 else price * (1 + 1.0 / lev - 0.005)
    pos = {"id": uuid.uuid4().hex[:10], "exchange": exid, "symbol": sym, "side": side, "qty": qty,
           "entryPrice": price, "markPrice": price, "leverage": lev, "margin": margin, "notional": notional,
           "takeProfit": tp or None, "stopLoss": sl or None, "initialStop": sl or None, "liqPrice": liq,
           "locked": False, "entryFee": fee, "openedAt": _ts(), "source": source, "entryReason": reasons}
    d["positions"].append(pos)
    _event(d, "OPEN", pos, f"{side.upper()} @ {price:g} · {lev}x · margin {margin:.2f} · " + "; ".join(reasons))
    return pos


def _close(d, pos, price, reason):
    dirn = _dir(pos["side"])
    liquidated = reason.startswith("LIQUIDATED")
    gross = -pos["margin"] if liquidated else (price - pos["entryPrice"]) * pos["qty"] * dirn
    fee = 0.0 if liquidated else price * pos["qty"] * FEE
    d["balance"] += gross - fee
    d["fees"] += fee
    net = gross - fee - float(pos.get("entryFee", 0.0))
    d["realized"] += net
    d["positions"] = [p for p in d["positions"] if p["id"] != pos["id"]]
    now = _ts()
    tr = {"id": pos["id"], "exchange": pos["exchange"], "symbol": pos["symbol"], "side": pos["side"], "qty": pos["qty"],
          "leverage": pos["leverage"], "margin": pos["margin"], "entryPrice": pos["entryPrice"], "exitPrice": price,
          "takeProfit": pos.get("takeProfit"), "stopLoss": pos.get("initialStop"), "pnl": net, "grossPnl": gross,
          "fees": float(pos.get("entryFee", 0.0)) + fee, "pnlPct": net / pos["margin"] * 100 if pos["margin"] else 0.0,
          "result": "WIN" if net > 1e-9 else "LOSS" if net < -1e-9 else "BE", "openedAt": pos["openedAt"], "closedAt": now,
          "durationSec": int((now - pos["openedAt"]) / 1000), "source": pos.get("source", "manual"),
          "entryReason": pos.get("entryReason") or [], "exitReason": reason}
    d["trades"].append(tr)
    _event(d, "CLOSE", pos, f"{reason} · exit {price:g} · net {net:+.2f} USDT", net)
    log("exit", f"{pos['symbol'].split('/')[0]} {pos['side'].upper()} closed {net:+.2f} USDT ({tr['pnlPct']:+.1f}%) · {reason}", pos["symbol"])
    _last_exit_cross.pop(pos["id"], None)
    return tr


def _apply_exits(d):
    """Emergency stop/liquidation only. EMA exit is handled on confirmed 4H candles."""
    changed = False
    for pos in list(d["positions"]):
        mark = MARKS.get((pos["exchange"], pos["symbol"]))
        if not mark: continue
        dirn = _dir(pos["side"])
        first = pos.get("initialStop")
        if (pos.get("source") == "bot" and first and not pos.get("locked")
                and (mark - pos["entryPrice"]) * dirn >= (pos["entryPrice"] - first) * dirn):
            pos.update(stopLoss=pos["entryPrice"], locked=True)
            changed = True
        liq, sl = pos.get("liqPrice") or 0, pos.get("stopLoss")
        if liq and (mark - liq) * dirn <= 0:
            _close(d, pos, liq, f"LIQUIDATED at {liq:g} ({pos['leverage']}x)")
            changed = True
        elif pos.get("tp1Done") is False and pos.get("takeProfit") and (mark - pos["takeProfit"]) * dirn >= 0:
            part = dict(pos, id=pos["id"] + "-tp1", qty=pos["qty"] / 2, margin=pos["margin"] / 2,
                        entryFee=pos.get("entryFee", 0.0) / 2)
            _close(d, part, mark, "TP1 · 1D " + ("resistance" if dirn == 1 else "support") + " (50%)")
            for k in ("qty", "margin", "notional", "entryFee"):
                pos[k] /= 2
            pos.update(tp1Done=True, stopLoss=pos["entryPrice"])
            changed = True
        elif pos.get("tp1Done") is None and pos.get("takeProfit") and (mark - pos["takeProfit"]) * dirn >= 0:
            _close(d, pos, mark, f"TAKE PROFIT hit @ {pos['takeProfit']:g}")
            changed = True
        elif sl and (mark - sl) * dirn <= 0:
            _close(d, pos, mark, f"STOP LOSS hit @ {sl:g}")
            changed = True
    return changed


# ------------------------------------------------------------------ analysis
_CANDLES = {}
_NET = threading.Lock()
_last_call = [0.0]


def _fetch(ex, sym, tf, limit=100, ttl=None):
    """Shared by bot and scanner: refetch only after a new candle closes, and pace the requests."""
    key = (getattr(ex, "id", None) or id(ex), sym, tf, limit, ttl)
    hit = _CANDLES.get(key)
    if hit and time.time() < hit[0]:
        return hit[1]
    with _NET:
        time.sleep(max(0.0, _last_call[0] + 0.2 - time.time()))
        _last_call[0] = time.time()
        raw = ex.fetch_ohlcv(sym, timeframe=tf, limit=limit)
    if not raw or len(raw) < 12:
        raise RuntimeError(f"not enough {tf} candles")
    raw = sorted(raw, key=lambda c: c[0])
    step = min(TF_MS.get(tf, 3_600_000), 3_600_000) / 1000
    _CANDLES[key] = (time.time() + ttl if ttl else (time.time() // step + 1) * step + 2, raw)
    return raw


def _split(raw, tf):
    forming = raw[-1] if raw[-1][0] + TF_MS[tf] > _ts() else None
    return (raw[:-1] if forming else raw), forming





def analyze(exid, sym, gate=None, full=True, timeframe=None, cfg=None):
    """Entry-TF pullback/breakout + higher-TF trend filter + ADX + daily S/R."""
    s = cfg or _settings(_load())
    strategy.set_ema(s["ema"])
    entry_tf = s.get("timeframe") if s.get("timeframe") in ENTRY_TFS else "15m"
    trend_tf = TREND_TF[entry_tf]
    ex = CTX["make_exchange"](exid, tag="bot")
    c_entry, _ = _split(_fetch(ex, sym, entry_tf, 120), entry_tf)
    price, ts = float(c_entry[-1][4]), int(c_entry[-1][0])
    hit = strategy.signal(c_entry, s["types"])
    out = {"symbol": sym, "exchange": exid, "price": price, "m5Ts": ts, "entryTf": entry_tf,
           "trendTf": trend_tf, "exitTf": entry_tf, "dir": 0, "ready": False,
           "type": None, "sl": None, "tp1": None, "rr": None, "res": None, "sup": None, "d15": 0, "d1h": 0,
           "reasons": [], "blockers": [], "verdict": "WAIT"}
    if not hit and not full:
        return out
    # Confirmation + ADX on entry TF; trend filter on the higher TF.
    c_trend, _ = _split(_fetch(ex, sym, trend_tf, 120), trend_tf)
    daily, _ = _daily(ex, sym)
    out["d15"] = strategy.cross_state(c_entry)[0]   # entry-TF EMA direction (confirmation)
    out["d1h"] = strategy.cross_state(c_trend)[0]  # higher-TF trend filter
    out["adx"] = strategy.adx(c_entry, 14)
    out["res"], out["sup"] = strategy.daily_levels(daily, price)
    if not hit:
        out["blockers"] = [f"Walang {entry_tf} setup"]
        return out
    d, typ, sl = hit
    sl = min_stop(price, sl, d)
    tp = out["res"] if d == 1 else out["sup"]
    risk = (price - sl) * d
    rr = (tp - price) * d / risk if tp and risk > 0 else None
    why = []
    if s["adx"] and out["adx"] < 20: why.append("sideways (ADX < 20)")
    if out["d1h"] != d: why.append(f"{trend_tf} EMA trend hindi align")
    if out["d15"] != d: why.append(f"{entry_tf} EMA confirmation hindi align")
    if risk <= 0 or risk / price * 100 > s["sl_pct"]: why.append("stop lampas sa max SL")
    if rr is None: why.append("walang daily level")
    elif rr < s["min_rr"]: why.append("masyadong malapit ang daily S/R")
    side = "LONG" if d == 1 else "SHORT"
    out.update(dir=d, type=typ, sl=sl, tp1=tp, rr=rr, blockers=why, ready=not why,
               reasons=[f"{entry_tf} {side} · Type {typ} {strategy.NAMES[typ]}"],
               verdict=f"{side} READY" if not why else f"{side} BLOCKED")
    return out


def _daily(ex, sym):
    raw = _fetch(ex, sym, "1d", 120)
    return (raw[:-1] if raw[-1][0] + 86_400_000 > _ts() else raw), None


# ------------------------------------------------------------------ bot cycles
def _bump(blocks, key):
    blocks[key] = blocks.get(key, 0) + 1


MIN_SL = 0.004   # stops closer than 0.4% are noise and fees


def min_stop(price, sl, d):
    return price - d * max((price - sl) * d, price * MIN_SL)


def entry_block(a, px, s):
    """Why a signal can no longer be filled at the live price (None = OK to enter)."""
    d, sl, tp = a["dir"], a["sl"], a["tp1"]
    planned, risk = (a["price"] - sl) * d, (px - sl) * d
    if px <= 0 or risk <= 0:
        return "lampas na sa SL ang presyo"
    if abs(px - a["price"]) > planned * 0.3:
        return "nakalayo na ang presyo sa signal"
    if risk / px * 100 > s["sl_pct"]:
        return "stop lampas sa max SL"
    if (tp - px) * d / risk < s["min_rr"]:
        return "masyadong malapit ang daily S/R"
    return None


def _entry_cycle(s):
    global _scan_cursor
    exid = s["exchange"]
    coins = CTX["get_top_coins"](exid)
    if coins:
        start = _scan_cursor % len(coins)
        coins = (coins[start:] + coins[:start])[:max(1, EVAL_PER_CYCLE)]
        _scan_cursor = (start + len(coins)) % max(1, len(CTX["get_top_coins"](exid)))
    with LOCK:
        d = _load()
        # One global bot position lock. Any existing position blocks another BUY.
        if len(d["positions"]) >= s["max_positions"]:
            BOT.update(live=0, scanned=0, total=0, evaluated=0, opened=0, blocks={"max positions reached": 1}, state="holding")
            return
    evaluated = opened = 0
    blocks = {}
    for coin in coins:
        sym = coin["symbol"]
        try: a = analyze(exid, sym, full=False, cfg=s)
        except Exception as exc:
            _bump(blocks, "data error")
            BOT["error"] = f"{sym}: {str(exc)[:100]}"
            continue
        evaluated += 1
        warm_key = f"{exid}:{sym}"
        first = warm_key not in _startup_seen
        _startup_seen.add(warm_key)
        if not a["dir"]: continue
        entry_tf = a.get("entryTf") or s.get("timeframe") or "15m"
        tf_ms = TF_MS.get(entry_tf, TF_MS["15m"])
        if first or _ts() - (a["m5Ts"] + tf_ms) > tf_ms:
            _bump(blocks, "lumang signal"); continue
        if not a["ready"]:
            for why in a["blockers"]: _bump(blocks, why)
            continue
        key = f"{exid}:{sym}:{a['m5Ts']}:{a['dir']}"
        try:
            px = float(CTX["make_exchange"](exid, tag="bot").fetch_ticker(sym).get("last") or 0)
        except Exception:
            _bump(blocks, "data error"); continue
        why = entry_block(a, px, s)
        if not why:
            a["sl"] = min_stop(px, a["sl"], a["dir"])
            why = entry_block(dict(a, price=px), px, s)
        if why:
            _bump(blocks, why); continue
        with LOCK:
            d = _load()
            if len(d["positions"]) >= s["max_positions"]:
                _bump(blocks, f"max positions ({s['max_positions']})")
                break
            if key in d["signals"] or any(p["exchange"] == exid and p["symbol"] == sym for p in d["positions"]):
                continue
            acc = _account(d)
            margin = min(acc["equity"] * s["margin_pct"] / 100.0, acc["available"])
            if margin < 5:
                _bump(blocks, "not enough free margin"); continue
            side = "long" if a["dir"] == 1 else "short"
            try: pos = _open(d, exid, sym, side, px, margin, s["leverage"], a["tp1"] if s["tp1"] else 0, a["sl"], "bot", a["reasons"])
            except ValueError as exc:
                log("block", f"{sym}: {exc}", sym); continue
            if s["tp1"]:
                pos["tp1Done"] = False
            d["signals"][key] = _ts(); _save(d)
            MARKS[(exid, sym)] = px
            opened += 1
            full = len(d["positions"]) >= s["max_positions"]
        log("entry", f"{sym.split('/')[0]} {side.upper()} @ {px:g} · {a['reasons'][0]} · SL {a['sl']:g}", sym)
        if full:
            break
    BOT.update(live=0, scanned=evaluated, total=evaluated, evaluated=evaluated, opened=opened, blocks=blocks, state="holding" if opened else "scanning")

def _exit_cross_cycle():
    """Close on a closed entry-TF EMA cross against the position."""
    with LOCK:
        cand = [p for p in _load()["positions"] if p.get("source") == "bot"]
    s = _settings(_load())
    name = s["ema"]
    exit_tf = s.get("exit_tf") if s.get("exit_tf") in TF_MS else (s.get("timeframe") if s.get("timeframe") in ENTRY_TFS else "15m")
    strategy.set_ema(name)
    for pos in cand:
        try:
            ex = CTX["make_exchange"](pos["exchange"], tag="bot")
            c_exit, _ = _split(_fetch(ex, pos["symbol"], exit_tf, 60), exit_tf)
        except Exception:
            continue
        trend = strategy.cross_state(c_exit)[0]
        if trend != -_dir(pos["side"]) or c_exit[-1][0] + TF_MS[exit_tf] <= pos["openedAt"]:
            continue
        with LOCK:
            d = _load()
            live = next((p for p in d["positions"] if p["id"] == pos["id"]), None)
            if live:
                px = MARKS.get((live["exchange"], live["symbol"])) or float(c_exit[-1][4])
                _close(d, live, px, f"{exit_tf} EMA {name} cross laban sa posisyon")
                _save(d)


def tick():
    with LOCK:
        d = _load()
        s = _settings(d)
        watch = {(p["exchange"], p["symbol"]) for p in d["positions"]}
    for exid, sym in watch:
        try:
            px = float(CTX["make_exchange"](exid, tag="bot").fetch_ticker(sym).get("last") or 0)
            if px > 0:
                MARKS[(exid, sym)] = px
            BOT["mark_error"] = None
        except Exception as exc:
            BOT["mark_error"] = f"{sym}: {str(exc)[:80]}"
    with LOCK:
        d = _load()
        if _apply_exits(d):
            _save(d)
    BOT["cycle"] += 1
    if s["mode"] != "bot":
        BOT["state"] = "manual"
        return
    _exit_cross_cycle()
    _entry_cycle(s)


def _loop():
    while True:
        try:
            tick()
            BOT["error"] = BOT["error"] if BOT.get("state") == "scanning" else None
        except Exception as exc:
            BOT["error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
        BOT["last"] = _ts()
        time.sleep(POLL)


def attach(**ctx):
    CTX.update(ctx)


def start():
    if BOT["started"]:
        return
    BOT["started"] = True
    log("info", "Bot engine started")
    threading.Thread(target=_loop, daemon=True, name="eey-bot").start()


# ------------------------------------------------------------------ API helpers
def stats(d):
    t = d["trades"]
    w = [x for x in t if x["pnl"] > 1e-9]
    l = [x for x in t if x["pnl"] < -1e-9]
    gp, gl = sum(x["pnl"] for x in w), -sum(x["pnl"] for x in l)
    bt = [x for x in t if x.get("source") == "bot"]
    return {"trades": len(t), "wins": len(w), "losses": len(l), "winRate": (len(w) / len(t) * 100) if t else None,
            "avgWin": gp / len(w) if w else 0.0, "avgLoss": -gl / len(l) if l else 0.0,
            "profitFactor": (gp / gl) if gl else None, "best": max((x["pnl"] for x in t), default=0.0),
            "worst": min((x["pnl"] for x in t), default=0.0), "botTrades": len(bt),
            "botPnl": sum(x["pnl"] for x in bt)}


def snapshot():
    with LOCK:
        d = _load()
    for p in d["positions"]:
        m = MARKS.get((p["exchange"], p["symbol"])) or p.get("markPrice") or p["entryPrice"]
        p["markPrice"] = m
        p["unrealizedPnl"] = (m - p["entryPrice"]) * p["qty"] * _dir(p["side"])
        p["pnlPct"] = p["unrealizedPnl"] / p["margin"] * 100 if p["margin"] else 0.0
    acc = _account(d)
    cum, curve = d["start"], [d["start"]]
    for t in d["trades"]:
        cum += t["pnl"]
        curve.append(cum)
    curve.append(acc["equity"])
    return {"mode": "paper", "start": d["start"], "balance": d["balance"], "realizedPnl": d["realized"], "fees": d["fees"],
            "equity": acc["equity"], "unrealizedPnl": acc["unrealized"], "usedMargin": acc["used"], "available": acc["available"],
            "positions": d["positions"], "trades": d["trades"][-150:][::-1], "stats": stats(d), "curve": curve[-120:],
            "settings": _settings(d), "persistence": dict(_PERSISTENCE)}


def bot_status():
    with LOCK:
        d = _load()
        s = _settings(d)
    st = dict(BOT)
    st["open"] = len(d["positions"])
    st["botOpen"] = len([p for p in d["positions"] if p.get("source") == "bot"])
    return {"settings": s, "gates": GATE_TEXT, "status": st, "log": list(LOG)[:80], "now": _ts()}


def manual_open(exid, sym, side, price, margin, lev, tp, sl):
    with LOCK:
        d = _load()
        s = _settings(d)
        lev = int(lev or s["leverage"])
        if not 1 <= lev <= 125:
            raise ValueError("Leverage must be 1-125x")
        pos = _open(d, exid, sym, side, price, margin, lev, tp, sl, "manual", ["Manual order by you" + (" · TP/SL set by you" if tp or sl else "")])
        _save(d)
        MARKS[(exid, sym)] = price
    log("entry", f"MANUAL {sym.split('/')[0]} {side.upper()} @ {price:g} · {lev}x", sym)
    return pos


def manual_close(exid, sym, pid, price):
    closed = []
    with LOCK:
        d = _load()
        target = [p for p in d["positions"] if (pid and p["id"] == pid) or (not pid and p["exchange"] == exid and p["symbol"] == sym)]
        for p in target:
            px = price if (not pid or (p["exchange"] == exid and p["symbol"] == sym)) else (MARKS.get((p["exchange"], p["symbol"])) or p.get("markPrice") or p["entryPrice"])
            closed.append(_close(d, p, px, "MANUAL close by you"))
        if closed:
            _save(d)
    return closed


def reset():
    with LOCK:
        d = _load()
        n = _blank()
        n["settings"] = d.get("settings") or {}
        _save(n)
    MARKS.clear()
    EVAL.clear()
    _startup_seen.clear()
    log("info", f"Paper account reset to {START:g} USDT")


def trades_csv():
    with LOCK:
        d = _load()
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["closed_at_utc", "symbol", "side", "leverage", "margin", "entry", "exit", "qty", "net_pnl", "pnl_pct_of_margin",
                "fees", "result", "source", "duration_sec", "entry_reason", "exit_reason"])
    for t in d["trades"]:
        w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(t["closedAt"] / 1000)), t["symbol"], t["side"], t["leverage"],
                    f"{t['margin']:.4f}", t["entryPrice"], t["exitPrice"], f"{t['qty']:.8f}", f"{t['pnl']:.4f}", f"{t['pnlPct']:.2f}",
                    f"{t['fees']:.4f}", t["result"], t["source"], t["durationSec"], " | ".join(t["entryReason"]), t["exitReason"]])
    return out.getvalue()
