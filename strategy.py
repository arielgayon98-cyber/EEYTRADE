"""EMA2/4 entries (5 types), long+short, closed candles only. Candle = [ts,o,h,l,c,v]."""
NAMES = {1: "Crossover", 2: "Pullback & Bounce", 3: "Liquidity Sweep", 4: "Breakout & Retest", 5: "EMA Breakout"}


PERIODS = {"2/4": (2, 4), "9/15": (9, 15), "9/26": (9, 26)}
FAST, SLOW = 2, 4


def set_ema(name):
    global FAST, SLOW
    FAST, SLOW = PERIODS[name]


def adx(c, n=14):
    """Wilder ADX: trend strength only, not direction."""
    tr = up = dn = val = 0.0
    seen = []
    for i in range(1, len(c)):
        h, l, ph, pl, pc = (float(x) for x in (c[i][2], c[i][3], c[i-1][2], c[i-1][3], c[i-1][4]))
        a, b = h - ph, pl - l
        k = 1 if i <= n else 1 - 1 / n
        tr = tr * k + max(h - l, abs(h - pc), abs(l - pc))
        up = up * k + (a if a > b and a > 0 else 0)
        dn = dn * k + (b if b > a and b > 0 else 0)
        if i >= n:
            dx = 100 * abs(up - dn) / (up + dn) if up + dn else 0.0
            seen.append(dx)
            val = sum(seen) / len(seen) if len(seen) <= n else (val * (n - 1) + dx) / n
    return val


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
    if 3 in types:
        swing = min(l[-23:-3])
        if min(l[-3:]) < swing < cl[-1] and green and cl[-1] > top and cl[-2] <= max(f[-2], s[-2]):
            return 3, min(l[-3:])
    # Types 2 and 4 need a real pullback: at least 2 of the 3 candles before the confirmation are against the trend
    pulled = sum(cl[i] < o[i] for i in (-4, -3, -2)) >= 2
    confirm = green and (engulf or hammer)
    rng = sum(h[i] - l[i] for i in range(-15, -1)) / 14
    if 4 in types and pulled and confirm:
        level = max(h[-30:-10])
        low = min(l[-3:])
        if (any(x > level for x in cl[-10:-4]) and level - rng * 0.5 <= low <= level + rng * 0.25
                and level < cl[-1] <= level + rng * 1.5 and cl[-1] > s[-1]):
            return 4, min(l[-4:])
    if 2 in types and pulled and confirm:
        low = min(l[-4:])
        if (s[-5] > s[-12] and low <= max(f[i] if f[i] > s[i] else s[i] for i in (-4, -3, -2))
                and s[-1] < cl[-1] < max(h[-12:-3])):
            return 2, low
    if 5 in types and green and cl[-2] <= max(f[-2], s[-2]) and cl[-1] > top:
        return 5, min(l[-5:])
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


def daily_levels(daily, price):
    """Nearest daily swing resistance above / support below (yesterday high/low included)."""
    h, l = [float(x[2]) for x in daily], [float(x[3]) for x in daily]
    rs = [h[i] for i in range(2, len(h) - 2) if h[i] == max(h[i-2:i+3])] + h[-1:]
    ss = [l[i] for i in range(2, len(l) - 2) if l[i] == min(l[i-2:i+3])] + l[-1:]
    return min((x for x in rs if x > price), default=None), max((x for x in ss if x < price), default=None)


def cross_state(c):
    cl = [float(x[4]) for x in c]
    f, s = ema(cl, FAST), ema(cl, SLOW)
    d = 1 if f[-1] > s[-1] else -1
    cross = d if (f[-2] - s[-2]) * d <= 0 else 0
    return d, cross
