"""EEYCASCADE paper account + hybrid EMA long/short bot.

Direction: live EMA4/EMA8 on 1H (main) and 5M (alignment); both must agree.
Entry: closed 1M candles, EMA4/EMA8 pullback or EMA breakout.
Exit: fixed TP or fixed SL only (plus liquidation, as on a real exchange)."""
import csv
import io
import json
import math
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
TOP_N = 30  # bot and scanner universe: top coins by 24h volume, all checked every cycle so 1M triggers are seen in time
TF_MS = {"1m":60_000,"5m":300_000,"15m":900_000,"30m":1_800_000,"1h":3_600_000,"2h":7_200_000,
         "4h":14_400_000,"12h":43_200_000,"1d":86_400_000}
TIMEFRAMES = tuple(TF_MS)
TREND_TF, ALIGN_TF, ENTRY_TF = "1h", "5m", "1m"
DIR_NAME = {1: "LONG", -1: "SHORT", 0: "NEUTRAL"}
ENTRY_TYPES = (2, 5)  # pullback, EMA breakout
GATES = {"ema_hybrid": TIMEFRAMES}
GATE_TEXT = {"ema_hybrid": "1H + 5M live EMA4/8 direction · 1M pullback/breakout entry · TP/SL exit only"}

CTX = {}          # injected by server.attach(): make_exchange, get_top_coins, ensure_scanner, classify, ema_series
MARKS = {}        # (exchange, symbol) -> last price seen by the engine
EVAL = {}         # "exchange:symbol" -> last bot evaluation (for scanner tags)
LOG = deque(maxlen=150)
BOT = {"started": False, "cycle": 0, "last": 0, "state": "starting", "error": None, "live": 0,
       "scanned": 0, "total": 0, "evaluated": 0, "opened": 0, "blocks": {}, "mark_error": None}
_last_block = {}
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
            "positions": [], "history": [], "trades": [], "signals": {}, "settings": {},
            "sid": uuid.uuid4().hex, "reset_at": 0}


def _load():
    if _MEM["d"] is None:
        _MEM["d"] = json.dumps(_read(), separators=(",", ":"))
    return json.loads(_MEM["d"])


def _read():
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
            "sl_pct": FIXED_SL_PCT, "tp_pct": FIXED_TP_PCT, "rr": 0.0,
            "timeframe": ENTRY_TF, "types": list(ENTRY_TYPES), "tp1": False,
            "ema_fast": strategy.FAST, "ema_slow": strategy.SLOW}

def _settings(d):
    s = _defaults()
    saved = d.get("settings") or {}
    s.update(saved)
    _fix(s)
    try:
        s["max_positions"] = max(1, min(5, int(s.get("max_positions", 1))))
    except (TypeError, ValueError):
        s["max_positions"] = 1
    return s

def _fix(s):
    """Built-in strategy values; saved settings from older versions cannot override them."""
    try:
        types = sorted({int(x) for x in s.get("types") or []} & set(ENTRY_TYPES))
    except (TypeError, ValueError):
        types = []
    s.update({"gate": "ema_hybrid", "rr": 0.0, "timeframe": ENTRY_TF, "types": types or list(ENTRY_TYPES),
              "ema_fast": strategy.FAST, "ema_slow": strategy.SLOW, "ema": f"{strategy.FAST}/{strategy.SLOW}",
              "sl_pct": FIXED_SL_PCT, "tp_pct": FIXED_TP_PCT, "tp1": False})
    for old in ("lock", "lock_at", "exit15", "exit_tf", "preset"):
        s.pop(old, None)
    return s


def clean_settings(patch, cur):
    s = dict(cur)
    for k, v in (patch or {}).items():
        if k in ("mode", "exchange", "leverage", "margin_pct", "types", "max_positions"):
            s[k] = v
    try:
        s["mode"] = str(s["mode"]).lower()
        s["exchange"] = str(s["exchange"]).lower()
        s["leverage"] = int(float(s["leverage"]))
        s["margin_pct"] = float(s["margin_pct"])
        s["types"] = sorted({int(x) for x in s["types"]} & set(ENTRY_TYPES))
        s["max_positions"] = int(float(s.get("max_positions", 1)))
    except (TypeError, ValueError):
        raise ValueError("Invalid number in bot settings")
    if not s["types"]: raise ValueError("Pumili ng kahit isang entry type")
    _fix(s)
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
    log("info", f"Settings saved: {s['mode'].upper()} · EMA{s['ema']} · {s['timeframe']} · {s['leverage']}x · {s['margin_pct']}% margin · max {s['max_positions']} position(s) · fixed TP {FIXED_TP_PCT}% / SL {FIXED_SL_PCT}% price movement")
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
    return tr


def _apply_exits(d):
    """Pure TP/SL exits, plus liquidation."""
    changed = False
    for pos in list(d["positions"]):
        mark = MARKS.get((pos["exchange"], pos["symbol"]))
        if not mark: continue
        dirn = _dir(pos["side"])
        liq, sl, tp = pos.get("liqPrice") or 0, pos.get("stopLoss"), pos.get("takeProfit")
        if liq and (mark - liq) * dirn <= 0:
            _close(d, pos, liq, f"LIQUIDATED at {liq:g} ({pos['leverage']}x)")
            changed = True
        elif tp and (mark - tp) * dirn >= 0:
            _close(d, pos, mark, f"TAKE PROFIT hit @ {tp:g}")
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





def live_direction(ex, sym, tf, price):
    """EMA4 vs EMA8 with the forming candle priced at the latest market price. No crossover needed."""
    try:
        raw = _fetch(ex, sym, tf, strategy.candle_limit())
    except RuntimeError:  # not enough candles
        return 0
    bucket = _ts() // TF_MS[tf] * TF_MS[tf]
    closes = [float(c[4]) for c in raw if c[0] < bucket] + [price]
    if len(closes) < strategy.SLOW:
        return 0
    f, s = strategy.ema(closes, strategy.FAST)[-1], strategy.ema(closes, strategy.SLOW)[-1]
    if math.isclose(f, s, rel_tol=1e-12):
        return 0
    return 1 if f > s else -1


def higher_trend(ex, sym):
    """(1H direction, 5M direction, final direction). Recalculated on every call."""
    price = float(ex.fetch_ticker(sym).get("last") or 0)
    if price <= 0:
        raise RuntimeError("no live price")
    main, align = (live_direction(ex, sym, tf, price) for tf in (TREND_TF, ALIGN_TF))
    return main, align, main if main == align else 0


def trend_block(main, align):
    if not main:
        return "1H trend NEUTRAL (pantay ang EMA o kulang ang candle)"
    if not align:
        return "5M NEUTRAL (pantay ang EMA o kulang ang candle)"
    if main != align:
        return f"Magkasalungat: 1H {DIR_NAME[main]}, 5M {DIR_NAME[align]}"
    return None


def account_block(d, s, exid, sym):
    """Why the account cannot take a new bot entry on this symbol right now."""
    if s["mode"] != "bot":
        return "Manual mode: naka-pause ang bot"
    if any(p["exchange"] == exid and p["symbol"] == sym for p in d["positions"]):
        return "May bukas nang posisyon sa coin na ito"
    if len(d["positions"]) >= s["max_positions"]:
        return f"Puno na ang max positions ({s['max_positions']})"
    acc = _account(d)
    if min(acc["equity"] * s["margin_pct"] / 100.0, acc["available"]) < 5:
        return "Kulang ang free margin"
    return None


def analyze(exid, sym, gate=None, full=True, timeframe=None, cfg=None):
    """1M EMA4/8 entry trigger, allowed only in the direction of the live 1H + 5M trend."""
    s = cfg or _settings(_load())
    ex = CTX["make_exchange"](exid, tag="bot")
    c_entry, _ = _split(_fetch(ex, sym, ENTRY_TF, strategy.candle_limit()), ENTRY_TF)
    price, ts = float(c_entry[-1][4]), int(c_entry[-1][0])
    hit = strategy.signal(c_entry, s["types"])
    out = {"symbol": sym, "exchange": exid, "price": price, "m5Ts": ts, "entryTf": ENTRY_TF,
           "dir": 0, "ready": False, "type": None, "sl": None, "tp1": None,
           "res": None, "sup": None, "reasons": [], "blockers": [], "verdict": "WAITING",
           "h1": 0, "m5": 0, "final": 0, "trigger": "WAITING", "status": "WAITING"}
    if not hit and not full:
        return out
    out["h1"], out["m5"], out["final"] = higher_trend(ex, sym)
    why = trend_block(out["h1"], out["m5"])
    try:  # daily S/R is only shown on the chart; it never blocks a trade
        daily, _ = _daily(ex, sym)
        out["res"], out["sup"] = strategy.daily_levels(daily, price)
    except Exception:
        pass
    if not hit:
        out["blockers"] = [why or f"Walang {ENTRY_TF} trigger"]
        return out
    d, typ, _ = hit
    sl = price * (1 - d * FIXED_SL_PCT / 100.0)  # fixed price-movement stop
    side = DIR_NAME[d]
    reasons = [f"1H {DIR_NAME[out['h1']]} · 5M {DIR_NAME[out['m5']]}",
               f"{ENTRY_TF} {side} · {strategy.NAMES[typ]}: {strategy.explain(c_entry, d, typ)}"]
    also = [t for t in s["types"] if t != typ and (strategy.signal(c_entry, [t]) or (0,))[0] == d]
    if also:
        reasons.append("Tumugma rin: " + ", ".join(strategy.NAMES[t] for t in also))
    if not why and d != out["final"]:
        why = f"1M {side} trigger pero {DIR_NAME[out['final']]} ang final direction"
    if not why:
        why = account_block(_load(), s, exid, sym)
    status = "BLOCKED" if why else "READY"
    out.update(dir=d, type=typ, sl=sl, tp1=out["res"] if d == 1 else out["sup"], ready=not why,
               reasons=reasons, blockers=[why] if why else [], trigger="BUY" if d == 1 else "SELL",
               status=status, verdict=f"{side} {status}")
    return out


def _daily(ex, sym):
    raw = _fetch(ex, sym, "1d", 120)
    return (raw[:-1] if raw[-1][0] + 86_400_000 > _ts() else raw), None


# ------------------------------------------------------------------ bot cycles
def _bump(blocks, key):
    blocks[key] = blocks.get(key, 0) + 1


FIXED_TP_PCT = 0.85
FIXED_SL_PCT = 1.00
def _entry_cycle(s):
    exid = s["exchange"]
    coins = CTX["get_top_coins"](exid)[:TOP_N]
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
        tf_ms = TF_MS[ENTRY_TF]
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
        if px <= 0:
            _bump(blocks, "data error"); continue
        a["sl"] = px * (1 - a["dir"] * FIXED_SL_PCT / 100.0)  # fixed from actual fill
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
            tp = px * (1 + a["dir"] * FIXED_TP_PCT / 100.0)  # fixed price-movement target
            try: pos = _open(d, exid, sym, side, px, margin, s["leverage"], tp, a["sl"], "bot", a["reasons"])
            except ValueError as exc:
                log("block", f"{sym}: {exc}", sym); continue
            d["signals"][key] = _ts(); _save(d)
            MARKS[(exid, sym)] = px
            opened += 1
            full = len(d["positions"]) >= s["max_positions"]
        log("entry", f"{sym.split('/')[0]} {side.upper()} @ {px:g} · {' · '.join(a['reasons'])} · SL {a['sl']:g}", sym)
        if full:
            break
    BOT.update(live=0, scanned=evaluated, total=evaluated, evaluated=evaluated, opened=opened, blocks=blocks, state="holding" if opened else "scanning")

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
        n["reset_at"] = _ts()
        _save(n)
    MARKS.clear()
    EVAL.clear()
    _startup_seen.clear()
    log("info", f"Paper account reset to {START:g} USDT")


# ------------------------------------------------------------------ browser backup / restore
def backup():
    """Full account copy that the dashboard keeps in the browser."""
    with LOCK:
        d = _load()
    d["at"] = _ts()
    return d


def _check_backup(b):
    try:
        if not isinstance(b["sid"], str) or not isinstance(b["settings"], dict) or not isinstance(b["signals"], dict):
            raise ValueError
        for k in ("start", "balance", "realized", "fees", "at"):
            b[k] = float(b[k])
        for p in b["positions"]:
            p["id"], p["exchange"], p["symbol"] = str(p["id"]), str(p["exchange"]), str(p["symbol"])
            if p["side"] not in ("long", "short"):
                raise ValueError
            for k in ("qty", "entryPrice", "margin", "notional", "leverage", "openedAt"):
                float(p[k]) + 0
        for t in b["trades"]:
            str(t["id"]), float(t["pnl"]) + 0, int(t["closedAt"])
        if not isinstance(b["history"], list):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ValueError("Invalid backup")


def restore(b):
    """Bring back a browser backup after the server lost its files. Returns True if applied.
    Ignored when the server still holds that account, or the user reset it after the backup was made."""
    _check_backup(b)
    with LOCK:
        cur = _load()
        if cur["sid"] == b["sid"] or cur.get("reset_at", 0) >= b["at"]:
            return False
        n = _blank()
        n.update({k: b[k] for k in n if k in b})
        # keep anything the bot did between the restart and this restore
        closed = {t["id"] for t in cur["trades"]}
        have = {t["id"] for t in n["trades"]}
        n["trades"] = sorted(n["trades"] + [t for t in cur["trades"] if t["id"] not in have], key=lambda t: t["closedAt"])
        n["positions"] = [p for p in n["positions"] if p["id"] not in closed]
        n["balance"] += cur["balance"] - cur["start"]
        n["realized"] += cur["realized"]
        n["fees"] += cur["fees"]
        open_symbols = {(p["exchange"], p["symbol"]) for p in n["positions"]}
        for p in cur["positions"]:
            if (p["exchange"], p["symbol"]) not in open_symbols:
                n["positions"].append(p)
            else:  # duplicate symbol: drop the newer one and refund its fee
                n["balance"] += p.get("entryFee", 0.0)
                n["fees"] -= p.get("entryFee", 0.0)
        n["history"] = n["history"] + cur["history"]
        n["signals"] = {**n["signals"], **cur["signals"]}
        _save(n)
    log("info", "Paper account na-restore mula sa browser backup")
    return True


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
