"""Synthetic candle builders for Bucket 1 tests."""
from datetime import datetime, timezone

from app.strategy import H4_MS, HOUR_MS, MIN_MS

# Monday 2026-12-07 00:00 UTC
T0 = int(datetime(2026, 12, 7, tzinfo=timezone.utc).timestamp() * 1000)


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
    """Build 1M/1H/4H so that the last two 1M bars form a Bucket 1 SHORT at level 2010.

    Timeline: 30 flat hours (price 2000), then hour 30 contains c1/c2.
    Level: 1H high 2010 in one of the previous 24 hours.
    """
    m1 = flat_history(30)
    # put a 1H high of 2010 in hour 20 (untouched afterwards: later highs stay <= 2000.5)
    idx = 20 * 60 + 10
    m1[idx] = bar(m1[idx]["t"], 2000, 2010.0, 1999.5, 2000)
    t_next = m1[-1]["t"] + MIN_MS
    # c1: bearish, high touches near 2010 (L-3..L+5), close <= L
    c1 = bar(t_next, 2009.0, 2011.0, 2006.0, 2006.5)
    # c2: bearish and close < c1.low (2006.0)
    c2 = bar(t_next + MIN_MS, 2006.4, 2006.6, 2003.0, 2003.5)
    m1 += [c1, c2]

    h1 = h1_from(m1[:-2])  # closed hours before current hour
    # previous closed 1H candle = last one in h1 (hour 29)
    last = dict(h1[-1])
    if prev1h_color == "RED":
        last.update(o=2004.0, c=2000.0)
    elif prev1h_color == "GREEN":
        last.update(o=2000.0, c=2004.0)
    else:
        last.update(o=2002.0, c=2002.0)
    # keep the previous hour's high low (2004.5) so it is not itself a candidate level
    if wick_ok:  # upper wick >= 25% of range for SHORT
        last.update(h=2005.5, l=2002.0)
    else:
        last.update(h=2005.5, l=1990.0)
    h1[-1] = last

    h4 = make_h4(trend, end_before=t_next)
    return m1, h1, h4


def make_long_setup(prev1h_color="GREEN", wick_ok=True, trend="UP"):
    m1 = flat_history(30)
    idx = 20 * 60 + 10
    m1[idx] = bar(m1[idx]["t"], 2000, 2000.5, 1990.0, 2000)  # 1H low 1990
    t_next = m1[-1]["t"] + MIN_MS
    c1 = bar(t_next, 1991.0, 1994.0, 1989.0, 1993.5)   # bullish, low near 1990, close >= 1990
    c2 = bar(t_next + MIN_MS, 1993.6, 1997.0, 1993.4, 1996.5)  # bullish, close > c1.high
    m1 += [c1, c2]
    h1 = h1_from(m1[:-2])
    last = dict(h1[-1])
    if prev1h_color == "GREEN":
        last.update(o=1996.0, c=2000.0)
    elif prev1h_color == "RED":
        last.update(o=2000.0, c=1996.0)
    else:
        last.update(o=1998.0, c=1998.0)
    # keep the previous hour's low high (1995.5) so it is not itself a candidate level
    if wick_ok:  # lower wick >= 25%
        last.update(l=1994.5, h=1998.0)
    else:
        last.update(l=1994.5, h=2010.0)
    h1[-1] = last
    h4 = make_h4(trend, end_before=t_next)
    return m1, h1, h4


def make_h4(trend, end_before, n=200):
    """n closed 4H candles ending before end_before, trending up or down."""
    end_bucket = (end_before // H4_MS) * H4_MS  # current (forming) 4H bucket start
    out = []
    for k in range(n):
        t = end_bucket - (n - k) * H4_MS
        px = 1800 + k * 2.0 if trend == "UP" else 2400 - k * 2.0
        out.append(bar(t, px, px + 1, px - 1, px, H4_MS))
    return out
