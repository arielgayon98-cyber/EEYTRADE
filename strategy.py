"""EMA4/EMA8 entries: pullback and EMA breakout, long+short, closed candles only. Candle = [ts,o,h,l,c,v]."""
NAMES = {2: "Pullback & Bounce", 5: "EMA Breakout"}


FAST, SLOW = 4, 8  # built in


def candle_limit():
    """Enough history for the EMAs to settle."""
    return 120


def ema(v, p):
    a, out = 2 / (p + 1), [v[0]]
    for x in v[1:]:
        out.append(x * a + out[-1] * (1 - a))
    return out


def _mirror(c):  # short setups are long setups on negated prices
    return [[x[0], -x[1], -x[3], -x[2], -x[4]] for x in c]


def _long(c, types):
    o, h, l, cl = ([float(x[i]) for x in c] for i in (1, 2, 3, 4))
    f, s = ema(cl, FAST), ema(cl, SLOW)
    top = max(f[-1], s[-1])
    body = abs(cl[-1] - o[-1])
    green = cl[-1] > o[-1]
    hammer = min(o[-1], cl[-1]) - l[-1] >= body
    engulf = green and cl[-2] < o[-2] and cl[-1] >= o[-2] and o[-1] <= cl[-2]
    # A pullback needs at least 2 of the 3 candles before the confirmation against the trend
    pulled = sum(cl[i] < o[i] for i in (-4, -3, -2)) >= 2
    confirm = green and (engulf or hammer)
    if 2 in types and pulled and confirm:
        low = min(l[-4:])
        if (s[-5] > s[-12] and low <= max(f[i] if f[i] > s[i] else s[i] for i in (-4, -3, -2))
                and s[-1] < cl[-1] < max(h[-12:-3])):
            return 2, low
    if 5 in types and green and cl[-2] <= max(f[-2], s[-2]) and cl[-1] > top:
        return 5, min(l[-5:])
    return None


def signal(c, types):
    """Return (dir, type, stop) or None."""
    if len(c) < 35:
        return None
    for d, data in ((1, c), (-1, _mirror(c))):
        hit = _long(data, types)
        if hit:
            stop = d * hit[1]
            return d, hit[0], stop * (1 - d * 0.0005)
    return None


def _n(x):
    return f"{abs(x):,.8g}" if abs(x) >= 1000 else f"{abs(x):.6g}"


def explain(c, d, typ):
    """Why this type fired on the last closed candle (Tagalog, with the actual numbers)."""
    data = c if d == 1 else _mirror(c)
    h, l, cl = ([float(x[i]) for x in data] for i in (2, 3, 4))
    f, s = ema(cl, FAST), ema(cl, SLOW)
    up = d == 1
    above, below = ("itaas", "ilalim") if up else ("ilalim", "itaas")
    color = "green" if up else "red"
    emas = f"EMA{FAST} {_n(f[-1])}, EMA{SLOW} {_n(s[-1])}"
    if typ == 2:
        why = (f"pullback papunta sa EMA (umabot sa {_n(min(l[-4:]))}), tapos {color} rejection candle; "
               f"EMA{SLOW} {'paakyat' if up else 'pababa'}")
    else:
        why = f"nagsara ang {color} candle sa {above} ng parehong EMA (dating nasa {below} o dikit)"
    return f"{why} · close {_n(cl[-1])} · {emas}"


def daily_levels(daily, price):
    """Nearest daily swing resistance above / support below (yesterday high/low included)."""
    h, l = [float(x[2]) for x in daily], [float(x[3]) for x in daily]
    rs = [h[i] for i in range(2, len(h) - 2) if h[i] == max(h[i-2:i+3])] + h[-1:]
    ss = [l[i] for i in range(2, len(l) - 2) if l[i] == min(l[i-2:i+3])] + l[-1:]
    return min((x for x in rs if x > price), default=None), max((x for x in ss if x < price), default=None)
