"""Locked sideways-market (Range) strategy + monthly 12m-efficiency regime gate.

Additive, isolated module for Gold Wick Sniper v3.2.0:
  - Monthly regime gate: on the 1st of each UTC month (or on startup), compute 12-month
    directional efficiency from the last 252 completed weekday daily close changes
    (|C_now - C_252_ago| / sum(|C_k - C_{k-1}|)). If < RANGE_EFF12_MAX (default 0.15),
    the range strategy is ACTIVE for the whole month; otherwise OFF.
  - Range strategy (long-only, evaluated at every closed 1H bar while active):
      1. 10-day efficiency < 0.30 (last 10 completed weekday daily close changes).
      2. 10-day box = min(low) .. max(high) of last 10 completed weekday daily bars;
         box width must be >= $8.00 and <= 6.0 * median(20-day daily high-low range).
      3. Closed 1H candle dips below box_low (low < box_low), closes back above box_low
         (close > box_low), and closes in the lower 45% of the box
         (close < box_low + 0.45 * box_width).
      4. Enter LONG at the 1H close; SL = h1_low - $0.50 (skip if risk < $2 or > $6);
         TP = box_low + 1.2 * box_width (skip if TP <= entry + 0.5 * risk).
      5. Time stop: 48 hours of trading time (2,880 1m bars).
      6. Limits: 1 open range trade at a time, max 2 range trades per UTC day,
         60-minute cooldown after exit.
  - Separate $5,000 paper balance (RANGE_RISK_PCT default 0.5% per trade, rounded to 0.01 lot).
  - Fail-safe: any exception is logged and never affects v3 scanning.
"""
from __future__ import annotations

import logging
import statistics
from datetime import datetime, timezone

from . import alerts as al
from .market_data import D1_BARS, H1_BARS
from .strategy import DAY_MS, HOUR_MS, MIN_MS, iso, size_position, weekday_daily

log = logging.getLogger("wicksniper.range")

EFF12_LOOKBACK = 252
EFF10_LOOKBACK = 10
EFF10_MAX = 0.30
BOX_DAYS = 10
BOX_MIN_WIDTH = 8.0
BOX_MAX_UD1_MULT = 6.0
UD1_LOOKBACK = 20
CLOSE_MAX_BOX_FRAC = 0.45
SL_BUFFER_USD = 0.50
MIN_SL_USD = 2.0
MAX_SL_USD = 6.0
TARGET_BOX_MULT = 1.2
MIN_TP_R = 0.5
MAX_HOLD_MIN = 48 * 60       # 2,880 1m bars of trading time
COOLDOWN_MIN = 60
MAX_TRADES_PER_UTC_DAY = 2


def utc_month_str(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m")


def utc_month_start_ms(ms: int) -> int:
    dt = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    start = datetime(dt.year, dt.month, 1, tzinfo=timezone.utc)
    return int(start.timestamp() * 1000)


def utc_day_str(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def compute_efficiency(closes: list[float], n: int) -> float | None:
    """Directional efficiency over the last n daily changes (requires n + 1 closes)."""
    if len(closes) < n + 1:
        return None
    sub = closes[-(n + 1):]
    den = sum(abs(sub[i] - sub[i - 1]) for i in range(1, len(sub)))
    if den <= 1e-9:
        return 1.0
    return abs(sub[-1] - sub[0]) / den


def compute_monthly_eff12m(d1: list[dict], now_ms: int) -> float | None:
    """Compute 12-month efficiency using completed weekday daily bars available at the start of
    now_ms's UTC month (deterministic across mid-month restarts), falling back to all completed
    bars up to now_ms if history before month start is shorter than 253 bars."""
    wd = weekday_daily(d1)
    ms_start = utc_month_start_ms(now_ms)
    before_month = [c for c in wd if c["t"] + DAY_MS <= ms_start]
    if len(before_month) >= EFF12_LOOKBACK + 1:
        return compute_efficiency([float(c["c"]) for c in before_month], EFF12_LOOKBACK)
    completed = [c for c in wd if c["t"] + DAY_MS <= now_ms]
    return compute_efficiency([float(c["c"]) for c in completed], EFF12_LOOKBACK)


def compute_box_context(d1_wd: list[dict], as_of_ms: int) -> dict | None:
    """Compute 10-day efficiency, 10-day box [low, high], and 20-day median daily range
    using strictly completed weekday daily bars available at or before as_of_ms."""
    avail = [c for c in d1_wd if c["t"] + DAY_MS <= as_of_ms]
    if len(avail) < max(UD1_LOOKBACK, EFF10_LOOKBACK + 1, BOX_DAYS):
        return None
    closes = [float(c["c"]) for c in avail]
    eff10 = compute_efficiency(closes, EFF10_LOOKBACK)
    if eff10 is None:
        return None
    box_bars = avail[-BOX_DAYS:]
    box_lo = min(float(c["l"]) for c in box_bars)
    box_hi = max(float(c["h"]) for c in box_bars)
    box_w = box_hi - box_lo
    ranges = [float(c["h"]) - float(c["l"]) for c in avail[-UD1_LOOKBACK:]]
    u_d1 = float(statistics.median(ranges))
    return {
        "eff10d": eff10,
        "box_low": box_lo,
        "box_high": box_hi,
        "box_width": box_w,
        "u_d1": u_d1,
        "as_of_daily_utc": iso(avail[-1]["t"]),
    }


def evaluate_h1_entry(h1_bar: dict, d1_wd: list[dict], entry_override: float | None = None) -> dict:
    """Evaluate a single closed 1H bar for a locked Range LONG entry."""
    h1_close_ms = int(h1_bar["t"]) + HOUR_MS
    box = compute_box_context(d1_wd, h1_close_ms)
    if box is None:
        return {"signal": False, "reason": "insufficient_daily_history"}

    eff10 = box["eff10d"]
    box_lo = box["box_low"]
    box_hi = box["box_high"]
    box_w = box["box_width"]
    u_d1 = box["u_d1"]

    if not (eff10 < EFF10_MAX):
        return {"signal": False, "reason": "eff10d_above_max", "box": box}
    if box_w < BOX_MIN_WIDTH:
        return {"signal": False, "reason": "box_too_narrow", "box": box}
    if u_d1 > 0 and box_w > BOX_MAX_UD1_MULT * u_d1:
        return {"signal": False, "reason": "box_too_wide", "box": box}

    lo = float(h1_bar["l"])
    cl = float(h1_bar["c"])
    if not (lo < box_lo and cl > box_lo):
        return {"signal": False, "reason": "no_sweep_reclaim", "box": box}
    if not (cl < box_lo + CLOSE_MAX_BOX_FRAC * box_w):
        return {"signal": False, "reason": "close_above_45pct_box", "box": box}

    entry = cl if entry_override is None else float(entry_override)
    sl = lo - SL_BUFFER_USD
    risk = entry - sl
    tp = box_lo + TARGET_BOX_MULT * box_w

    if risk < MIN_SL_USD:
        return {"signal": False, "reason": "sl_too_tight", "risk": risk, "box": box}
    if risk > MAX_SL_USD:
        return {"signal": False, "reason": "sl_too_wide", "risk": risk, "box": box}
    if tp <= entry + MIN_TP_R * risk:
        return {"signal": False, "reason": "tp_too_close", "risk": risk, "tp": tp, "box": box}

    return {
        "signal": True,
        "side": "LONG",
        "h1_open_ms": int(h1_bar["t"]),
        "h1_close_ms": h1_close_ms,
        "entry": entry,
        "sl": sl,
        "tp": tp,
        "risk": risk,
        "box": box,
    }


def advance_range_trade(trade: dict, bars: list[dict], bar_minutes: int) -> dict | None:
    """Advance an open LONG range trade over strictly closed bars (1m or 1h).

    Worst-case intrabar ordering: SL checked before TP, then 48h (2,880 min) time stop.
    Returns exit dict {result, exit_price, exit_bar_ms, exit_close_ms} or None if still open.
    """
    bar_ms = bar_minutes * MIN_MS
    last_checked_end = int(trade.get("last_checked_end_ms") or trade["opened_at_ms"])
    bars_held = int(trade.get("bars_held_min") or 0)
    sl = float(trade["sl"])
    tp = float(trade["tp"])

    for b in bars:
        b_open = int(b["t"])
        b_end = b_open + bar_ms
        # Skip any bar that ended at or before what we already processed.
        if b_end <= last_checked_end:
            continue
        # Skip bars that started before the trade opened (when advancing on 1h bars).
        if b_open < int(trade["opened_at_ms"]):
            continue
        bars_held += bar_minutes
        trade["bars_held_min"] = bars_held
        trade["last_checked_end_ms"] = b_end

        if float(b["l"]) <= sl:
            return {"result": "SL", "exit_price": sl, "exit_bar_ms": b_open, "exit_close_ms": b_end}
        if float(b["h"]) >= tp:
            return {"result": "TP", "exit_price": tp, "exit_bar_ms": b_open, "exit_close_ms": b_end}
        if bars_held >= MAX_HOLD_MIN:
            return {"result": "TIME", "exit_price": float(b["c"]), "exit_bar_ms": b_open, "exit_close_ms": b_end}
    return None


def empty_range_state(initial_balance: float = 5000.0) -> dict:
    return {
        "active": None,                # bool once evaluated
        "regime_month": None,          # "YYYY-MM"
        "eff12m": None,
        "announced_month": None,       # "YYYY-MM" of last startup/flip alert
        "announced_active": None,      # bool of last announced regime
        "eff10d": None,
        "box_low": None,
        "box_high": None,
        "last_h1_open_ms": None,       # last evaluated closed 1H bar open_ms (dedupe)
        "last_checked_h1_bucket": None,
        "last_check_utc": None,
        "last_exit_ms": None,          # for 60m cooldown after exit
        "trades_day_utc": None,        # "YYYY-MM-DD"
        "trades_day_count": 0,
        "trade_seq": {},               # {"date_ist": "DD-MM-YY", "count": n}
        "balance": float(initial_balance),
        "peak_balance": float(initial_balance),
        "closed_trades_count": 0,
        "total_pnl_usd": 0.0,
        "active_trade": None,
        "last_closed_trade": None,
        "last_error": None,
    }


class RangeRunner:
    """Isolated, fail-safe runner for the locked Range strategy alongside v3."""

    def __init__(self, settings, store, client, notifier, alarm=None):
        self.s = settings
        self.store = store
        self.client = client
        self.notifier = notifier
        self.alarm = alarm

    def _state(self) -> dict:
        st = self.store.state
        r = st.get("range")
        if not isinstance(r, dict):
            r = empty_range_state(self.s.account_balance)
            st["range"] = r
        else:
            # Ensure all keys exist when upgrading an older state.json
            defaults = empty_range_state(self.s.account_balance)
            for k, v in defaults.items():
                if k not in r:
                    r[k] = v
        return r

    def _next_trade_number(self, opened_ms: int) -> tuple[int, str]:
        r = self._state()
        day = al.ist_dt(opened_ms).strftime("%d-%m-%y")
        seq = r.get("trade_seq") or {}
        n = int(seq.get("count", 0)) + 1 if seq.get("date_ist") == day else 1
        r["trade_seq"] = {"date_ist": day, "count": n}
        return n, day

    def _send(self, text: str, priority: str = "high", alarm_kind: str | None = None,
              trade: dict | None = None) -> dict:
        if alarm_kind and self.alarm is not None:
            try:
                return self.alarm.send_actionable(text, priority, alarm_kind, trade)
            except Exception:
                log.exception("Range alarm send failed; sending normal alert")
        if hasattr(self.notifier, "send_alert"):
            return self.notifier.send_alert(text, priority=priority)
        return self.notifier.send(al.heading(text), al.plain(text), {"Priority": priority})

    def _trades_today(self, r: dict, when_ms: int) -> int:
        day = utc_day_str(when_ms)
        return int(r.get("trades_day_count") or 0) if r.get("trades_day_utc") == day else 0

    def _inc_trades_today(self, r: dict, when_ms: int) -> None:
        day = utc_day_str(when_ms)
        if r.get("trades_day_utc") == day:
            r["trades_day_count"] = int(r.get("trades_day_count") or 0) + 1
        else:
            r["trades_day_utc"] = day
            r["trades_day_count"] = 1

    def _update_regime(self, r: dict, d1: list[dict], now_ms: int, events: list) -> None:
        cur_month = utc_month_str(now_ms)
        if r.get("regime_month") != cur_month or r.get("active") is None:
            eff12 = compute_monthly_eff12m(d1, now_ms)
            if eff12 is None:
                return
            active = eff12 < float(self.s.range_eff12_max)
            r["regime_month"] = cur_month
            r["eff12m"] = round(eff12, 4)
            r["active"] = active

        # Startup announcement (once) or monthly flip announcement (once per flip)
        if not getattr(self.s, "range_notify_regime", True):
            r["announced_month"] = r.get("regime_month")
            r["announced_active"] = r.get("active")
            return

        ann_month = r.get("announced_month")
        ann_active = r.get("announced_active")
        active = r.get("active")
        if active is None:
            return
        should_notify = False
        reason = None
        if ann_month is None:
            should_notify = True
            reason = "startup"
        elif ann_month != cur_month and active != ann_active:
            should_notify = True
            reason = "monthly_flip"

        r["announced_month"] = cur_month
        r["announced_active"] = active
        if should_notify:
            text = al.range_regime_message(active, float(r["eff12m"]), float(self.s.range_eff12_max))
            ev = {
                "event": "range_regime_" + reason,
                "month": cur_month,
                "active": active,
                "eff12m": r["eff12m"],
                "notification": self._send(text, priority="default"),
            }
            events.append(ev)

    def _close_trade(self, r: dict, trade: dict, ex: dict, events: list) -> None:
        spread = float(self.s.spread_usd)
        gross_pts = float(ex["exit_price"]) - float(trade["entry"])
        oz = float(trade.get("oz", 1.0))
        net_pnl = round((gross_pts - spread) * oz, 2)
        risk = float(trade["risk"])
        net_r = (gross_pts - spread) / risk if risk else 0.0
        bal_before = float(r.get("balance", self.s.account_balance))
        bal_after = round(bal_before + net_pnl, 2)
        r["balance"] = bal_after
        r["peak_balance"] = round(max(float(r.get("peak_balance", bal_before)), bal_after), 2)
        r["closed_trades_count"] = int(r.get("closed_trades_count", 0)) + 1
        r["total_pnl_usd"] = round(float(r.get("total_pnl_usd", 0.0)) + net_pnl, 2)
        r["last_exit_ms"] = int(ex["exit_close_ms"])

        closed = dict(trade)
        closed.update(
            result=ex["result"],
            exit_price=float(ex["exit_price"]),
            exit_bar_ms=int(ex["exit_bar_ms"]),
            exit_bar_utc=iso(int(ex["exit_bar_ms"])),
            gross_pts=round(gross_pts, 3),
            net_r=round(net_r, 3),
            net_pnl_usd=net_pnl,
            balance_before=round(bal_before, 2),
            balance_after=bal_after,
        )
        r["active_trade"] = None
        r["last_closed_trade"] = closed
        if self.alarm is not None:
            self.alarm.trade_closed(trade)

        ev = {
            "event": "range_trade_closed",
            "result": ex["result"],
            "exit_price": closed["exit_price"],
            "net_r": round(net_r, 2),
            "net_pnl_usd": net_pnl,
            "balance": bal_after,
        }
        if self.s.notify_on_close:
            text = al.range_close_message(trade, closed)
            kind = "range_close_time" if ex["result"] == "TIME" else None
            ev["notification"] = self._send(text, "urgent" if kind else "high", kind, trade)
        events.append(ev)
        log.info("Range trade closed: %s pnl %.2f (%.2fR)", ex["result"], net_pnl, net_r)

    def _open_trade(self, r: dict, sig: dict, events: list) -> None:
        bal = float(r.get("balance", self.s.account_balance))
        risk_frac = float(self.s.range_risk_pct) / 100.0
        sz = size_position(bal, sig["risk"], risk_frac, self.s.min_lot_size, self.s.lot_step)
        opened_ms = int(sig["h1_close_ms"])
        trade_no, trade_day = self._next_trade_number(opened_ms)
        trade = {
            "strategy": "range",
            "side": "LONG",
            "trade_no": trade_no,
            "trade_day_ist": trade_day,
            "opened_at_ms": opened_ms,
            "opened_at_utc": iso(opened_ms),
            "h1_open_ms": int(sig["h1_open_ms"]),
            "entry": round(float(sig["entry"]), 4),
            "sl": round(float(sig["sl"]), 4),
            "tp": round(float(sig["tp"]), 4),
            "risk": round(float(sig["risk"]), 4),
            "lot_size": sz["lot_size"],
            "oz": sz["oz"],
            "actual_risk_usd": sz["actual_risk_usd"],
            "balance_at_entry": round(bal, 2),
            "bars_held_min": 0,
            "last_checked_end_ms": opened_ms,
            "box_low": round(float(sig["box"]["box_low"]), 4),
            "box_high": round(float(sig["box"]["box_high"]), 4),
            "eff10d": round(float(sig["box"]["eff10d"]), 4),
        }
        r["active_trade"] = trade
        self._inc_trades_today(r, opened_ms)
        text = al.range_entry_message(trade)
        ev = {
            "event": "range_trade_opened",
            "trade_no": trade_no,
            "entry": trade["entry"],
            "sl": trade["sl"],
            "tp": trade["tp"],
            "lot_size": trade["lot_size"],
            "notification": self._send(text, priority="urgent", alarm_kind="range_new_trade", trade=trade),
        }
        events.append(ev)
        log.info("Range trade opened: LONG @ %.2f SL %.2f TP %.2f lot %.2f",
                 trade["entry"], trade["sl"], trade["tp"], trade["lot_size"])

    def tick(self, now_ms: int, fetched: dict | None = None) -> dict:
        """Run one isolated, fail-safe range check. Never raises."""
        if not getattr(self.s, "range_enabled", True):
            return {"status": "disabled"}
        try:
            with self.store.lock:
                return self._tick_locked(now_ms, fetched)
        except Exception as exc:
            log.exception("Range strategy tick failed (v3 unaffected)")
            try:
                with self.store.lock:
                    self._state()["last_error"] = "%s: %s" % (type(exc).__name__, exc)
                    self.store.save()
            except Exception:
                pass
            return {"status": "error", "error": "%s: %s" % (type(exc).__name__, exc)}

    def _tick_locked(self, now_ms: int, fetched: dict | None) -> dict:
        r = self._state()
        r["last_error"] = None
        events: list = []
        h1_bucket = now_ms // HOUR_MS

        # Decide whether we have data from v3 or need our own lightweight fetch.
        if fetched is not None:
            d1 = fetched.get("d1") or []
            h1 = fetched.get("h1") or []
            m1 = fetched.get("m1") or []
        else:
            # v3 was skipped/throttled/paused. Be strict with Twelve Data credits:
            dt = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc)
            if self.s.data_provider == "twelvedata" and dt.weekday() >= 5:
                return {"status": "skipped", "reason": "weekend"}
            # Only fetch independently during quiet hours if range is already known ON
            # or has an open trade, and at most once per new UTC hour.
            if not (r.get("active") is True or r.get("active_trade")):
                return {"status": "skipped", "reason": "inactive_or_uninitialized"}
            if r.get("last_checked_h1_bucket") == h1_bucket:
                return {"status": "skipped", "reason": "already_checked_this_hour"}
            d1 = self.client.closed("1d", D1_BARS, now_ms)
            h1 = self.client.closed("1h", H1_BARS, now_ms)
            m1 = []

        r["last_checked_h1_bucket"] = h1_bucket
        r["last_check_utc"] = iso(now_ms)

        # 1) Update monthly regime gate (and announce on startup / flip).
        self._update_regime(r, d1, now_ms, events)

        d1_wd = weekday_daily(d1)
        latest_box = compute_box_context(d1_wd, now_ms)
        if latest_box is not None:
            r["eff10d"] = round(latest_box["eff10d"], 4)
            r["box_low"] = round(latest_box["box_low"], 4)
            r["box_high"] = round(latest_box["box_high"], 4)

        # 2) Manage an open range trade (even if the month just flipped OFF).
        trade = r.get("active_trade")
        if trade:
            if m1:
                ex = advance_range_trade(trade, m1, bar_minutes=1)
            elif h1:
                ex = advance_range_trade(trade, h1, bar_minutes=60)
            else:
                ex = None
            if ex is not None:
                self._close_trade(r, trade, ex, events)

        # 3) Evaluate newly closed 1H bars (strictly once per 1H bar).
        if h1:
            last_h1 = r.get("last_h1_open_ms")
            if last_h1 is None:
                todo = [h1[-1]]  # fresh start: only the newest closed 1H bar
            else:
                todo = [b for b in h1 if int(b["t"]) > int(last_h1)]
            for b in todo:
                r["last_h1_open_ms"] = int(b["t"])
                if not r.get("active"):
                    continue
                if r.get("active_trade") is not None:
                    continue
                h1_close_ms = int(b["t"]) + HOUR_MS
                last_exit = r.get("last_exit_ms")
                if last_exit is not None and h1_close_ms < int(last_exit) + COOLDOWN_MIN * MIN_MS:
                    continue
                if self._trades_today(r, h1_close_ms) >= MAX_TRADES_PER_UTC_DAY:
                    continue
                sig = evaluate_h1_entry(b, d1_wd)
                if sig.get("signal"):
                    self._open_trade(r, sig, events)

        self.store.save()
        return {
            "status": "ok",
            "active": r.get("active"),
            "regime_month": r.get("regime_month"),
            "eff12m": r.get("eff12m"),
            "eff10d": r.get("eff10d"),
            "active_trade": r.get("active_trade"),
            "events": events,
        }

    def health_payload(self) -> dict:
        try:
            r = self._state()
            return {
                "enabled": bool(getattr(self.s, "range_enabled", True)),
                "active": r.get("active"),
                "regime_month": r.get("regime_month"),
                "eff12m": r.get("eff12m"),
                "eff12m_max": float(self.s.range_eff12_max),
                "eff10d": r.get("eff10d"),
                "box_low": r.get("box_low"),
                "box_high": r.get("box_high"),
                "risk_pct": float(self.s.range_risk_pct),
                "balance": round(float(r.get("balance", self.s.account_balance)), 2),
                "peak_balance": round(float(r.get("peak_balance", self.s.account_balance)), 2),
                "closed_trades_count": int(r.get("closed_trades_count", 0)),
                "total_pnl_usd": round(float(r.get("total_pnl_usd", 0.0)), 2),
                "active_trade": r.get("active_trade"),
                "last_closed_trade": r.get("last_closed_trade"),
                "last_check_utc": r.get("last_check_utc"),
                "last_error": r.get("last_error"),
            }
        except Exception as exc:
            return {"enabled": bool(getattr(self.s, "range_enabled", True)), "error": str(exc)}
