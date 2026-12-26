"""EMA4/EMA8 entry: fresh crossover only, long+short, closed candles only. Candle = [ts,o,h,l,c,v]."""
NAMES = {1: "Fresh EMA Cross"}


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
    l, cl = ([float(x[i]) for x in c] for i in (3, 4))
    f, s = ema(cl, FAST), ema(cl, SLOW)
    # Fresh cross only: it must happen on the last closed candle
    if 1 in types and f[-2] <= s[-2] and f[-1] > s[-1]:
        return 1, min(l[-10:])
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
    cl = [float(x[4]) for x in c]
    f, s = ema(cl, FAST), ema(cl, SLOW)
    side = "itaas" if d == 1 else "ilalim"
    return (f"EMA{FAST} kakatawid lang pa{side} ng EMA{SLOW} · close {_n(cl[-1])} · "
            f"EMA{FAST} {_n(f[-1])}, EMA{SLOW} {_n(s[-1])}")


def daily_levels(daily, price):
    """Nearest daily swing resistance above / support below (yesterday high/low included)."""
    h, l = [float(x[2]) for x in daily], [float(x[3]) for x in daily]
    rs = [h[i] for i in range(2, len(h) - 2) if h[i] == max(h[i-2:i+3])] + h[-1:]
    ss = [l[i] for i in range(2, len(l) - 2) if l[i] == min(l[i-2:i+3])] + l[-1:]
    return min((x for x in rs if x > price), default=None), max((x for x in ss if x < price), default=None)
