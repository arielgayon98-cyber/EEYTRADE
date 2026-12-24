"""EEYCASCADE paper account + hybrid EMA long/short bot.

Entry: closed entry-TF setups (user-selected types) + higher-TF EMA trend filter.
Exit: fixed TP/SL (configurable), breakeven lock, and confirmed same-TF EMA cross against the position.
Emergency SL is independent."""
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

# Defaults (overridable via settings tp_pct / sl_pct)
DEFAULT_TP_PCT = 1.50   # was 0.85 — positive expectancy R:R
DEFAULT_SL_PCT = 0.75   # was 1.00
MIN_SL = 0.004          # floor for pattern stop distance
MAX_PATTERN_SL_PCT = 1.20  # never let pattern stop exceed this from entry
HIGHER_TF = {"15m": "1h", "1h": "4h", "4h": "12h", "12h": "1d"}
# Back-compat aliases (prefer settings tp_pct/sl_pct)
FIXED_TP_PCT = DEFAULT_TP_PCT
FIXED_SL_PCT = DEFAULT_SL_PCT
GATES = {"ema_hybrid": TIMEFRAMES}
GATE_TEXT = {"ema_hybrid": "Entry TF EMA setup · higher-TF trend filter · configurable TP/SL · same-TF EMA cross exit"}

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
            "sl_pct": DEFAULT_SL_PCT, "tp_pct": DEFAULT_TP_PCT, "rr": 0.0,
            "lock": True, "lock_at": 0.6, "exit15": True, "exit_tf": "15m", "timeframe": "15m",
            "types": [2], "preset": 5, "tp1": False, "ema_fast": 9, "ema_slow": 26,
            "use_htf_filter": True, "use_pattern_sl": True}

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
    # Keep core gate; TP/SL/lock/types/timeframe are user-configurable (with sane clamps).
    entry = s.get("timeframe") if s.get("timeframe") in ENTRY_TFS else "15m"
    s.update({"gate": "ema_hybrid", "exit15": True, "timeframe": entry, "exit_tf": entry})
    # Clamp TP/SL to safe ranges if missing/corrupt
    try:
        s["tp_pct"] = float(s.get("tp_pct", DEFAULT_TP_PCT))
        s["sl_pct"] = float(s.get("sl_pct", DEFAULT_SL_PCT))
    except (TypeError, ValueError):
        s["tp_pct"], s["sl_pct"] = DEFAULT_TP_PCT, DEFAULT_SL_PCT
    s["tp_pct"] = max(0.3, min(10.0, s["tp_pct"]))
    s["sl_pct"] = max(0.2, min(10.0, s["sl_pct"]))
    s["lock"] = bool(s.get("lock", True))
    try:
        s["lock_at"] = max(0.2, min(5.0, float(s.get("lock_at", 0.6))))
    except (TypeError, ValueError):
        s["lock_at"] = 0.6
    s["use_htf_filter"] = bool(s.get("use_htf_filter", True))
    s["use_pattern_sl"] = bool(s.get("use_pattern_sl", True))
    s["tp1"] = bool(s.get("tp1", False))
    if not s.get("types"):
        s["types"] = [2]
    s["ema"] = f"{s['ema_fast']}/{s['ema_slow']}"
    try:
        s["max_positions"] = max(1, min(5, int(s.get("max_positions", 1))))
    except (TypeError, ValueError):
        s["max_positions"] = 1
    # Derived R:R for UI/logging
    s["rr"] = round(s["tp_pct"] / s["sl_pct"], 2) if s["sl_pct"] else 0.0
    return s

def clean_settings(patch, cur):
    s = dict(cur)
    allowed = ("mode", "exchange", "leverage", "margin_pct", "sl_pct", "tp_pct", "types", "tp1",
               "ema_fast", "ema_slow", "max_positions", "timeframe", "lock", "lock_at",
               "use_htf_filter", "use_pattern_sl")
    for k, v in (patch or {}).items():
        if k in allowed:
            s[k] = v
    try:
        s["mode"] = str(s["mode"]).lower()
        s["exchange"] = str(s["exchange"]).lower()
        s["leverage"] = int(float(s["leverage"]))
        s["margin_pct"] = float(s["margin_pct"])
        s["sl_pct"] = float(s["sl_pct"])
        s["tp_pct"] = float(s.get("tp_pct", DEFAULT_TP_PCT))
        s["types"] = sorted({int(x) for x in s["types"]} & {1, 2, 3, 4, 5})
        s["tp1"] = bool(s.get("tp1", False))
        s["lock"] = bool(s.get("lock", True))
        s["lock_at"] = float(s.get("lock_at", 0.6))
        s["use_htf_filter"] = bool(s.get("use_htf_filter", True))
        s["use_pattern_sl"] = bool(s.get("use_pattern_sl", True))
        fast, slow = float(s["ema_fast"]), float(s["ema_slow"])
        s["max_positions"] = int(float(s.get("max_positions", 1)))
        s["timeframe"] = str(s.get("timeframe", "15m")).lower()
    except (TypeError, ValueError):
        raise ValueError("Invalid number in bot settings")
    if s["timeframe"] not in ENTRY_TFS:
        raise ValueError("Entry TF must be 15m, 1h, 4h, or 12h")
    s.update({"gate": "ema_hybrid", "exit15": True, "exit_tf": s["timeframe"]})
    if not (fast.is_integer() and slow.is_integer() and 2 <= fast < slow <= strategy.MAX_SLOW):
        raise ValueError(f"EMA: whole numbers, fast mula 2, mas maliit sa slow, slow hanggang {strategy.MAX_SLOW}")
    s["ema_fast"], s["ema_slow"] = int(fast), int(slow)
    s["ema"] = f"{s['ema_fast']}/{s['ema_slow']}"
    if not s["types"]: raise ValueError("Pumili ng kahit isang entry type")
    if not 1 <= s["max_positions"] <= 5: raise ValueError("Max positions must be 1-5")
    if s["mode"] not in ("bot", "manual"):
        raise ValueError("mode must be bot or manual")
    ex_ok = CTX.get("exchanges")
    if ex_ok and s["exchange"] not in ex_ok:
        raise ValueError("Unsupported exchange")
    if not 1 <= s["leverage"] <= 125: raise ValueError("Leverage must be 1-125x")
    if not 1 <= s["margin_pct"] <= 100: raise ValueError("Margin per trade must be 1-100% of equity")
    if not 0.2 <= s["sl_pct"] <= 20: raise ValueError("SL must be 0.2-20%")
    if not 0.3 <= s["tp_pct"] <= 20: raise ValueError("TP must be 0.3-20%")
    if not 0.2 <= s["lock_at"] <= 10: raise ValueError("lock_at must be 0.2-10%")
    if s["sl_pct"] >= 100.0 / s["leverage"] * 0.9:
        raise ValueError("SL is too wide for the selected leverage")
    s["rr"] = round(s["tp_pct"] / s["sl_pct"], 2) if s["sl_pct"] else 0.0
    return s

def update_settings(patch):
    with LOCK:
        d = _load()
        s = clean_settings(patch, _settings(d))
        d["settings"] = s
        _save(d)
    log("info", f"Settings saved: {s['mode'].upper()} · EMA{s['ema']} · {s['timeframe']} · {s['leverage']}x · {s['margin_pct']}% margin · max {s['max_positions']} · TP {s['tp_pct']}% / SL {s['sl_pct']}% (R:R {s['rr']}) · lock={s['lock']}@{s['lock_at']}% · HTF={s['use_htf_filter']}")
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
    """Fixed TP/SL, optional breakeven lock, liquidation. EMA exit is handled on confirmed entry-TF candles."""
    changed = False
    s = _settings(d)
    lock_on = bool(s.get("lock", True))
    lock_at_pct = float(s.get("lock_at", 0.6)) / 100.0
    for pos in list(d["positions"]):
        mark = MARKS.get((pos["exchange"], pos["symbol"]))
        if not mark: continue
        dirn = _dir(pos["side"])
        entry = pos["entryPrice"]
        # Move SL to breakeven once price moves +lock_at% in our favor
        if (lock_on and pos.get("source") == "bot" and not pos.get("locked")
                and (mark - entry) * dirn >= entry * lock_at_pct):
            pos.update(stopLoss=entry, locked=True)
            changed = True
            log("info", f"{pos['symbol'].split('/')[0]} SL → breakeven @ {entry:g} (locked after +{s.get('lock_at', 0.6)}%)", pos["symbol"])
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





def min_stop(price, sl, d):
    return price - d * max((price - sl) * d, price * MIN_SL)


def bound_stop(price, sl, d, max_pct):
    """Keep the stop at least MIN_SL away, and pull it in to the max SL instead of skipping the trade."""
    risk = min((price - min_stop(price, sl, d)) * d, price * max_pct / 100)
    return price - d * risk


def analyze(exid, sym, gate=None, full=True, timeframe=None, cfg=None):
    """Entry-TF EMA setup + optional higher-TF trend filter. Pattern SL preferred when tighter."""
    s = cfg or _settings(_load())
    strategy.set_ema(s["ema_fast"], s["ema_slow"])
    entry_tf = s.get("timeframe") if s.get("timeframe") in ENTRY_TFS else "15m"
    sl_pct = float(s.get("sl_pct", DEFAULT_SL_PCT))
    tp_pct = float(s.get("tp_pct", DEFAULT_TP_PCT))
    use_htf = bool(s.get("use_htf_filter", True))
    use_pattern = bool(s.get("use_pattern_sl", True))
    ex = CTX["make_exchange"](exid, tag="bot")
    c_entry, _ = _split(_fetch(ex, sym, entry_tf, strategy.candle_limit()), entry_tf)
    price, ts = float(c_entry[-1][4]), int(c_entry[-1][0])
    hit = strategy.signal(c_entry, s["types"])
    out = {"symbol": sym, "exchange": exid, "price": price, "m5Ts": ts, "entryTf": entry_tf,
           "exitTf": entry_tf, "dir": 0, "ready": False, "type": None, "sl": None, "tp1": None,
           "res": None, "sup": None, "reasons": [], "blockers": [], "verdict": "WAIT",
           "htf": HIGHER_TF.get(entry_tf), "tp_pct": tp_pct, "sl_pct": sl_pct}
    if not hit and not full:
        return out
    try:  # daily S/R is only for the chart and optional TP1; it never blocks a trade
        daily, _ = _daily(ex, sym)
        out["res"], out["sup"] = strategy.daily_levels(daily, price)
    except Exception:
        pass
    if not hit:
        out["blockers"] = [f"Walang {entry_tf} setup"]
        return out
    d, typ, pattern_sl = hit
    side = "LONG" if d == 1 else "SHORT"

    # Higher-TF trend filter: long only if HTF EMA fast > slow; short only if fast < slow
    if use_htf:
        htf = HIGHER_TF.get(entry_tf)
        if htf and htf in TF_MS:
            try:
                c_htf, _ = _split(_fetch(ex, sym, htf, strategy.candle_limit()), htf)
                if len(c_htf) >= max(strategy.SLOW + 5, 35):
                    cl_h = [float(x[4]) for x in c_htf]
                    f_h = strategy.ema(cl_h, strategy.FAST)
                    s_h = strategy.ema(cl_h, strategy.SLOW)
                    htf_dir = 1 if f_h[-1] > s_h[-1] else -1
                    out["htfDir"] = htf_dir
                    if htf_dir != d:
                        out["blockers"] = [f"{htf} trend laban (EMA{strategy.FAST} {'<' if d == 1 else '>'} EMA{strategy.SLOW})"]
                        out["verdict"] = f"{side} BLOCKED · HTF"
                        return out
            except Exception as exc:
                # Fail-open on HTF data error so the bot still trades entry TF
                out["htfError"] = str(exc)[:80]

    # Stop: prefer pattern stop from strategy, capped at max(sl_pct, MAX_PATTERN_SL_PCT)
    fixed_sl = price * (1 - d * sl_pct / 100.0)
    if use_pattern and pattern_sl is not None:
        # Bound pattern stop: at least MIN_SL away, at most max(sl_pct, MAX_PATTERN_SL_PCT)
        max_pct = max(sl_pct, MAX_PATTERN_SL_PCT)
        sl = bound_stop(price, pattern_sl, d, max_pct)
    else:
        sl = fixed_sl

    reasons = [f"{entry_tf} {side} · Type {typ} {strategy.NAMES[typ]}: {strategy.explain(c_entry, d, typ)}"]
    if use_htf and out.get("htf"):
        reasons.append(f"HTF {out['htf']} aligned")
    also = [t for t in s["types"] if t != typ and (strategy.signal(c_entry, [t]) or (0,))[0] == d]
    if also:
        reasons.append("Tumugma rin: " + ", ".join(f"Type {t} {strategy.NAMES[t]}" for t in also))
    out.update(dir=d, type=typ, sl=sl, tp1=out["res"] if d == 1 else out["sup"], ready=True,
               reasons=reasons, patternSl=pattern_sl, fixedSl=fixed_sl,
               verdict=f"{side} READY")
    return out


def _daily(ex, sym):
    raw = _fetch(ex, sym, "1d", 120)
    return (raw[:-1] if raw[-1][0] + 86_400_000 > _ts() else raw), None


# ------------------------------------------------------------------ bot cycles
def _bump(blocks, key):
    blocks[key] = blocks.get(key, 0) + 1





def entry_block(a, px, s):
    """Why a signal can no longer be filled at the live price (None = OK to enter)."""
    d, sl = a["dir"], a["sl"]
    planned, risk = (a["price"] - sl) * d, (px - sl) * d
    if px <= 0 or risk <= 0:
        return "lampas na sa SL ang presyo"
    if abs(px - a["price"]) > planned * 0.3:
        return "nakalayo na ang presyo sa signal"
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
            # Recompute SL from actual fill using current settings (and optional pattern ratio)
            sl_pct = float(s.get("sl_pct", DEFAULT_SL_PCT))
            if s.get("use_pattern_sl") and a.get("patternSl") is not None and a.get("price"):
                # Scale pattern stop distance from signal price to fill price
                sig = a["price"]
                dist = abs(sig - a["patternSl"])
                max_pct = max(sl_pct, MAX_PATTERN_SL_PCT)
                risk = min(dist, px * max_pct / 100.0)
                risk = max(risk, px * MIN_SL)
                a["sl"] = px - a["dir"] * risk
            else:
                a["sl"] = px * (1 - a["dir"] * sl_pct / 100.0)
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
            tp = px * (1 + a["dir"] * float(s.get("tp_pct", DEFAULT_TP_PCT)) / 100.0)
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

def crossed_against(c, tf_ms, pos):
    """True only if the EMAs turned against the position after entry.
    A trade opened while the EMAs still point the other way waits for them to align first."""
    cl = [float(x[4]) for x in c]
    d = _dir(pos["side"])
    diff = [(a - b) * d for a, b in zip(strategy.ema(cl, strategy.FAST), strategy.ema(cl, strategy.SLOW))]
    if diff[-1] >= 0 or c[-1][0] + tf_ms <= pos["openedAt"]:
        return False
    before = [i for i, x in enumerate(c) if x[0] + tf_ms <= pos["openedAt"]]
    return not before or max(diff[before[-1]:]) > 0


def _exit_cross_cycle():
    """Close on a closed entry-TF EMA cross against the position."""
    with LOCK:
        cand = [p for p in _load()["positions"] if p.get("source") == "bot"]
    s = _settings(_load())
    name = s["ema"]
    exit_tf = s.get("exit_tf") if s.get("exit_tf") in TF_MS else (s.get("timeframe") if s.get("timeframe") in ENTRY_TFS else "15m")
    strategy.set_ema(s["ema_fast"], s["ema_slow"])
    for pos in cand:
        try:
            ex = CTX["make_exchange"](pos["exchange"], tag="bot")
            c_exit, _ = _split(_fetch(ex, pos["symbol"], exit_tf, strategy.candle_limit()), exit_tf)
        except Exception:
            continue
        if not crossed_against(c_exit, TF_MS[exit_tf], pos):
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
