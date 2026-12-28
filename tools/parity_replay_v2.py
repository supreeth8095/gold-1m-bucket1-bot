#!/usr/bin/env python3
"""Offline v2 parity check: replay the 5-year XAUUSD 1M CSV through the LIVE bot's own strategy,
trade-management and sizing code, and compare with the approved v2 backtest
(v2 + $20 SL cap + trail 1R after +3R + 24h max hold, 1% compounding from $5,000 -> ~971 trades, ~$31,094).

Usage (from the project folder):
  python tools/parity_replay_v2.py /workspace/stocklearners-xauusd/m1_research/data/XAUUSD_1m_2021_2026_5y.csv
"""
import sys
import time

import pandas as pd

sys.path.insert(0, ".")
from app.config import Settings  # noqa: E402
from app.strategy import MIN_MS, MarketContext, advance_trade, evaluate_c2, new_trade_state, size_position  # noqa: E402

PERIODS = [
    ("Y1", "2021-12-01", "2022-12-01"),
    ("Y2", "2022-12-01", "2023-12-01"),
    ("Y3", "2023-12-01", "2024-12-01"),
    ("Y4", "2024-12-01", "2025-12-01"),
    ("Y5", "2025-12-01", "2026-12-19"),
]


def load(path):
    d = pd.read_csv(path)
    d["timestamp"] = pd.to_datetime(d["timestamp"], utc=True)
    d = d.drop_duplicates("timestamp").sort_values("timestamp")
    d = d[(d.timestamp >= pd.Timestamp("2021-11-01", tz="UTC")) & (d.timestamp < pd.Timestamp("2026-12-19", tz="UTC"))]
    d = d.reset_index(drop=True)
    t = d.timestamp.dt.as_unit("ns").astype("int64") // 1_000_000
    m1 = [dict(t=int(a), o=float(o), h=float(h), l=float(lo), c=float(c), ct=int(a) + MIN_MS - 1)
          for a, o, h, lo, c in zip(t, d.open, d.high, d.low, d.close)]
    return d, m1


def daily_from_1m(d):
    """Same daily candles as the backtest: pandas resample('1D'), weekend filter applied by MarketContext."""
    D = d.set_index("timestamp").resample("1D", label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
    out = []
    for ts, r in D.iterrows():
        ms = int(ts.value // 1_000_000)
        out.append(dict(t=ms, o=float(r.open), h=float(r.high), l=float(r.low), c=float(r.close), ct=ms + 86_400_000 - 1))
    return out


def replay(d, m1, settings):
    params = settings.params()
    ctx = MarketContext(m1, d1=daily_from_1m(d))
    start_ms = int(pd.Timestamp(PERIODS[0][1], tz="UTC").value // 1_000_000)
    last_alert = {}
    active = None
    trades = []
    n = len(m1)
    balance = settings.account_balance
    for i in range(1, n):
        if active is not None:
            ex = advance_trade(active, m1, m1[i]["t"], settings.trail_trigger_r, settings.trail_dist_r)
            if ex is not None:
                active.update(ex)
                gross = (active["entry"] - ex["exit_price"]) if active["side"] == "SHORT" \
                    else (ex["exit_price"] - active["entry"])
                pnl = (gross - settings.spread_usd) * active["oz"]
                balance = round(balance + pnl, 2)
                active.update(gross_pts=gross, net_pnl_usd=pnl, balance_after=balance,
                              net_r=(gross - settings.spread_usd) / active["risk"])
                trades.append(active)
                active = None
        nxt = m1[i + 1] if i + 1 < n else None
        entry_override = nxt["o"] if (nxt is not None and nxt["t"] - m1[i]["t"] == MIN_MS) else None
        ev = evaluate_c2(ctx, i, last_alert, settings.skip_dates, params, entry_override)
        if ev["status"] != "base_signal":
            continue
        last_alert[ev["cooldown_key"]] = ev["signal_time_ms"]
        if not ev.get("v2") or active is not None or nxt is None:
            continue
        if ev["signal_time_ms"] < start_ms:
            continue  # Nov 2021 is warm-up only; the $5,000 compounding starts Dec 1, 2021
        sz = size_position(balance, ev["risk"], settings.risk_pct, settings.min_lot_size, settings.lot_step)
        active = new_trade_state(ev["side"], ev["entry"], ev["initial_sl"], m1[i]["t"] + MIN_MS)
        active.update(signal_time_ms=ev["signal_time_ms"], c2_open_ms=m1[i]["t"], lot_size=sz["lot_size"],
                      oz=sz["oz"], balance_before=balance, level=ev["level"])
    if active is not None:
        # Trade still open when the dataset ends: mark it to market at the last close (reported separately).
        last = m1[-1]
        gross = (active["entry"] - last["c"]) if active["side"] == "SHORT" else (last["c"] - active["entry"])
        pnl = (gross - settings.spread_usd) * active["oz"]
        balance = round(balance + pnl, 2)
        active.update(result="OPEN_AT_DATA_END", exit_price=last["c"], exit_bar_ms=last["t"], gross_pts=gross,
                      net_pnl_usd=pnl, balance_after=balance, net_r=(gross - settings.spread_usd) / active["risk"])
        trades.append(active)
    return trades


def report(trades, start_balance):
    df = pd.DataFrame(trades)
    df["sig"] = pd.to_datetime(df.signal_time_ms, unit="ms", utc=True)
    df = df[df.sig >= pd.Timestamp(PERIODS[0][1], tz="UTC")].reset_index(drop=True)
    bal = start_balance
    peak = bal
    low = bal
    max_dd = 0.0
    max_dd_usd = 0.0
    curve = []
    for r in df.itertuples():
        bal = bal + r.net_pnl_usd
        peak = max(peak, bal)
        low = min(low, bal)
        if peak - bal > max_dd_usd:
            max_dd_usd = peak - bal
            max_dd = (peak - bal) / peak
        curve.append(bal)
    print("trades:", len(df))
    print("exit mix:", df.result.value_counts().to_dict())
    print("win%% (net pnl > 0): %.1f" % (100 * (df.net_pnl_usd > 0).mean()))
    print("start: $%.2f  end: $%.2f  peak: $%.2f  rock bottom: $%.2f" % (start_balance, bal, peak, low))
    print("worst dip: -$%.2f (%.1f%%)" % (max_dd_usd, 100 * max_dd))
    print("lot range: %.2f .. %.2f (median %.2f)" % (df.lot_size.min(), df.lot_size.max(), df.lot_size.median()))
    print("worst trade: $%.2f   best trade: $%.2f" % (df.net_pnl_usd.min(), df.net_pnl_usd.max()))
    green = 0
    for name, s0, e0 in PERIODS:
        sub = df[(df.sig >= pd.Timestamp(s0, tz="UTC")) & (df.sig < pd.Timestamp(e0, tz="UTC"))]
        if len(sub) == 0:
            continue
        b0 = sub.balance_before.iloc[0]
        b1 = sub.balance_after.iloc[-1]
        green += b1 > b0
        print("  %s: trades %3d  $%.2f -> $%.2f  (%+.1f%%)  net R %+.1f" % (
            name, len(sub), b0, b1, 100 * (b1 / b0 - 1), sub.net_r.sum()))
    print("green years: %d/5" % green)
    return df


if __name__ == "__main__":
    t0 = time.time()
    path = sys.argv[1] if len(sys.argv) > 1 else \
        "/workspace/stocklearners-xauusd/m1_research/data/XAUUSD_1m_2021_2026_5y.csv"
    d, m1 = load(path)
    s = Settings.from_env({})
    trades = replay(d, m1, s)
    df = report(trades, s.account_balance)
    out = sys.argv[2] if len(sys.argv) > 2 else None
    if out:
        df.drop(columns=["sig"]).to_csv(out, index=False)
    print("elapsed %.0fs" % (time.time() - t0))
