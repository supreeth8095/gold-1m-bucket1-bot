"""Synthetic candle builders for Gold Wick Sniper v2 tests."""
from datetime import datetime, timedelta, timezone

from app.strategy import DAY_MS, H4_MS, HOUR_MS, MIN_MS

# Monday 2026-12-07 08:00 UTC -> 30h later the setup forms on Tuesday ~14:00 UTC (outside the Asia skip)
T0 = int(datetime(2026, 12, 7, 8, tzinfo=timezone.utc).timestamp() * 1000)


def bar(t, o, h, l, c, period=MIN_MS):
    return {"t": int(t), "o": float(o), "h": float(h), "l": float(l), "c": float(c), "ct": int(t) + period - 1}


def flat_history(hours=30, price=2000.0, start=T0):
    """hours of flat 1M candles."""
    out = []
    for k in range(hours * 60):
        out.append(bar(start + k * MIN_MS, price, price + 0.5, price - 0.5, price))
    return out


def h1_from(m1):
    from app.strategy import resample
    return resample(m1, HOUR_MS)


def make_short_setup(prev1h_color="RED", wick_ok=True, trend="DOWN"):
    """30 flat hours (price 2000), then hour 30 contains c1/c2 forming a SHORT at 1H high 2010."""
    m1 = flat_history(30)
    idx = 28 * 60 + 10
    m1[idx] = bar(m1[idx]["t"], 2000, 2010.0, 1999.5, 2000)
    t_next = m1[-1]["t"] + MIN_MS
    c1 = bar(t_next, 2009.0, 2011.0, 2006.0, 2006.5)
    c2 = bar(t_next + MIN_MS, 2006.4, 2006.6, 2003.0, 2003.5)
    m1 += [c1, c2]

    h1 = h1_from(m1[:-2])
    last = dict(h1[-1])
    if prev1h_color == "RED":
        last.update(o=2004.0, c=2000.0)
    elif prev1h_color == "GREEN":
        last.update(o=2000.0, c=2004.0)
    else:
        last.update(o=2002.0, c=2002.0)
    if wick_ok:
        last.update(h=2005.5, l=2002.0)
    else:
        last.update(h=2005.5, l=1990.0)
    h1[-1] = last

    h4 = make_h4(trend, end_before=t_next)
    return m1, h1, h4


def make_long_setup(prev1h_color="GREEN", wick_ok=True, trend="UP"):
    m1 = flat_history(30)
    idx = 28 * 60 + 10
    m1[idx] = bar(m1[idx]["t"], 2000, 2000.5, 1990.0, 2000)
    t_next = m1[-1]["t"] + MIN_MS
    c1 = bar(t_next, 1991.0, 1994.0, 1989.0, 1993.5)
    c2 = bar(t_next + MIN_MS, 1993.6, 1997.0, 1993.4, 1996.5)
    m1 += [c1, c2]
    h1 = h1_from(m1[:-2])
    last = dict(h1[-1])
    if prev1h_color == "GREEN":
        last.update(o=1996.0, c=2000.0)
    elif prev1h_color == "RED":
        last.update(o=2000.0, c=1996.0)
    else:
        last.update(o=1998.0, c=1998.0)
    if wick_ok:
        last.update(l=1994.5, h=1998.0)
    else:
        last.update(l=1994.5, h=2010.0)
    h1[-1] = last
    h4 = make_h4(trend, end_before=t_next)
    return m1, h1, h4


def make_h4(trend, end_before, n=200):
    end_bucket = (end_before // H4_MS) * H4_MS
    out = []
    for k in range(n):
        t = end_bucket - (n - k) * H4_MS
        px = 1800 + k * 2.0 if trend == "UP" else 2400 - k * 2.0
        out.append(bar(t, px, px + 1, px - 1, px, H4_MS))
    return out


def make_daily(trend="DOWN", before_ms=T0, n=320, include_weekends=False):
    """n weekday daily candles ending before the UTC day of before_ms (plus weekend candles if asked)."""
    day0 = (before_ms // DAY_MS) * DAY_MS
    out = []
    k = 0
    day = day0
    while len([c for c in out if datetime.fromtimestamp(c / 1000, tz=timezone.utc).weekday() < 5]) < n:
        day -= DAY_MS
        wd = datetime.fromtimestamp(day / 1000, tz=timezone.utc).weekday()
        if wd >= 5 and not include_weekends:
            continue
        out.append(day)
    out.sort()
    res = []
    weekdays = [d for d in out if datetime.fromtimestamp(d / 1000, tz=timezone.utc).weekday() < 5]
    rank = {d: i for i, d in enumerate(weekdays)}
    for d in out:
        wd = datetime.fromtimestamp(d / 1000, tz=timezone.utc).weekday()
        if wd >= 5:
            # weekend candles deliberately go the "wrong" way so a test fails if they are not filtered
            px = 1500.0 if trend == "DOWN" else 2600.0
        else:
            i = rank[d]
            px = 2400 - i * 3.0 if trend == "DOWN" else 1700 + i * 3.0
        res.append(bar(d, px, px + 2, px - 2, px, DAY_MS))
    return res


def shift(candles, ms):
    return [dict(b, t=b["t"] + ms, ct=b["ct"] + ms) for b in candles]
