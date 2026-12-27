#!/usr/bin/env python3
"""Offline parity check: replay historical 1M CSV through the live bot logic and compare with the
research backtest's Bucket 1 standalone trades (pickles produced from the research scripts).

Usage: python tools/parity_replay.py <1m_csv> <ref_trades_pkl>
"""
import sys
import pandas as pd

sys.path.insert(0, ".")
from app.strategy import MIN_MS, MarketContext, check_trade_exit, evaluate_c2  # noqa: E402


def load(path):
    d = pd.read_csv(path)
    d["timestamp"] = pd.to_datetime(d["timestamp"], utc=True)
    d = d.drop_duplicates("timestamp").sort_values("timestamp").reset_index(drop=True)
    t = d.timestamp.dt.as_unit("ns").astype("int64") // 1_000_000
    return [dict(t=int(a), o=float(o), h=float(h), l=float(lo), c=float(c), ct=int(a) + MIN_MS - 1)
            for a, o, h, lo, c in zip(t, d.open, d.high, d.low, d.close)]


def replay(m1, entry_mode="next_open"):
    ctx = MarketContext(m1)
    last_alert = {}
    active = None
    trades, base_sigs = [], []
    n = len(m1)
    for i in range(1, n):
        # manage open trade with bars closed up to and including c2 (index i)
        if active is not None:
            ex = check_trade_exit(active, m1, m1[i]["t"])
            if ex is not None:
                active.update(ex)
                trades.append(active)
                active = None
        ev = evaluate_c2(ctx, i, last_alert, set())
        if ev["status"] != "base_signal":
            continue
        last_alert[ev["cooldown_key"]] = ev["signal_time_ms"]
        base_sigs.append(ev)
        if not ev.get("bucket1"):
            continue
        if active is not None:
            continue
        if i + 1 >= n:
            break
        entry = m1[i + 1]["o"] if entry_mode == "next_open" else m1[i]["c"]
        side = ev["side"]
        sl = ev["sl"]
        if (side == "SHORT" and entry >= sl) or (side == "LONG" and entry <= sl):
            continue
        risk = abs(entry - sl)
        if risk < 1.5:
            continue
        tp = entry - 3 * risk if side == "SHORT" else entry + 3 * risk
        active = dict(side=side, entry=entry, sl=sl, tp=tp, risk=risk, level=ev["level"],
                      c2_open_ms=m1[i]["t"], entry_bar_ms=m1[i]["t"] + MIN_MS, signal_time_ms=ev["signal_time_ms"])
    if active is not None:
        ex = check_trade_exit(active, m1)
        if ex:
            active.update(ex)
        trades.append(active)
    return trades, base_sigs


if __name__ == "__main__":
    m1 = load(sys.argv[1])
    ref = pd.read_pickle(sys.argv[2])
    ref_keys = set(zip(pd.to_datetime(ref.c2_ts).dt.as_unit("ns").astype("int64") // 1_000_000, ref.side))
    for mode in ["next_open", "c2_close"]:
        trades, base_sigs = replay(m1, mode)
        keys = set((t["c2_open_ms"], t["side"]) for t in trades)
        inwin = lambda ms: pd.Timestamp("2024-12-01").value // 10**6 <= ms < pd.Timestamp("2026-12-19").value // 10**6
        kw = {k for k in keys if inwin(k[0])}
        rw = {k for k in ref_keys if inwin(k[0])}
        closed = [t for t in trades if "result" in t and inwin(t["c2_open_ms"])]
        gross = sum(((t["entry"] - t["exit_price"]) if t["side"] == "SHORT" else (t["exit_price"] - t["entry"])) / t["risk"] for t in closed)
        net = gross - sum(0.32 / t["risk"] for t in closed)
        res = pd.Series([t["result"] for t in closed]).value_counts().to_dict()
        print(mode, "all trades", len(trades), "| in 2y window", len(kw), "ref", len(rw),
              "| match", len(kw & rw), "| only live", len(kw - rw), "| only ref", len(rw - kw),
              "| grossR %.2f netR %.2f" % (gross, net), res)
        if kw - rw:
            print("  sample only live:", sorted(kw - rw)[:5])
        if rw - kw:
            print("  sample only ref:", sorted(rw - kw)[:5])
