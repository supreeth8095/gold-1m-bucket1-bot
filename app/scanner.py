"""One scan cycle (v2): manage the open trade (trailing SL, 24h exit), evaluate new closed 1M bars,
alert on v2 signals with 1% dynamic lot sizing, update the paper balance on close."""
from __future__ import annotations

import logging
import math
import time
from datetime import datetime, timezone

from . import notifier as nt
from .config import Settings
from .strategy import (MIN_MS, MarketContext, advance_trade, evaluate_c2, iso, new_trade_state, profit_r,
                       size_position)

log = logging.getLogger("wicksniper.scan")

COOLDOWN_KEEP_MS = 3 * 24 * 60 * MIN_MS


def now_ms() -> int:
    return int(time.time() * 1000)


class Scanner:
    def __init__(self, settings: Settings, store, client, notifier):
        self.s = settings
        self.store = store
        self.client = client
        self.notifier = notifier
        self.params = settings.params()

    # ------------------------------------------------------------------ helpers
    def sizing(self, risk_pts: float) -> dict:
        bal = float(self.store.state.get("balance", self.s.account_balance))
        return size_position(bal, risk_pts, self.s.risk_pct, self.s.min_lot_size, self.s.lot_step)

    def account_summary(self) -> dict:
        st = self.store.state
        return {
            "balance": round(float(st.get("balance", self.s.account_balance)), 2),
            "peak_balance": round(float(st.get("peak_balance", self.s.account_balance)), 2),
            "closed_trades_count": int(st.get("closed_trades_count", 0)),
            "total_pnl_usd": round(float(st.get("total_pnl_usd", 0.0)), 2),
            "risk_pct": self.s.risk_pct,
        }

    def _close_trade(self, trade: dict, ex: dict, events: list) -> None:
        st = self.store.state
        gross_pts = (trade["entry"] - ex["exit_price"]) if trade["side"] == "SHORT" else (ex["exit_price"] - trade["entry"])
        oz = float(trade.get("oz", 1.0))
        net_pnl = round((gross_pts - self.s.spread_usd) * oz, 2)
        net_r = (gross_pts - self.s.spread_usd) / trade["risk"] if trade["risk"] else 0.0
        bal_before = float(st.get("balance", self.s.account_balance))
        bal_after = round(bal_before + net_pnl, 2)
        st["balance"] = bal_after
        st["peak_balance"] = round(max(float(st.get("peak_balance", bal_before)), bal_after), 2)
        st["closed_trades_count"] = int(st.get("closed_trades_count", 0)) + 1
        st["total_pnl_usd"] = round(float(st.get("total_pnl_usd", 0.0)) + net_pnl, 2)
        closed = dict(trade)
        closed.update(ex)
        closed.update(exit_bar_utc=iso(ex["exit_bar_ms"]), gross_pts=round(gross_pts, 3),
                      gross_r=round(profit_r(trade["side"], trade["entry"], ex["exit_price"], trade["risk"]), 3),
                      net_r=round(net_r, 3), net_pnl_usd=net_pnl, balance_before=round(bal_before, 2),
                      balance_after=bal_after)
        st["active_trade"] = None
        st["last_closed_trade"] = closed
        ev = {"event": "trade_closed", "side": trade["side"], "result": ex["result"],
              "exit_price": ex["exit_price"], "exit_bar_utc": iso(ex["exit_bar_ms"]),
              "net_r": round(net_r, 2), "net_pnl_usd": net_pnl, "balance": bal_after}
        if self.s.notify_on_close:
            title, body, headers = nt.close_message(trade, closed)
            ev["notification"] = self.notifier.send(title, body, headers)
        events.append(ev)
        log.info("Active trade closed: %s %s pnl %.2f", trade["side"], ex["result"], net_pnl)

    def _manage_active(self, m1: list[dict], events: list) -> None:
        st = self.store.state
        trade = st.get("active_trade")
        if not trade:
            return
        was_active = bool(trade.get("trail_active"))
        ex = advance_trade(trade, m1, None, self.s.trail_trigger_r, self.s.trail_dist_r)
        if ex is not None:
            self._close_trade(trade, ex, events)
            return
        if not trade.get("trail_active"):
            return
        risk = trade["risk"]
        last_notified = trade.get("last_notified_sl")
        notify = False
        if not was_active or last_notified is None:
            notify = True  # trail just turned on
        else:
            improved = (last_notified - trade["current_sl"]) if trade["side"] == "SHORT" else (trade["current_sl"] - last_notified)
            notify = improved >= self.s.trail_notify_step_r * risk - 1e-9
        if notify:
            trade["last_notified_sl"] = trade["current_sl"]
            ev = {"event": "trail_sl_moved" if was_active else "trail_activated", "side": trade["side"],
                  "current_sl": round(trade["current_sl"], 3), "best_price": round(trade["best_price"], 3)}
            if self.s.notify_on_trail:
                title, body, headers = nt.trail_message(trade)
                ev["notification"] = self.notifier.send(title, body, headers)
            events.append(ev)

    # ------------------------------------------------------------------ main
    def scan(self, now: int | None = None, force: bool = False) -> dict:
        now = now_ms() if now is None else now
        with self.store.lock:
            gate = self._gate(now, force)
            if gate is not None:
                return gate
            try:
                return self._scan(now)
            finally:
                # Remember when this real scan finished (also after a data error, so a broken
                # feed is not retried every minute and cannot burn Twelve Data credits).
                self.store.state["last_scan_epoch"] = now / 1000.0
                self.store.save()

    # ------------------------------------------------------------------ credit-saving gates
    def _quiet_reason(self, now: int) -> str | None:
        """'weekend' / 'asia_session' when no new v2 signal can happen, else None."""
        dt = datetime.fromtimestamp(now / 1000, tz=timezone.utc)
        if dt.weekday() >= 5:
            return "weekend"
        if dt.hour in self.s.skip_utc_hours:
            return "asia_session"
        return None

    def _gate(self, now: int, force: bool) -> dict | None:
        """Twelve Data only: skip (0 credits) on weekends/Asia when flat, and throttle scans."""
        if self.s.data_provider != "twelvedata":
            return None
        st = self.store.state
        has_trade = bool(st.get("active_trade"))
        quiet = self._quiet_reason(now)
        base = {
            "version": "v2",
            "now_utc": iso(now),
            "now_ist": nt.ist_str(now),
            "data_provider": self.s.data_provider,
            "symbol": self.s.symbol,
            "active_trade": st.get("active_trade"),
        }
        if quiet and not has_trade:
            return dict(base, status="skipped", reason=quiet, api_calls_made=0,
                        note="No open trade and no new signals possible now (%s); "
                             "Twelve Data was not called, so no API credits were used." % quiet)
        interval = float(self.s.min_scan_interval_seconds)
        if quiet and has_trade:
            interval = max(interval, float(self.s.open_trade_monitor_interval_seconds))
        last = st.get("last_scan_epoch")
        if not force and interval > 0 and last is not None:
            elapsed = now / 1000.0 - float(last)
            if 0 <= elapsed < interval:
                return dict(base, status="throttled", next_scan_in_sec=int(math.ceil(interval - elapsed)),
                            min_scan_interval_seconds=interval, api_calls_made=0,
                            note="Scan came sooner than MIN_SCAN_INTERVAL_SECONDS after the previous scan; "
                                 "skipped to save Twelve Data credits. Add ?force=1 to scan anyway.")
        return None

    def _scan(self, now: int) -> dict:
        st = self.store.state
        data = self.client.fetch_all(now)
        m1, h1, h4, d1 = data["m1"], data["h1"], data["h4"], data["d1"]
        ctx = MarketContext(m1, h1, h4, d1)
        events: list = []

        latest = m1[-1]
        latest_close_ms = latest["t"] + MIN_MS
        daily = ctx.latest_daily_trend(now)
        st["daily_trend"] = daily
        price = latest["c"]
        summary: dict = {
            "status": "ok",
            "version": "v2",
            "now_utc": iso(now),
            "now_ist": nt.ist_str(now),
            "data_source": data.get("source"),
            "data_provider": self.s.data_provider,
            "symbol": self.s.symbol,
            "candles": {"m1_closed": len(m1), "h1_closed": len(h1), "h4_closed": len(h4),
                        "d1_closed": len(d1), "d1_weekday_closed": len(ctx.d1)},
            "latest_closed_1m_utc": iso(latest["t"]),
            "price": price,
            "dry_run": self.s.dry_run,
        }
        summary.update(daily)
        allowed = {"BULLISH": "LONG only", "BEARISH": "SHORT only"}.get(daily["daily_trend"], "none")
        summary["daily_allows"] = allowed
        summary["account"] = self.account_summary()
        summary["skip_utc_hours"] = sorted(self.s.skip_utc_hours)
        summary["asia_skip_active_now"] = (latest_close_ms // 3_600_000) % 24 in self.s.skip_utc_hours
        summary["data_lag_minutes"] = round((now - latest_close_ms) / MIN_MS, 1)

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
            # still manage the open trade on the newest bar (idempotent: bars already checked are skipped)
            self._manage_active(m1, events)
        elif len(todo) > 1:
            summary["catchup_bars"] = len(todo)

        evaluations = []
        signal_fired = False
        for k in todo:
            c2 = m1[k]
            # 1) manage the open trade using bars closed up to and including this c2
            trade = st.get("active_trade")
            if trade:
                was_active = bool(trade.get("trail_active"))
                ex = advance_trade(trade, m1[: k + 1], None, self.s.trail_trigger_r, self.s.trail_dist_r)
                if ex is not None:
                    self._close_trade(trade, ex, events)
                else:
                    self._trail_notify(trade, was_active, events)

            ev = evaluate_c2(ctx, k, st["last_alert"], self.s.skip_dates, self.params)
            st["last_c2_open_ms"] = c2["t"]
            evaluations.append(ev)
            if ev["status"] == "invalid_sl_side":
                continue
            if ev["status"] != "base_signal":
                continue

            # base signal -> cooldown consumed (even if v2 filters reject it), as in the backtest
            st["last_alert"][ev["cooldown_key"]] = ev["signal_time_ms"]
            if not ev.get("v2"):
                events.append({"event": "base_signal_rejected_by_v2", "side": ev["side"],
                               "c2_open_utc": ev["c2_open_utc"], "reason": ev.get("reject_reason")})
                continue
            if st.get("active_trade"):
                events.append({"event": "v2_skipped_trade_already_open", "side": ev["side"],
                               "c2_open_utc": ev["c2_open_utc"]})
                continue

            bal = float(st.get("balance", self.s.account_balance))
            sz = self.sizing(ev["risk"])
            trade = new_trade_state(ev["side"], ev["entry"], ev["initial_sl"], c2["t"] + MIN_MS)
            trade.update(
                level=ev["level"],
                level_hour_utc=ev["level_hour_utc"],
                c2_open_ms=c2["t"],
                opened_at_ms=ev["signal_time_ms"],
                opened_at_utc=iso(ev["signal_time_ms"]),
                expires_at_ms=ev["signal_time_ms"] + 24 * 60 * MIN_MS,
                expires_at_utc=iso(ev["signal_time_ms"] + 24 * 60 * MIN_MS),
                lot_size=sz["lot_size"],
                oz=sz["oz"],
                actual_risk_usd=sz["actual_risk_usd"],
                risk_budget_usd=sz["risk_budget_usd"],
                balance_at_entry=round(bal, 2),
                daily_trend=ev.get("daily_trend"),
                last_notified_sl=None,
            )
            st["active_trade"] = trade
            age_min = (now - ev["signal_time_ms"]) / MIN_MS
            rec = {"side": ev["side"], "entry": ev["entry"], "initial_sl": round(ev["initial_sl"], 3),
                   "risk": round(ev["risk"], 2), "lot_size": sz["lot_size"], "level": ev["level"],
                   "daily_trend": ev.get("daily_trend"), "signal_utc": iso(ev["signal_time_ms"])}
            if age_min > self.s.stale_alert_minutes:
                rec["alert"] = "suppressed_stale_catchup"
                events.append({"event": "v2_signal_stale_not_pushed", **rec})
            else:
                msg = dict(ev, lot_size=sz["lot_size"], actual_risk_usd=sz["actual_risk_usd"],
                           risk_pct=self.s.risk_pct, balance=bal, trail_trigger_r=self.s.trail_trigger_r)
                title, body, headers = nt.signal_message(msg)
                sent = self.notifier.send(title, body, headers)
                rec["alert"] = sent
                signal_fired = True
                events.append({"event": "v2_signal", **rec})
            st["last_signal"] = rec
            st["recent_signals"] = (st.get("recent_signals") or [])[-19:] + [rec]

        cutoff = now - COOLDOWN_KEEP_MS
        st["last_alert"] = {k: v for k, v in st["last_alert"].items() if v >= cutoff}

        last_ev = evaluations[-1] if evaluations else None
        if last_ev is not None:
            summary["latest_evaluation"] = {k: v for k, v in last_ev.items() if k not in ("c1", "c2")}
        summary["signal_fired"] = signal_fired
        summary["events"] = events
        summary["active_trade"] = st.get("active_trade")
        summary["evaluated_bars"] = len(todo)
        summary["account"] = self.account_summary()

        st["last_scan"] = {k: summary[k] for k in ("status", "now_utc", "now_ist", "latest_closed_1m_utc",
                                                    "daily_trend", "signal_fired")}
        self.store.save()
        return summary

    def _trail_notify(self, trade: dict, was_active: bool, events: list) -> None:
        if not trade.get("trail_active"):
            return
        risk = trade["risk"]
        last_notified = trade.get("last_notified_sl")
        if not was_active or last_notified is None:
            notify = True
        else:
            improved = (last_notified - trade["current_sl"]) if trade["side"] == "SHORT" \
                else (trade["current_sl"] - last_notified)
            notify = improved >= self.s.trail_notify_step_r * risk - 1e-9
        if not notify:
            return
        trade["last_notified_sl"] = trade["current_sl"]
        ev = {"event": "trail_sl_moved" if was_active else "trail_activated", "side": trade["side"],
              "current_sl": round(trade["current_sl"], 3), "best_price": round(trade["best_price"], 3)}
        if self.s.notify_on_trail:
            title, body, headers = nt.trail_message(trade)
            ev["notification"] = self.notifier.send(title, body, headers)
        events.append(ev)
