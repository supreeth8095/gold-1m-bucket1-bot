"""One scan cycle: manage the open trade, evaluate new closed 1M bars, alert on Bucket 1."""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone

from . import notifier as nt
from .config import Settings
from .strategy import MIN_MS, MarketContext, check_trade_exit, ema, iso

log = logging.getLogger("bucket1.scan")

COOLDOWN_KEEP_MS = 3 * 24 * 60 * MIN_MS


def now_ms() -> int:
    return int(time.time() * 1000)


def ist_now(ms: int) -> str:
    return nt.ist_str(ms)


class Scanner:
    def __init__(self, settings: Settings, store, client, notifier):
        self.s = settings
        self.store = store
        self.client = client
        self.notifier = notifier

    # ------------------------------------------------------------------ helpers
    def _trend_now(self, h4: list[dict]) -> dict:
        closes = [b["c"] for b in h4]
        e20 = ema(closes, 20)[-1]
        e50 = ema(closes, 50)[-1]
        trend = "UP" if e20 > e50 else ("DOWN" if e20 < e50 else "FLAT")
        allowed = {"UP": "LONG only", "DOWN": "SHORT only", "FLAT": "none"}[trend]
        return {"trend_4h": trend, "allowed": allowed, "ema20": round(e20, 3), "ema50": round(e50, 3),
                "last_closed_4h_utc": iso(h4[-1]["t"]), "bars": len(h4)}

    def _manage_active(self, m1: list[dict], events: list) -> None:
        st = self.store.state
        trade = st.get("active_trade")
        if not trade:
            return
        ex = check_trade_exit(trade, m1)
        if ex is None:
            return
        closed = dict(trade)
        closed.update(ex)
        closed["exit_bar_utc"] = iso(ex["exit_bar_ms"])
        st["active_trade"] = None
        st["last_closed_trade"] = closed
        ev = {"event": "trade_closed", "side": trade["side"], "result": ex["result"],
              "exit_price": ex["exit_price"], "exit_bar_utc": iso(ex["exit_bar_ms"])}
        if self.s.notify_on_close:
            title, body, headers = nt.close_message(trade, ex)
            ev["notification"] = self.notifier.send(title, body, headers)
        events.append(ev)
        log.info("Active trade closed: %s %s", trade["side"], ex["result"])

    # ------------------------------------------------------------------ main
    def scan(self, now: int | None = None) -> dict:
        now = now_ms() if now is None else now
        with self.store.lock:
            return self._scan(now)

    def _scan(self, now: int) -> dict:
        st = self.store.state
        data = self.client.fetch_all(now)
        m1, h1, h4 = data["m1"], data["h1"], data["h4"]
        ctx = MarketContext(m1, h1, h4)
        events: list = []

        latest = m1[-1]
        latest_close_ms = latest["t"] + MIN_MS
        summary: dict = {
            "status": "ok",
            "now_utc": iso(now),
            "now_ist": ist_now(now),
            "data_source": data.get("source"),
            "candles": {"m1_closed": len(m1), "h1_closed": len(h1), "h4_closed": len(h4)},
            "latest_closed_1m_utc": iso(latest["t"]),
            "dry_run": self.s.dry_run,
        }
        summary.update(self._trend_now(h4))

        # Data freshness: the newest closed 1M bar should have closed within the last ~2 minutes.
        lag_min = (now - latest_close_ms) / MIN_MS
        summary["data_lag_minutes"] = round(lag_min, 1)

        # Which c2 bars are new?
        last_done = st.get("last_c2_open_ms")
        if last_done is None:
            todo = [len(m1) - 1]  # fresh start: only the newest closed bar, never old history
        else:
            todo = [k for k in range(1, len(m1)) if m1[k]["t"] > last_done]
            if len(todo) > self.s.catchup_max_minutes:
                summary["catchup_truncated"] = len(todo) - self.s.catchup_max_minutes
                todo = todo[-self.s.catchup_max_minutes:]
        if not todo:
            summary["status"] = "already_scanned_this_minute"
        elif len(todo) > 1:
            summary["catchup_bars"] = len(todo)

        evaluations = []
        signal_fired = False
        for k in todo:
            c2 = m1[k]
            # 1) manage the open trade using bars closed up to and including this c2
            self._manage_active(m1[: k + 1], events)

            from .strategy import evaluate_c2
            ev = evaluate_c2(ctx, k, st["last_alert"], self.s.skip_dates)
            st["last_c2_open_ms"] = c2["t"]
            evaluations.append(ev)
            if ev["status"] != "base_signal":
                continue

            # base signal -> cooldown consumed (even if Bucket 1 filters reject it), as in the backtest
            st["last_alert"][ev["cooldown_key"]] = ev["signal_time_ms"]
            if not ev.get("bucket1"):
                events.append({"event": "base_signal_rejected_by_bucket1", "side": ev["side"],
                               "c2_open_utc": ev["c2_open_utc"], "reason": ev.get("reject_reason")})
                continue
            if st.get("active_trade"):
                events.append({"event": "bucket1_skipped_trade_already_open", "side": ev["side"],
                               "c2_open_utc": ev["c2_open_utc"]})
                continue

            trade = {
                "side": ev["side"],
                "entry": ev["entry"],
                "sl": ev["sl"],
                "tp": ev["tp"],
                "risk": ev["risk"],
                "level": ev["level"],
                "level_hour_utc": ev["level_hour_utc"],
                "c2_open_ms": c2["t"],
                "entry_bar_ms": c2["t"] + MIN_MS,
                "opened_at_ms": ev["signal_time_ms"],
                "opened_at_utc": iso(ev["signal_time_ms"]),
                "expires_at_ms": ev["signal_time_ms"] + 24 * 60 * MIN_MS,
                "expires_at_utc": iso(ev["signal_time_ms"] + 24 * 60 * MIN_MS),
            }
            st["active_trade"] = trade
            age_min = (now - ev["signal_time_ms"]) / MIN_MS
            rec = {"side": ev["side"], "entry": ev["entry"], "sl": ev["sl"], "tp": ev["tp"],
                   "risk": round(ev["risk"], 2), "level": ev["level"], "signal_utc": iso(ev["signal_time_ms"])}
            if age_min > self.s.stale_alert_minutes:
                # caught-up old signal: track it (so 1-trade-at-a-time stays correct) but do not push
                rec["alert"] = "suppressed_stale_catchup"
                events.append({"event": "bucket1_signal_stale_not_pushed", **rec})
            else:
                title, body, headers = nt.signal_message(ev)
                sent = self.notifier.send(title, body, headers)
                rec["alert"] = sent
                signal_fired = True
                events.append({"event": "bucket1_signal", **rec})
            st["last_signal"] = rec
            st["recent_signals"] = (st.get("recent_signals") or [])[-19:] + [rec]

        # prune old cooldown entries
        cutoff = now - COOLDOWN_KEEP_MS
        st["last_alert"] = {k: v for k, v in st["last_alert"].items() if v >= cutoff}

        last_ev = evaluations[-1] if evaluations else None
        if last_ev is not None:
            summary["latest_evaluation"] = {k: v for k, v in last_ev.items() if k not in ("c1", "c2")}
            summary["prev_1h_ok"] = bool(last_ev.get("prev1h_color_match") and last_ev.get("wick_ok")) \
                if "prev1h_color_match" in last_ev else None
        summary["signal_fired"] = signal_fired
        summary["events"] = events
        summary["active_trade"] = st.get("active_trade")
        summary["evaluated_bars"] = len(todo)

        st["last_scan"] = {k: summary[k] for k in ("status", "now_utc", "now_ist", "latest_closed_1m_utc",
                                                    "trend_4h", "signal_fired")}
        self.store.save()
        return summary
