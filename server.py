import json, os, time, base64, threading, uuid, hmac, hashlib, html
from http.cookies import SimpleCookie, CookieError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
import ccxt
import config
import paper_engine as pe

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.getenv("PORT", "8000"))
STATIC_FILES = {
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json", 3600),
    "/sw.js": ("sw.js", "application/javascript", 0),
    "/eeytrade-logo.svg": ("eeytrade-logo.svg", "image/svg+xml", 86400),
    "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png", 86400),
}
for _n in ("icon-192.png", "icon-512.png", "icon-maskable-192.png", "icon-maskable-512.png"):
    STATIC_FILES["/" + _n] = STATIC_FILES["/static/" + _n] = (_n, "image/png", 86400)
EXCHANGE_CACHE = {}
PAPER_START_BALANCE = float(os.getenv("PAPER_START_BALANCE", "1000"))
def make_exchange(exchange_id, private=False, tag=""):
    exchange_id = exchange_id.lower()
    if exchange_id not in config.EXCHANGE_IDS:
        raise ValueError("Unsupported exchange")
    ccxt_id = config.EXCHANGE_IDS[exchange_id]
    cls = getattr(ccxt, ccxt_id)
    prefix = exchange_id.upper()
    kwargs = {"enableRateLimit": True, "options": {"defaultType": "swap"}}
    if private:
        kwargs.update({
            "apiKey": os.getenv(prefix + "_API_KEY", ""),
            "secret": os.getenv(prefix + "_API_SECRET", ""),
        })
        password = os.getenv(prefix + "_API_PASSPHRASE", "")
        if password:
            kwargs["password"] = password
        if not kwargs["apiKey"] or not kwargs["secret"]:
            raise RuntimeError(f"{exchange_id} API credentials are not configured")
    key = (exchange_id, private, tag)
    if key not in EXCHANGE_CACHE:
        EXCHANGE_CACHE[key] = cls(kwargs)
    return EXCHANGE_CACHE[key]

def send(handler, code, obj, content_type="application/json", cache="no-store", headers=None):
    if isinstance(obj, bytes):
        raw, ctype = obj, content_type
    else:
        raw = obj.encode() if isinstance(obj, str) else json.dumps(obj).encode()
        ctype = content_type + "; charset=utf-8"
    handler.send_response(code)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(raw)))
    handler.send_header("Cache-Control", cache)
    for hk, hv in (headers or {}).items():
        handler.send_header(hk, hv)
    handler.end_headers()
    handler.wfile.write(raw)

def send_static(handler, path):
    name, ctype, max_age = STATIC_FILES[path]
    try:
        with open(os.path.join(BASE_DIR, name), "rb") as f:
            raw = f.read()
    except OSError:
        return send(handler, 404, {"error": "Not found"})
    cache = "no-cache" if max_age == 0 else f"public, max-age={max_age}"
    return send(handler, 200, raw, ctype, cache)

# ---------------------------------------------------------------- login page + signed session cookie
SESSION_COOKIE = "eey_session"
SESSION_DAYS = 30
_login_fails = {}   # ip -> [count, first_failure]; 5 wrong passwords in 5 minutes lock that IP

LOGIN_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#090B10"><meta name="robots" content="noindex">
<meta name="apple-mobile-web-app-capable" content="yes"><meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent"><meta name="apple-mobile-web-app-title" content="EEYTRADE">
<link rel="manifest" href="/manifest.webmanifest"><link rel="apple-touch-icon" href="/static/icon-192.png?v=54"><link rel="icon" href="/static/icon-192.png?v=54">
<title>EEYTRADE · Sign in</title>
<style>
*{box-sizing:border-box}html,body{margin:0;height:100%}
body{background:#080b12;color:#edf3fb;font-family:Inter,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;display:flex;align-items:center;justify-content:center;padding:max(16px,env(safe-area-inset-top)) 16px max(16px,env(safe-area-inset-bottom))}
.box{width:100%;max-width:380px;background:#101621;border:1px solid #202b3b;border-radius:18px;padding:28px 22px}
.logo{display:block;width:64px;height:64px;border-radius:16px;margin:0 auto 14px}
h1{font-size:20px;margin:0 0 4px;text-align:center}p.sub{margin:0 0 20px;text-align:center;color:#8392a8;font-size:13px}
label{display:block;font-size:12px;color:#8392a8;margin:12px 0 6px}
input{width:100%;min-height:48px;border-radius:12px;border:1px solid #202b3b;background:#0b111a;color:#edf3fb;padding:0 14px;font-size:16px;outline:none}
input:focus{border-color:#00d69a}
button{width:100%;min-height:50px;margin-top:20px;border:0;border-radius:12px;background:#00d69a;color:#04130d;font-weight:800;font-size:16px;cursor:pointer}
.err{margin:14px 0 0;padding:10px 12px;border-radius:10px;background:rgba(255,84,112,.12);color:#ff8da0;font-size:13px}
</style></head><body>
<form class="box" method="post" action="/login" autocomplete="on">
<img class="logo" src="/static/icon-192.png?v=54" alt="">
<h1>EEYTRADE</h1><p class="sub">EMA Hybrid · sign in</p>
%ERROR%
<label for="u">Username</label><input id="u" name="username" autocomplete="username" autocapitalize="none" autocorrect="off" spellcheck="false" required value="%USER%">
<label for="p">Password</label><input id="p" name="password" type="password" autocomplete="current-password" required %AUTOFOCUS%>
<button type="submit">Sign in</button>
</form></body></html>"""

def login_page(error="", user=""):
    return (LOGIN_HTML.replace("%ERROR%", '<div class="err" role="alert">%s</div>' % html.escape(error) if error else "")
            .replace("%USER%", html.escape(user, quote=True)).replace("%AUTOFOCUS%", "autofocus" if user else ""))

def _sign(payload):
    key = hashlib.sha256(("eey-session|%s|%s" % (config.DASH_USER, config.DASH_PASS)).encode()).digest()
    return hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()

def make_session_token():
    payload = str(int(time.time()) + SESSION_DAYS * 86400)
    return payload + "." + _sign(payload)

def valid_session_token(token):
    payload, _, sig = str(token or "").partition(".")
    try:
        return hmac.compare_digest(sig.encode(), _sign(payload).encode()) and int(payload) > time.time()
    except ValueError:
        return False

# ---------------------------------------------------------------- market universe
TOP_CACHE = {}
TOP_LOCK = threading.Lock()

def get_top_coins(exid, limit=200):
    """USDT-margined perpetuals ranked by 24h quote volume (cached 45s)."""
    cached = TOP_CACHE.get(exid)
    if cached and time.time() - cached["t"] < 45:
        return cached["items"][:limit]
    with TOP_LOCK:
        cached = TOP_CACHE.get(exid)
        if cached and time.time() - cached["t"] < 45:
            return cached["items"][:limit]
        try:
            ex = make_exchange(exid)
            tickers = ex.fetch_tickers()
        except Exception:
            if cached:
                return cached["items"][:limit]
            raise
        markets = ex.markets or {}
        items = []
        for sym, t in tickers.items():
            if not sym.endswith(":USDT") or "/USDT" not in sym:
                continue
            m = markets.get(sym) or {}
            if m and (m.get("swap") is False or m.get("active") is False):
                continue
            last = t.get("last") or t.get("close")
            if not last:
                continue
            qv = t.get("quoteVolume")
            if not qv and t.get("baseVolume"):
                qv = float(t["baseVolume"]) * float(last)
            if not qv:
                continue
            items.append({"symbol": sym, "base": sym.split("/")[0], "last": float(last),
                          "change": t.get("percentage"), "high": t.get("high"), "low": t.get("low"),
                          "quoteVolume": float(qv)})
        items.sort(key=lambda x: x["quoteVolume"], reverse=True)
        items = items[:200]
        for i, it in enumerate(items):
            it["rank"] = i + 1
        TOP_CACHE[exid] = {"t": time.time(), "items": items}
        return items[:limit]

# ---------------------------------------------------------------- multi-TF scanner
SCAN_TFS = ("5m", "15m", "30m", "1h", "2h", "4h")
SCAN_IDLE_SECONDS = 600
SCANNERS = {}
SCAN_LOCK = threading.Lock()

def ema_series(vals, period):
    a = 2 / (period + 1)
    out = [vals[0]]
    for v in vals[1:]:
        out.append(v * a + out[-1] * (1 - a))
    return out

def classify(candles, tf_ms, now_ms=None):
    """Confirmed EMA9/EMA26 crossover on closed candles."""
    now_ms = now_ms or int(time.time() * 1000)
    if not candles or len(candles) < 30:
        raise RuntimeError("Insufficient candles")
    forming = candles[-1] if candles[-1][0] + tf_ms > now_ms else None
    closed = candles[:-1] if forming else candles
    if len(closed) < 28: raise RuntimeError("Insufficient closed candles")
    closes = [float(c[4]) for c in closed]
    e9, e26 = ema_series(closes, 9), ema_series(closes, 26)
    cross = 1 if e9[-2] <= e26[-2] and e9[-1] > e26[-1] else -1 if e9[-2] >= e26[-2] and e9[-1] < e26[-1] else 0
    buy, sell = cross == 1, cross == -1
    status = "BULLISH" if buy else "BEARISH" if sell else "EMA9 ABOVE EMA26" if e9[-1] > e26[-1] else "EMA9 BELOW EMA26"
    return {"status": status, "live": bool(buy or sell), "gapPct": round((e9[-1]-e26[-1])/e26[-1]*100,4) if e26[-1] else 0,
            "barsSince": 0 if cross else None, "lastCross": "bull" if cross == 1 else "bear" if cross == -1 else None,
            "ema9": e9[-1], "ema26": e26[-1], "price": closes[-1], "candleTs": int(closed[-1][0])}

def scanner_loop(exid, tf, st):
    try:
        while time.time() - st["last_req"] < SCAN_IDLE_SECONDS:
            try:
                coins = get_top_coins(exid)[:pe.TOP_N]
                ex = make_exchange(exid, tag="scan")
                tf_ms = int(ex.parse_timeframe(tf)) * 1000
            except Exception as exc:
                st["error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
                time.sleep(15)
                continue
            st["error"], st["total"], st["done"] = None, len(coins), 0
            for c in coins:
                if time.time() - st["last_req"] >= SCAN_IDLE_SECONDS:
                    break
                try:
                    a = pe.analyze(exid, c["symbol"], full=False)  # same function the bot uses
                    fresh = bool(a["dir"]) and time.time() * 1000 - a["m5Ts"] < pe.TF_MS[pe.ENTRY_TF] * 2
                    st["rows"][c["symbol"]] = {"status": a["status"] if fresh else "WAITING",
                        "h1": a["h1"], "m5": a["m5"],
                        "live": fresh and a["ready"], "dir": a["dir"] if fresh else 0, "type": a["type"],
                        "sl": a["sl"], "tp1": a["tp1"], "why": ", ".join(a["blockers"]), "candleTs": a["m5Ts"]}
                except Exception as exc:
                    st["rows"][c["symbol"]] = {"status": "DATA UNAVAILABLE", "live": False, "error": str(exc)[:80]}
                    if "429" in str(exc) or "ate limit" in str(exc):
                        time.sleep(3)
                st["done"] += 1
                time.sleep(0.2)
            st["updated"] = int(time.time() * 1000)
            st["cycles"] += 1
            time.sleep(2)
    finally:
        st["running"] = False

def ensure_scanner(exid, tf):
    key = (exid, tf)
    with SCAN_LOCK:
        st = SCANNERS.get(key)
        if not st:
            st = SCANNERS[key] = {"rows": {}, "updated": None, "total": 0, "done": 0, "cycles": 0,
                                  "error": None, "running": False, "last_req": time.time()}
        st["last_req"] = time.time()
        if not st["running"]:
            st["running"] = True
            threading.Thread(target=scanner_loop, args=(exid, tf, st), daemon=True).start()
    return st

pe.attach(make_exchange=make_exchange, get_top_coins=get_top_coins, ensure_scanner=ensure_scanner, classify=classify,
          ema_series=ema_series, default_exchange=config.DEFAULT_EXCHANGE, exchanges=list(config.EXCHANGE_IDS))

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args): pass

    def cookie(self):
        jar = SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie", ""))
        except CookieError:
            return ""
        return jar[SESSION_COOKIE].value if SESSION_COOKIE in jar else ""

    def redirect(self, where, cookie=None):
        self.send_response(303)
        self.send_header("Location", where)
        self.send_header("Content-Length", "0")
        if cookie is not None:
            secure = "; Secure" if self.headers.get("X-Forwarded-Proto", "").startswith("https") else ""
            age = SESSION_DAYS * 86400 if cookie else 0
            self.send_header("Set-Cookie", f"{SESSION_COOKIE}={cookie}; Path=/; HttpOnly; SameSite=Lax; Max-Age={age}{secure}")
        self.end_headers()

    def login(self):
        ip = self.headers.get("X-Forwarded-For", self.client_address[0]).split(",")[0].strip()
        count, since = _login_fails.get(ip, (0, time.time()))
        if time.time() - since > 300:
            count, since = 0, time.time()
        n = min(int(self.headers.get("Content-Length", "0")), 4096)
        form = parse_qs(self.rfile.read(n).decode("utf-8", "replace"))
        user, pw = form.get("username", [""])[0].strip(), form.get("password", [""])[0]
        if count >= 5:
            return send(self, 429, login_page("Too many wrong attempts. Try again in a few minutes."), "text/html")
        if config.DASH_PASS and user == config.DASH_USER and hmac.compare_digest(pw.encode(), config.DASH_PASS.encode()):
            _login_fails.pop(ip, None)
            return self.redirect("/", make_session_token())
        _login_fails[ip] = (count + 1, since)
        return send(self, 401, login_page("Wrong username or password.", user), "text/html")

    def authorized(self):
        if not config.DASH_PASS:
            # Local development may run without a password; hosted/live deployments may not.
            if os.getenv("RENDER") or config.LIVE_TRADING_ENABLED:
                send(self, 503, {"error": "Set DASH_PASS on the server."})
                return False
            return True
        if valid_session_token(self.cookie()):
            return True
        expected = "Basic " + base64.b64encode(
            f"{config.DASH_USER}:{config.DASH_PASS}".encode()).decode()
        if self.headers.get("Authorization") == expected:
            return True
        if self.command == "GET" and not urlparse(self.path).path.startswith("/api/"):
            self.redirect("/login")
        else:
            send(self, 401, {"error": "Login required"}, headers={"X-Login-Required": "1"})
        return False

    def body(self):
        n = int(self.headers.get("Content-Length", "0"))
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        try:
            self._get()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            try:
                send(self, 500, {"error": f"{type(exc).__name__}: {str(exc)[:200]}"})
            except Exception:
                pass

    def do_POST(self):
        try:
            self._post()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            try:
                send(self, 500, {"error": f"{type(exc).__name__}: {str(exc)[:200]}"})
            except Exception:
                pass

    def _get(self):
        path = urlparse(self.path).path
        if path in STATIC_FILES:
            return send_static(self, path)
        if path == "/health":
            return send(self, 200, {"ok": True, "app": "EEYCASCADE CEX", "bot": pe.BOT.get("state")})
        if path == "/login":
            if not config.DASH_PASS or valid_session_token(self.cookie()):
                return self.redirect("/")
            return send(self, 200, login_page(), "text/html")
        # Serve the dashboard entry point before protected API routes.
        if path == "/":
            if not self.authorized():
                return
            return send(self, 200, open(os.path.join(BASE_DIR, "index.html"), encoding="utf-8").read(), "text/html")
        if not self.authorized():
            return
        q = parse_qs(urlparse(self.path).query)
        if path == "/api/config":
            return send(self, 200, {
                "exchanges": list(config.EXCHANGE_IDS.keys()),
                "default_exchange": config.DEFAULT_EXCHANGE,
                "default_symbol": config.DEFAULT_SYMBOL,
                "default_timeframe": config.DEFAULT_TIMEFRAME,
                "timeframes": list(SCAN_TFS),
                "live_enabled": config.LIVE_TRADING_ENABLED,
                "paper_start_balance": PAPER_START_BALANCE,
            })
        if path == "/api/top-coins":
            exid = q.get("exchange", [config.DEFAULT_EXCHANGE])[0].lower()
            limit = max(1, min(200, int(q.get("limit", ["200"])[0])))
            return send(self, 200, {"exchange": exid, "items": get_top_coins(exid, limit), "updated": int(time.time()*1000)})
        if path == "/api/scanner":
            exid = q.get("exchange", [config.DEFAULT_EXCHANGE])[0].lower()
            tf = "5m"
            if tf not in SCAN_TFS:
                return send(self, 400, {"error": "tf must be one of " + ", ".join(SCAN_TFS)})
            st = ensure_scanner(exid, tf)
            coins = get_top_coins(exid)[:pe.TOP_N]
            items = []
            for c in coins:
                row = dict(c)
                row.update(st["rows"].get(c["symbol"]) or {"status": "PENDING", "live": False})
                ev = pe.EVAL.get(f"{exid}:{c['symbol']}")
                if ev and time.time() * 1000 - ev["t"] < 150000:
                    row["bot"] = {"ready": ev["ready"], "why": ev["why"]}
                items.append(row)
            return send(self, 200, {"exchange": exid, "tf": tf, "total": st["total"] or len(coins), "done": st["done"],
                                    "updated": st["updated"], "cycles": st["cycles"], "error": st["error"], "items": items})
        if path == "/api/market":
            exid = q.get("exchange", [config.DEFAULT_EXCHANGE])[0].lower()
            symbol = q.get("symbol", [config.DEFAULT_SYMBOL])[0]
            tf = q.get("tf", [config.DEFAULT_TIMEFRAME])[0]
            ex = make_exchange(exid)
            ticker = ex.fetch_ticker(symbol)
            candles = ex.fetch_ohlcv(symbol, timeframe=tf, limit=max(50, min(300, int(q.get("limit", ["200"])[0]))))
            markets = ex.load_markets()
            market = markets.get(symbol, {})
            return send(self, 200, {
                "exchange": exid, "symbol": symbol, "timeframe": tf,
                "last": ticker.get("last"), "change": ticker.get("percentage"),
                "high": ticker.get("high"), "low": ticker.get("low"),
                "quoteVolume": ticker.get("quoteVolume"),
                "candles": candles, "market": {
                    "base": market.get("base"), "quote": market.get("quote"),
                    "active": market.get("active"), "contract": market.get("contract"),
                },
                "server_time": int(time.time()*1000)
            })
        if path == "/api/paper":
            return send(self, 200, pe.snapshot())
        if path == "/api/paper/backup":
            return send(self, 200, pe.backup())
        if path == "/api/bot":
            return send(self, 200, pe.bot_status())
        if path == "/api/bot/cascade":
            exid = q.get("exchange", [config.DEFAULT_EXCHANGE])[0].lower()
            symbol = q.get("symbol", [config.DEFAULT_SYMBOL])[0]
            gate = pe.bot_status()["settings"]["gate"]
            return send(self, 200, pe.analyze(exid, symbol, gate, full=True))
        if path == "/api/records.csv":
            return send(self, 200, pe.trades_csv(), "text/csv", headers={"Content-Disposition": 'attachment; filename="eeycascade_trades.csv"'})
        if path == "/api/account":
            exid = q.get("exchange", [config.DEFAULT_EXCHANGE])[0].lower()
            ex = make_exchange(exid, private=True)
            try:
                bal = ex.fetch_balance()
            except ccxt.AuthenticationError as exc:
                p = exid.upper()
                return send(self, 401, {"error": f"{exid} rejected the API key ({str(exc)[:90]}). Check {p}_API_KEY / {p}_API_SECRET on Render: no spaces, mainnet key (not testnet), Read permission on, and no IP whitelist that blocks Render."})
            usdt = bal.get("USDT") or {}
            positions = []
            if ex.has.get("fetchPositions"):
                try:
                    positions = ex.fetch_positions()
                    positions = [{
                        "symbol": p.get("symbol"), "side": p.get("side"),
                        "contracts": p.get("contracts"), "entryPrice": p.get("entryPrice"),
                        "markPrice": p.get("markPrice"), "unrealizedPnl": p.get("unrealizedPnl"),
                        "leverage": p.get("leverage")
                    } for p in positions if float(p.get("contracts") or 0) != 0]
                except Exception:
                    positions = []
            return send(self, 200, {"exchange": exid, "free": usdt.get("free"),
                                     "used": usdt.get("used"), "total": usdt.get("total"),
                                     "positions": positions})
        return send(self, 404, {"error": "Not found"})

    def _post(self):
        path = urlparse(self.path).path
        if path == "/login":
            return self.login()
        if path == "/logout":
            return self.redirect("/login", "")
        if not self.authorized(): return
        data = self.body()
        if path == "/api/bot/settings":
            try:
                return send(self, 200, {"ok": True, "settings": pe.update_settings(data)})
            except ValueError as exc:
                return send(self, 400, {"error": str(exc)})
        if path == "/api/paper/restore":
            try:
                return send(self, 200, {"ok": True, "restored": pe.restore(data)})
            except ValueError as exc:
                return send(self, 400, {"error": str(exc)})
        if path == "/api/paper/reset":
            pe.reset()
            return send(self, 200, {"ok": True})
        if path in ("/api/paper/order", "/api/paper/close"):
            exid = str(data.get("exchange", config.DEFAULT_EXCHANGE)).lower()
            symbol = str(data.get("symbol", config.DEFAULT_SYMBOL))
            pid = str(data.get("id", "") or "")
            ex = make_exchange(exid)
            price = float(ex.fetch_ticker(symbol).get("last") or 0)
            try:
                if path == "/api/paper/order":
                    side = str(data.get("side", "")).lower()
                    if side not in ("buy", "sell"):
                        return send(self, 400, {"error": "Side must be buy or sell"})
                    lev = int(float(data.get("leverage") or 0)) or None
                    margin = float(data.get("margin", 0) or 0)
                    if margin <= 0 and float(data.get("amount", 0) or 0) > 0:
                        margin = float(data["amount"]) * price / (lev or pe.bot_status()["settings"]["leverage"])
                    pos = pe.manual_open(exid, symbol, "long" if side == "buy" else "short", price, margin, lev,
                                         float(data.get("take_profit", 0) or 0), float(data.get("stop_loss", 0) or 0))
                    return send(self, 200, {"ok": True, "mode": "paper", "position": pos, "message": "Paper order opened; no real order sent."})
                closed = pe.manual_close(exid, symbol, pid, price)
                return send(self, 200, {"ok": True, "mode": "paper", "closed": closed,
                                        "message": "Paper position closed." if closed else "No paper position to close."})
            except ValueError as exc:
                return send(self, 400, {"error": str(exc)})
        if not config.LIVE_TRADING_ENABLED:
            return send(self, 403, {"error": "Live orders are disabled. Set LIVE_TRADING_ENABLED=true after testing."})
        if data.get("confirm") != "CONFIRM LIVE ORDER":
            return send(self, 400, {"error": "Explicit live-order confirmation required"})
        exid = str(data.get("exchange", config.DEFAULT_EXCHANGE)).lower()
        symbol = str(data.get("symbol", config.DEFAULT_SYMBOL))
        ex = make_exchange(exid, private=True)
        if path == "/api/order":
            side = str(data.get("side", "")).lower()
            amount = float(data.get("amount", 0))
            if side not in ("buy", "sell") or amount <= 0:
                return send(self, 400, {"error": "Valid side and positive contract amount required"})
            amount = float(ex.amount_to_precision(symbol, amount))
            try:
                if data.get("leverage"):
                    ex.set_leverage(int(float(data["leverage"])), symbol)
            except Exception:
                pass
            order = ex.create_order(symbol, "market", side, amount)
            return send(self, 200, {"ok": True, "order": {
                "id": order.get("id"), "symbol": order.get("symbol"),
                "side": order.get("side"), "amount": order.get("amount"),
                "status": order.get("status")
            }})
        if path == "/api/close":
            if not ex.has.get("fetchPositions"):
                return send(self, 400, {"error": "Position fetching is not supported by this exchange adapter"})
            positions = ex.fetch_positions([symbol])
            active = [p for p in positions if p.get("symbol") == symbol and float(p.get("contracts") or 0) > 0]
            closed = []
            for p in active:
                side = "sell" if p.get("side") == "long" else "buy"
                amount = float(ex.amount_to_precision(symbol, float(p["contracts"])))
                order = ex.create_order(symbol, "market", side, amount, None, {"reduceOnly": True})
                closed.append({"id": order.get("id"), "side": side, "amount": amount})
            return send(self, 200, {"ok": True, "closed": closed})
        return send(self, 404, {"error": "Not found"})

if __name__ == "__main__":
    pe.start()
    print(f"EEYCASCADE CEX listening on :{PORT}; live orders enabled={config.LIVE_TRADING_ENABLED}; paper bot engine started")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
