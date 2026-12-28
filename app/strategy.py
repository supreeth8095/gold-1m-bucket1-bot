"""Gold Wick Sniper v2 rules in pure Python, mirroring the 5-year v2 backtest.

Reference (research, read-only):
  forensic_part2_fixes.find_signals_scaled(d, 0.0012, 0.0018)  -> price-scaled 1H zone + SL buffer
  backtest_buckets12_2y.annotate()                              -> 4H EMA trend + previous 1H colour/wick (Bucket 1)
  forensic_part2_fixes.enrich()                                 -> Daily EMA20/50 trend (Mon-Fri daily bars, prior day)
  v2 rules: skip UTC hours 0-6 (Asia, 5:30 AM-12:30 PM IST), risk <= $20 cap,
            trail SL 1R behind best price once +3R is reached, 24h (1440 bars) max hold,
            1% dynamic lot sizing on the current balance.

All times are epoch milliseconds (UTC). A candle is a dict:
  {"t": open_time_ms, "o": open, "h": high, "l": low, "c": close, "ct": close_time_ms}
"""
from __future__ import annotations

import math
from datetime import datetime, timezone

MIN_MS = 60_000
HOUR_MS = 3_600_000
H4_MS = 4 * HOUR_MS
DAY_MS = 24 * HOUR_MS

WICK_MIN = 0.25
LEVEL_LOOKBACK = 24
COOLDOWN_MIN = 30
HOLD_BARS = 24 * 60  # 1440 one-minute bars of market time (backtest hold_mode="bars")

# ---- v2 defaults (overridable through Settings / environment variables)
TOUCH_ZONE_PCT = 0.0012   # c1 may reach 0.12% of the level on the near side
SL_BUFFER_PCT = 0.0018    # SL = level +/- 0.18% of the level (also the far side of the touch zone)
MIN_RISK_USD = 1.0
MIN_RISK_PCT = 0.0005
MAX_RISK_USD = 20.0       # skip signals whose initial risk is above $20 per oz
TRAIL_TRIGGER_R = 3.0     # start trailing once price is +3R in favour
TRAIL_DIST_R = 1.0        # trail SL stays 1R behind the best price
TRAIL_NOTIFY_STEP_R = 0.5 # push an SL-moved alert only when SL improves by >= 0.5R
SPREAD_USD = 0.32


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


def weekday_of(ms: int) -> int:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).weekday()


def weekday_daily(d1: list[dict]) -> list[dict]:
    """Drop Saturday/Sunday daily candles (Binance PAXGUSDT trades 24/7), like backtest D[D.index.weekday < 5]."""
    return [c for c in d1 if weekday_of((c["t"] // DAY_MS) * DAY_MS) < 5]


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


class V2Params:
    """Strategy parameters (defaults = the approved v2 rules)."""

    def __init__(self, touch_zone_pct: float = TOUCH_ZONE_PCT, sl_buffer_pct: float = SL_BUFFER_PCT,
                 min_risk_usd: float = MIN_RISK_USD, min_risk_pct: float = MIN_RISK_PCT,
                 max_risk_usd: float = MAX_RISK_USD, skip_utc_hours: set[int] | None = None,
                 trail_trigger_r: float = TRAIL_TRIGGER_R, trail_dist_r: float = TRAIL_DIST_R):
        self.touch_zone_pct = touch_zone_pct
        self.sl_buffer_pct = sl_buffer_pct
        self.min_risk_usd = min_risk_usd
        self.min_risk_pct = min_risk_pct
        self.max_risk_usd = max_risk_usd
        self.skip_utc_hours = set(range(0, 7)) if skip_utc_hours is None else set(skip_utc_hours)
        self.trail_trigger_r = trail_trigger_r
        self.trail_dist_r = trail_dist_r


class MarketContext:
    """Pre-indexed closed candles for fast repeated evaluation (live scan or replay)."""

    def __init__(self, m1: list[dict], h1: list[dict] | None = None, h4: list[dict] | None = None,
                 d1: list[dict] | None = None):
        self.m1 = sorted(m1, key=lambda b: b["t"])
        self.h1 = sorted(h1 if h1 is not None else resample(self.m1, HOUR_MS), key=lambda b: b["t"])
        self.h4 = sorted(h4 if h4 is not None else resample(self.m1, H4_MS), key=lambda b: b["t"])
        raw_d = d1 if d1 is not None else resample(self.m1, DAY_MS)
        self.d1 = weekday_daily(sorted(raw_d, key=lambda b: b["t"]))
        self.m1_t = [b["t"] for b in self.m1]
        self.h1_t = [b["t"] for b in self.h1]
        self.h4_t = [b["t"] for b in self.h4]
        self.d1_t = [(b["t"] // DAY_MS) * DAY_MS for b in self.d1]
        closes4 = [b["c"] for b in self.h4]
        self.ema20 = ema(closes4, 20)
        self.ema50 = ema(closes4, 50)
        closes_d = [b["c"] for b in self.d1]
        self.d_ema20 = ema(closes_d, 20)
        self.d_ema50 = ema(closes_d, 50)

    def index_of(self, open_ms: int) -> int | None:
        i = _lower_bound(self.m1_t, open_ms)
        if i < len(self.m1_t) and self.m1_t[i] == open_ms:
            return i
        return None

    def daily_trend_at(self, signal_time_ms: int) -> dict:
        """Daily EMA20/50 of the last Mon-Fri daily candle strictly before the signal's UTC date
        (== backtest searchsorted(D.index, signal_date, 'left') - 1)."""
        day = (signal_time_ms // DAY_MS) * DAY_MS
        di = _lower_bound(self.d1_t, day) - 1
        if di < 0:
            return {"daily_trend": "UNKNOWN", "d_ema20": None, "d_ema50": None, "daily_bar_utc": None}
        e20, e50 = self.d_ema20[di], self.d_ema50[di]
        trend = "BULLISH" if e20 > e50 else ("BEARISH" if e20 < e50 else "FLAT")
        return {"daily_trend": trend, "d_ema20": round(e20, 3), "d_ema50": round(e50, 3),
                "daily_bar_utc": iso(self.d1_t[di]), "daily_bars": di + 1}

    def latest_daily_trend(self, now_ms: int) -> dict:
        return self.daily_trend_at(now_ms)


def evaluate_c2(ctx: MarketContext, i: int, last_alert: dict, skip_dates: set[str] | None = None,
                params: V2Params | None = None, entry_override: float | None = None) -> dict:
    """Evaluate the closed 1M bar at index i as c2 (c1 = bar i-1).

    status == "base_signal" means the base 1H-level + 1M reversal signal fired; the caller must
    then record the cooldown, exactly like the backtest, even if the v2 filters reject it.
    "v2": True means a v2 trade (Bucket 1 + Daily trend + hours + risk limits all pass).
    entry_override: backtest entry = next 1M open (live uses the c2 close as reference).
    """
    p = params or V2Params()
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
            zin, zout = L * p.touch_zone_pct, L * p.sl_buffer_pct
            if not (L - zin <= c1["h"] <= L + zout and c1["c"] <= L):
                continue
            s = _lower_bound(ctx.m1_t, ctx.h1_t[k] + HOUR_MS)  # first 1M bar at/after the 1H close
            if s < j and max(b["c"] for b in m1[s:j]) > L:
                continue
            cand.append(("SHORT", k, L, abs(L - c1["h"])))
    if long_c1 and long_c2:
        for k in range(first, nc):
            L = ctx.h1[k]["l"]
            zin, zout = L * p.touch_zone_pct, L * p.sl_buffer_pct
            if not (L - zout <= c1["l"] <= L + zin and c1["c"] >= L):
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

    # Entry reference = c2 close live (live price right after c2 closes); next 1M open in the backtest.
    entry = c2["c"] if entry_override is None else float(entry_override)
    sl = L + L * p.sl_buffer_pct if side == "SHORT" else L - L * p.sl_buffer_pct
    res["side"] = side
    res["cooldown_key"] = f"{side}|{ctx.h1_t[k]}"
    res["signal_time_ms"] = c2_close_ms
    if (side == "SHORT" and entry >= sl) or (side == "LONG" and entry <= sl):
        res["status"] = "invalid_sl_side"  # backtest drops these before recording the cooldown
        return res

    level_hour = ctx.h1_t[k]
    res.update(
        status="base_signal",
        level=L,
        level_hour_ms=level_hour,
        level_hour_utc=iso(level_hour),
        n_matching_levels=len(avail),
        entry=entry,
        sl=sl,
        initial_sl=sl,
    )
    risk = abs(entry - sl)
    res["risk"] = risk
    sgn = -1.0 if side == "SHORT" else 1.0
    res["trail_trigger_price"] = entry + sgn * p.trail_trigger_r * risk

    reasons: list[str] = []

    # ---- 4H trend: closed 4H bars with close <= c2 close
    fi = _lower_bound(ctx.h4_t, c2_close_ms - H4_MS + 1) - 1
    if fi < 0:
        res.update(trend_4h="UNKNOWN")
        reasons.append("not enough 4H history")
    else:
        e20, e50 = ctx.ema20[fi], ctx.ema50[fi]
        trend = "UP" if e20 > e50 else ("DOWN" if e20 < e50 else "FLAT")
        trend_ok = trend == "DOWN" if side == "SHORT" else trend == "UP"
        res.update(trend_4h=trend, h4_ema20=round(e20, 4), h4_ema50=round(e50, 4),
                   h4_bar_utc=iso(ctx.h4_t[fi]), trend_ok=trend_ok)
        if not trend_ok:
            reasons.append(f"4H trend {trend} does not allow {side}")

    # ---- previous closed 1H candle: last 1H bar with close <= c2 close
    hi_idx = _lower_bound(ctx.h1_t, c2_close_ms - HOUR_MS + 1) - 1
    if hi_idx < 0:
        reasons.append("not enough 1H history")
    else:
        pr = ctx.h1[hi_idx]
        rng = pr["h"] - pr["l"]
        if rng > 0:
            wick = (pr["h"] - max(pr["o"], pr["c"])) / rng if side == "SHORT" else (min(pr["o"], pr["c"]) - pr["l"]) / rng
        else:
            wick = 0.0
        color = "RED" if pr["c"] < pr["o"] else ("GREEN" if pr["c"] > pr["o"] else "DOJI")
        color_match = (pr["c"] < pr["o"]) if side == "SHORT" else (pr["c"] > pr["o"])
        wick_ok = wick >= WICK_MIN
        res.update(
            prev1h_utc=iso(pr["t"]),
            prev1h={k2: pr[k2] for k2 in ("o", "h", "l", "c")},
            prev1h_color=color,
            prev1h_color_match=color_match,
            prev1h_rejection_wick_pct=round(100 * wick, 1),
            wick_ok=wick_ok,
        )
        if not color_match:
            reasons.append("previous 1H candle is " + color + " (needs " + ("RED" if side == "SHORT" else "GREEN") + ")")
        if not wick_ok:
            reasons.append("previous 1H rejection wick %.1f%% < 25%%" % (100 * wick))
    res["bucket1"] = not reasons

    # ---- v2: Daily EMA20/50 trend (prior closed Mon-Fri daily candle)
    dt = ctx.daily_trend_at(c2_close_ms)
    res.update(dt)
    daily_ok = dt["daily_trend"] == ("BEARISH" if side == "SHORT" else "BULLISH")
    res["daily_ok"] = daily_ok
    if not daily_ok:
        reasons.append(f"Daily trend {dt['daily_trend']} does not allow {side}")

    # ---- v2: skip Asia session hours (UTC hour of the c2 close == backtest signal_time hour)
    res["signal_utc_hour"] = close_dt.hour
    if close_dt.hour in p.skip_utc_hours:
        reasons.append("Asia session skip (UTC hour %d)" % close_dt.hour)

    # ---- risk limits
    min_r = max(p.min_risk_usd, entry * p.min_risk_pct)
    res["min_risk"] = round(min_r, 4)
    if risk < min_r:
        reasons.append("risk $%.2f < minimum $%.2f" % (risk, min_r))
    if p.max_risk_usd and risk > p.max_risk_usd:
        reasons.append("risk $%.2f > max $%.2f (SL cap)" % (risk, p.max_risk_usd))

    res["v2"] = not reasons
    if reasons:
        res["reject_reason"] = "; ".join(reasons)
    return res


# ------------------------------------------------------------------ trade management (trailing SL)
def new_trade_state(side: str, entry: float, initial_sl: float, entry_bar_ms: int) -> dict:
    risk = abs(entry - initial_sl)
    sgn = -1.0 if side == "SHORT" else 1.0
    return {
        "side": side,
        "entry": entry,
        "initial_sl": initial_sl,
        "current_sl": initial_sl,
        "risk": risk,
        "best_price": entry,
        "trail_active": False,
        "trail_trigger_price": entry + sgn * TRAIL_TRIGGER_R * risk,
        "entry_bar_ms": entry_bar_ms,
        "bars_checked": 0,
        "last_checked_open_ms": None,
    }


def advance_trade(trade: dict, m1: list[dict], last_closed_open_ms: int | None = None,
                  trail_trigger_r: float = TRAIL_TRIGGER_R, trail_dist_r: float = TRAIL_DIST_R) -> dict | None:
    """Process newly closed 1M bars for an open trade, updating the trade dict in place.

    Conservative order on every bar: (1) check current_sl hit first, (2) update best_price,
    (3) once best is >= +3R, activate the trail and ratchet SL to best -/+ 1R (never backwards).
    After HOLD_BARS (1440) bars without a stop hit, exit at that bar's close (TIME).
    Returns exit info dict when the trade closed, else None.
    """
    short = trade["side"] == "SHORT"
    entry, risk = trade["entry"], trade["risk"]
    start_ms = trade["entry_bar_ms"]
    if trade.get("last_checked_open_ms") is not None:
        start_ms = max(start_ms, trade["last_checked_open_ms"] + 1)
    start = bisect_left_t(m1, start_ms)
    stop = len(m1) if last_closed_open_ms is None else bisect_left_t(m1, last_closed_open_ms + 1)
    for idx in range(start, stop):
        b = m1[idx]
        if b["t"] < trade["entry_bar_ms"]:
            continue
        n = trade.get("bars_checked", 0) + 1
        if n > HOLD_BARS:
            break
        sl = trade["current_sl"]
        hit = b["h"] >= sl if short else b["l"] <= sl
        trade["bars_checked"] = n
        trade["last_checked_open_ms"] = b["t"]
        if hit:
            px = sl
            if (short and b["o"] > sl) or ((not short) and b["o"] < sl):
                px = b["o"]  # gap beyond SL fills at the open
            return {"result": "TRAIL" if trade["trail_active"] else "SL", "exit_price": px,
                    "exit_bar_ms": b["t"], "bars_held": n}
        if short:
            trade["best_price"] = min(trade["best_price"], b["l"])
            fav = entry - trade["best_price"]
        else:
            trade["best_price"] = max(trade["best_price"], b["h"])
            fav = trade["best_price"] - entry
        if fav >= trail_trigger_r * risk - 1e-9:
            trade["trail_active"] = True
            if short:
                trade["current_sl"] = min(trade["current_sl"], trade["best_price"] + trail_dist_r * risk)
            else:
                trade["current_sl"] = max(trade["current_sl"], trade["best_price"] - trail_dist_r * risk)
        if n >= HOLD_BARS:
            return {"result": "TIME", "exit_price": b["c"], "exit_bar_ms": b["t"], "bars_held": n}
    return None


def profit_r(side: str, entry: float, px: float, risk: float) -> float:
    if not risk:
        return 0.0
    return ((entry - px) if side == "SHORT" else (px - entry)) / risk


# ------------------------------------------------------------------ position sizing
def size_position(balance: float, risk_pts: float, risk_pct: float = 0.01,
                  min_lot: float = 0.01, lot_step: float = 0.01) -> dict:
    """1% risk sizing: oz = floor(balance * risk_pct / risk_pts) in whole-oz (= lot_step) steps, min 1 oz."""
    oz_per_lot = 1.0 / lot_step if lot_step > 0 else 100.0  # 0.01 lot = 1 oz
    budget = max(0.0, balance) * risk_pct
    steps = math.floor(budget / risk_pts / 1.0 + 1e-9) if risk_pts > 0 else 0
    min_steps = max(1, int(round(min_lot / lot_step))) if lot_step > 0 else 1
    steps = max(min_steps, steps)
    oz = steps * (lot_step * oz_per_lot)
    lot = round(steps * lot_step, 2)
    return {"lot_size": lot, "oz": oz, "risk_budget_usd": round(budget, 2),
            "actual_risk_usd": round(oz * risk_pts, 2)}
