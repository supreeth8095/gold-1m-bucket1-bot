"""Bucket 1 rules in pure Python, mirroring the 2-year backtest exactly.

Reference (research, read-only):
  backtest_1h_wick_1m_reversal.py  -> find_signals(fresh_mode="close")
  backtest_buckets12_2y.py         -> annotate(), plan(), simulate_one_at_a_time()

All times are epoch milliseconds (UTC). A candle is a dict:
  {"t": open_time_ms, "o": open, "h": high, "l": low, "c": close, "ct": close_time_ms}
"""
from __future__ import annotations

from datetime import datetime, timezone

MIN_MS = 60_000
HOUR_MS = 3_600_000
H4_MS = 4 * HOUR_MS

MIN_RISK = 1.50
WICK_MIN = 0.25
LEVEL_LOOKBACK = 24
COOLDOWN_MIN = 30
TP_R = 3.0
SL_OFFSET = 5.0
HOLD_BARS = 24 * 60  # backtest hold_mode="bars": 1440 one-minute bars of market time


def iso(ms: int | None) -> str | None:
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def ema(values: list[float], span: int) -> list[float]:
    """Recursive EMA seeded with the first value == pandas Series.ewm(span=span, adjust=False).mean()."""
    if not values:
        return []
    a = 2.0 / (span + 1.0)
    out = [float(values[0])]
    for x in values[1:]:
        out.append(a * float(x) + (1.0 - a) * out[-1])
    return out


def resample(m1: list[dict], period_ms: int) -> list[dict]:
    """Build higher-timeframe candles from 1M candles (UTC buckets, like pandas resample label=left)."""
    out: list[dict] = []
    for b in m1:
        start = (b["t"] // period_ms) * period_ms
        if out and out[-1]["t"] == start:
            cur = out[-1]
            cur["h"] = max(cur["h"], b["h"])
            cur["l"] = min(cur["l"], b["l"])
            cur["c"] = b["c"]
        else:
            out.append({"t": start, "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"], "ct": start + period_ms - 1})
    return out


def drop_unclosed(candles: list[dict], now_ms: int) -> list[dict]:
    """Keep only strictly closed candles. Binance close_time is the last ms of the bar,
    so a bar is closed only once now_ms > close_time."""
    return [c for c in candles if c["ct"] < now_ms]


def bisect_left_t(m1: list[dict], x: int) -> int:
    """Index of the first candle with open time >= x (candles sorted by open time)."""
    lo, hi = 0, len(m1)
    while lo < hi:
        mid = (lo + hi) // 2
        if m1[mid]["t"] < x:
            lo = mid + 1
        else:
            hi = mid
    return lo


def _lower_bound(arr: list[int], x: int) -> int:
    lo, hi = 0, len(arr)
    while lo < hi:
        mid = (lo + hi) // 2
        if arr[mid] < x:
            lo = mid + 1
        else:
            hi = mid
    return lo


class MarketContext:
    """Pre-indexed closed candles for fast repeated evaluation (live scan or replay)."""

    def __init__(self, m1: list[dict], h1: list[dict] | None = None, h4: list[dict] | None = None):
        self.m1 = sorted(m1, key=lambda b: b["t"])
        self.h1 = sorted(h1 if h1 is not None else resample(self.m1, HOUR_MS), key=lambda b: b["t"])
        self.h4 = sorted(h4 if h4 is not None else resample(self.m1, H4_MS), key=lambda b: b["t"])
        self.m1_t = [b["t"] for b in self.m1]
        self.h1_t = [b["t"] for b in self.h1]
        self.h4_t = [b["t"] for b in self.h4]
        closes4 = [b["c"] for b in self.h4]
        self.ema20 = ema(closes4, 20)
        self.ema50 = ema(closes4, 50)

    def index_of(self, open_ms: int) -> int | None:
        i = _lower_bound(self.m1_t, open_ms)
        if i < len(self.m1_t) and self.m1_t[i] == open_ms:
            return i
        return None


def evaluate_c2(ctx: MarketContext, i: int, last_alert: dict, skip_dates: set[str] | None = None) -> dict:
    """Evaluate the closed 1M bar at index i as c2 (c1 = bar i-1).

    status == "base_signal" means the base 1H-level + 1M reversal signal fired; the caller must
    then record the cooldown, exactly like the backtest, even if Bucket 1 filters reject it.
    "bucket1": True means a Bucket 1 trade.
    """
    m1 = ctx.m1
    skip_dates = skip_dates or set()
    c2 = m1[i]
    res: dict = {"c2_open_ms": c2["t"], "c2_open_utc": iso(c2["t"])}
    if i < 1:
        res["status"] = "not_enough_data"
        return res
    c1 = m1[i - 1]
    if c2["t"] - c1["t"] != MIN_MS:
        res["status"] = "c1_c2_not_consecutive"
        return res

    c2_close_ms = c2["t"] + MIN_MS  # == c2 close_time + 1 ms
    close_dt = datetime.fromtimestamp(c2_close_ms / 1000, tz=timezone.utc)
    if close_dt.weekday() >= 5:
        res["status"] = "weekend_skip"
        return res
    if close_dt.strftime("%Y-%m-%d") in skip_dates:
        res["status"] = "holiday_skip"
        return res

    j = i - 1
    # closed 1H bars strictly before c1's hour
    c1_hour = (c1["t"] // HOUR_MS) * HOUR_MS
    nc = _lower_bound(ctx.h1_t, c1_hour)
    if nc <= 0:
        res["status"] = "not_enough_1h_history"
        return res
    first = max(0, nc - LEVEL_LOOKBACK)

    short_c1 = c1["c"] < c1["o"]
    long_c1 = c1["c"] > c1["o"]
    short_c2 = c2["c"] < c2["o"] and c2["c"] < c1["l"]
    long_c2 = c2["c"] > c2["o"] and c2["c"] > c1["h"]
    res["c1"] = {k: c1[k] for k in ("t", "o", "h", "l", "c")}
    res["c2"] = {k: c2[k] for k in ("t", "o", "h", "l", "c")}

    cand = []
    if short_c1 and short_c2:
        for k in range(first, nc):
            L = ctx.h1[k]["h"]
            if not (L - 3.0 <= c1["h"] <= L + 5.0 and c1["c"] <= L):
                continue
            s = _lower_bound(ctx.m1_t, ctx.h1_t[k] + HOUR_MS)  # first 1M bar at/after the 1H close
            if s < j and max(b["c"] for b in m1[s:j]) > L:
                continue
            cand.append(("SHORT", k, L, abs(L - c1["h"])))
    if long_c1 and long_c2:
        for k in range(first, nc):
            L = ctx.h1[k]["l"]
            if not (L - 5.0 <= c1["l"] <= L + 3.0 and c1["c"] >= L):
                continue
            s = _lower_bound(ctx.m1_t, ctx.h1_t[k] + HOUR_MS)
            if s < j and min(b["c"] for b in m1[s:j]) < L:
                continue
            cand.append(("LONG", k, L, abs(L - c1["l"])))
    if not cand:
        res["status"] = "no_setup"
        return res

    avail = []
    for side, k, L, dist in cand:
        la = last_alert.get(f"{side}|{ctx.h1_t[k]}")
        if la is not None and (c2_close_ms - la) < COOLDOWN_MIN * MIN_MS:
            continue
        avail.append((side, k, L, dist))
    if not avail:
        res["status"] = "cooldown_blocked"
        return res
    avail.sort(key=lambda x: (x[3], -x[1]))
    side, k, L, dist = avail[0]

    # Entry reference = c2 close (live price right after c2 closes, ~= next 1M open).
    entry = c2["c"]
    sl = L + SL_OFFSET if side == "SHORT" else L - SL_OFFSET
    if (side == "SHORT" and entry >= sl) or (side == "LONG" and entry <= sl):
        res["status"] = "invalid_sl_side"
        res["side"] = side
        return res

    level_hour = ctx.h1_t[k]
    res.update(
        status="base_signal",
        side=side,
        level=L,
        level_hour_ms=level_hour,
        level_hour_utc=iso(level_hour),
        n_matching_levels=len(avail),
        entry=entry,
        sl=sl,
        cooldown_key=f"{side}|{level_hour}",
        signal_time_ms=c2_close_ms,
    )
    risk = abs(entry - sl)
    res["risk"] = risk
    res["tp"] = entry - TP_R * risk if side == "SHORT" else entry + TP_R * risk

    # ---- 4H trend: closed 4H bars with close <= c2 close
    # bar closes at h4_t + H4_MS; closed if h4_t + H4_MS <= c2_close_ms <=> h4_t < c2_close_ms - H4_MS + 1
    fi = _lower_bound(ctx.h4_t, c2_close_ms - H4_MS + 1) - 1
    if fi < 0:
        res.update(bucket1=False, reject_reason="not_enough_4h_history", trend_4h="UNKNOWN")
        return res
    e20, e50 = ctx.ema20[fi], ctx.ema50[fi]
    trend = "UP" if e20 > e50 else ("DOWN" if e20 < e50 else "FLAT")
    trend_ok = trend == "DOWN" if side == "SHORT" else trend == "UP"
    res.update(trend_4h=trend, h4_ema20=round(e20, 4), h4_ema50=round(e50, 4),
               h4_bar_utc=iso(ctx.h4_t[fi]), trend_ok=trend_ok)

    # ---- previous closed 1H candle: last 1H bar with close <= c2 close
    hi_idx = _lower_bound(ctx.h1_t, c2_close_ms - HOUR_MS + 1) - 1
    if hi_idx < 0:
        res.update(bucket1=False, reject_reason="not_enough_1h_history")
        return res
    p = ctx.h1[hi_idx]
    rng = p["h"] - p["l"]
    if rng > 0:
        wick = (p["h"] - max(p["o"], p["c"])) / rng if side == "SHORT" else (min(p["o"], p["c"]) - p["l"]) / rng
    else:
        wick = 0.0
    color = "RED" if p["c"] < p["o"] else ("GREEN" if p["c"] > p["o"] else "DOJI")
    color_match = (p["c"] < p["o"]) if side == "SHORT" else (p["c"] > p["o"])
    wick_ok = wick >= WICK_MIN
    res.update(
        prev1h_utc=iso(p["t"]),
        prev1h={k2: p[k2] for k2 in ("o", "h", "l", "c")},
        prev1h_color=color,
        prev1h_color_match=color_match,
        prev1h_rejection_wick_pct=round(100 * wick, 1),
        wick_ok=wick_ok,
    )

    reasons = []
    if not trend_ok:
        reasons.append(f"4H trend {trend} does not allow {side}")
    if not color_match:
        reasons.append("previous 1H candle is " + color + " (Bucket 1 needs " + ("RED" if side == "SHORT" else "GREEN") + ")")
    if not wick_ok:
        reasons.append("previous 1H rejection wick %.1f%% < 25%%" % (100 * wick))
    if risk < MIN_RISK:
        reasons.append("risk $%.2f < minimum $%.2f" % (risk, MIN_RISK))
    res["bucket1"] = not reasons
    if reasons:
        res["reject_reason"] = "; ".join(reasons)
    return res


def check_trade_exit(trade: dict, m1: list[dict], last_closed_open_ms: int | None = None) -> dict | None:
    """Did the active trade hit SL, TP or the 24h (1440-bar) max hold?

    trade: {"side", "entry", "sl", "tp", "entry_bar_ms"} where entry_bar_ms is the open time of the
    1M bar right after c2 (the bar the backtest enters on).
    Checks closed bars from the entry bar onward, at most HOLD_BARS bars. SL first if both in one bar.
    """
    short = trade["side"] == "SHORT"
    sl, tp = trade["sl"], trade["tp"]
    start = bisect_left_t(m1, trade["entry_bar_ms"])
    stop = len(m1) if last_closed_open_ms is None else bisect_left_t(m1, last_closed_open_ms + 1)
    window = m1[start: min(stop, start + HOLD_BARS)]
    n_avail = stop - start
    for n, b in enumerate(window, start=1):
        hit_sl = b["h"] >= sl if short else b["l"] <= sl
        hit_tp = b["l"] <= tp if short else b["h"] >= tp
        if hit_sl:
            px = sl
            if (short and b["o"] > sl) or ((not short) and b["o"] < sl):
                px = b["o"]  # gap beyond SL fills at the open
            return {"result": "SL", "exit_price": px, "exit_bar_ms": b["t"], "bars_held": n}
        if hit_tp:
            return {"result": "TP", "exit_price": tp, "exit_bar_ms": b["t"], "bars_held": n}
    if n_avail >= HOLD_BARS:
        b = window[-1]
        return {"result": "TIME", "exit_price": b["c"], "exit_bar_ms": b["t"], "bars_held": HOLD_BARS}
    return None
