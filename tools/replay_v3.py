#!/usr/bin/env python3
"""Replay sanity check: run the LIVE v3 bot code (strategy filters + trade management + caps)
over Dukascopy XAUUSD 1m data and compare with the Round 4 Final Champion backtest trades.

Usage (from the project folder):
  python tools/replay_v3.py 2026-06-01 2026-12-18
"""
import sys
import time

import pandas as pd

sys.path.insert(0, ".")
RESEARCH = "/workspace/stocklearners-xauusd/m1_research"
sys.path.insert(0, RESEARCH)

from app.config import Settings  # noqa: E402
from app.strategy import (DAY_MS, MIN_MS, MarketContext, advance_trade, evaluate_c2,  # noqa: E402
                          new_trade_state)

CSV = RESEARCH + "/XAUUSD_1m_2004_2026_22y.csv"


def load(start, end, warmup_days=420):
    d = pd.read_csv(CSV)
    d["timestamp"] = pd.to_datetime(d["timestamp"], utc=True)
    d = d.drop_duplicates("timestamp").sort_values("timestamp")
    a = pd.Timestamp(start, tz="UTC") - pd.Timedelta(days=warmup_days)
    b = pd.Timestamp(end, tz="UTC")
    d = d[(d.timestamp >= a) & (d.timestamp < b)].reset_index(drop=True)
    t = d.timestamp.dt.as_unit("ns").astype("int64") // 1_000_000
    m1 = [dict(t=int(x), o=float(o), h=float(h), l=float(lo), c=float(c), ct=int(x) + MIN_MS - 1)
          for x, o, h, lo, c in zip(t, d.open, d.high, d.low, d.close)]
    D = d.set_index("timestamp").resample("1D", label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
    d1 = [dict(t=int(ts.value // 1_000_000), o=float(r.open), h=float(r.high), l=float(r.low), c=float(r.close),
               ct=int(ts.value // 1_000_000) + DAY_MS - 1) for ts, r in D.iterrows()]
    return m1, d1


def replay(m1, d1, start_ms, s):
    ctx = MarketContext(m1, d1=d1)
    params = s.params()
    last_alert = {}
    active = None
    closed = []  # (close_ms, net_r)
    trades = []
    for i in range(1, len(m1)):
        if active is not None:
            ex = advance_trade(active, m1[: i + 1], None, s.trail_trigger_r, s.trail_dist_r,
                               atr4h_fn=ctx.atr4h_at, atr_mult=s.atr_trail_mult, hold_bars=s.hold_bars,
                               dead_bars=s.dead_trade_bars, dead_mfe_r=s.dead_trade_mfe_r)
            if ex is not None:
                gross = (active["entry"] - ex["exit_price"]) if active["side"] == "SHORT" else (ex["exit_price"] - active["entry"])
                net_r = (gross - s.spread_usd) / active["risk"]
                active.update(ex, net_r=net_r)
                closed.append((ex["exit_bar_ms"] + MIN_MS, net_r))
                trades.append(active)
                active = None
        nxt = m1[i + 1] if i + 1 < len(m1) else None
        override = nxt["o"] if (nxt is not None and nxt["t"] - m1[i]["t"] == MIN_MS) else None
        ev = evaluate_c2(ctx, i, last_alert, s.skip_dates, params, override)
        if ev["status"] != "base_signal":
            continue
        last_alert[ev["cooldown_key"]] = ev["signal_time_ms"]
        if not ev.get("v3") or active is not None or nxt is None or ev["signal_time_ms"] < start_ms:
            continue
        # caps counted by UTC close day / Monday week, keyed on the entry bar time (backtest)
        et = m1[i]["t"] + MIN_MS
        day = et // DAY_MS
        wk = (day + 3) // 7
        dl = sum(1 for t, r in closed if t // DAY_MS == day and r < 0)
        dr = sum(r for t, r in closed if t // DAY_MS == day)
        wr = sum(r for t, r in closed if ((t // DAY_MS) + 3) // 7 == wk)
        if dl >= s.max_daily_losses > 0 or dr <= -s.max_daily_loss_r or wr <= -s.max_weekly_loss_r:
            continue
        active = new_trade_state(ev["side"], ev["entry"], ev["initial_sl"], et)
        active.update(signal_time_ms=ev["signal_time_ms"], level_age_h=ev.get("level_age_h"))
    return trades


def champion(start, end):
    import v2_12y_r4_lib as L
    df = L.simulate(L.candidates(), spread=0.32, cap_losses=2, cap_daily_r=2.0, cap_weekly_r=5.0,
                    ex=L.EX_R3, sw=dict(ts_hours=18, ts_mfe=1.0))
    df = df[(df.t >= pd.Timestamp(start, tz="UTC")) & (df.t < pd.Timestamp(end, tz="UTC"))].copy()
    return df


if __name__ == "__main__":
    t0 = time.time()
    start = sys.argv[1] if len(sys.argv) > 1 else "2026-06-01"
    end = sys.argv[2] if len(sys.argv) > 2 else "2026-12-18"
    m1, d1 = load(start, end)
    s = Settings.from_env({})
    live = replay(m1, d1, int(pd.Timestamp(start, tz="UTC").value // 1_000_000), s)
    lv = pd.DataFrame(live)
    if len(lv):
        lv["sig"] = pd.to_datetime(lv.signal_time_ms, unit="ms", utc=True)
    ch = champion(start, end)
    print("window", start, "->", end)
    print("live v3 code : trades %d  net R %+.1f  exits %s" % (
        len(lv), lv.net_r.sum() if len(lv) else 0, lv.result.value_counts().to_dict() if len(lv) else {}))
    print("R4 champion  : trades %d  net R %+.1f  exits %s" % (
        len(ch), ch.netR.sum(), ch.res.value_counts().to_dict()))
    if len(lv):
        a = set(lv.sig.dt.strftime("%Y-%m-%d %H:%M"))
        b = set(pd.to_datetime(ch.t, utc=True).dt.strftime("%Y-%m-%d %H:%M"))
        print("matched signal times: %d | only live: %d | only champion: %d" % (len(a & b), len(a - b), len(b - a)))
        print("only live:", sorted(a - b)[:15])
        print("only champion:", sorted(b - a)[:15])
    print("elapsed %.0fs" % (time.time() - t0))
