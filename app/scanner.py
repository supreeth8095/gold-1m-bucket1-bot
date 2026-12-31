"""One scan cycle (v3): manage the open trade (4H-ATR trail, dead trade, 72h exit), evaluate new closed 1M bars,
alert on v2 signals with 1% dynamic lot sizing, update the paper balance on close."""
from __future__ import annotations

import logging
import math
import time
from datetime import datetime, timezone

from . import alerts as al
from . import notifier as nt
from .config import Settings
from .strategy import (MIN_MS, MarketContext, advance_trade, evaluate_c2, iso, max_hold_estimate_ms,
                       new_trade_state, profit_r, size_position)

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
        self.alarm = None  # set by main.create_app (Got it alarm)
        self.last_fetched_data = None  # latest fetch_all payload for additive modules (0 extra credits)
        self.params = settings.params()

    # ------------------------------------------------------------------ helpers
    def dd_throttle_active(self) -> bool:
        if not self.s.dd_throttle:
            return False
        st = self.store.state
        bal = float(st.get("balance", self.s.account_balance))
        peak = float(st.get("peak_balance", bal) or 0.0)
        return peak > 0 and (peak - bal) / peak >= self.s.dd_throttle_pct - 1e-12

    def sizing(self, risk_pts: float) -> dict:
        bal = float(self.store.state.get("balance", self.s.account_balance))
        pct = self.s.risk_pct * (self.s.dd_throttle_mult if self.dd_throttle_active() else 1.0)
        out = size_position(bal, risk_pts, pct, self.s.min_lot_size, self.s.lot_step)
        out["dd_throttle_active"] = self.dd_throttle_active()
        return out

    # ------------------------------------------------------------------ v3 circuit breakers (-2R day, -5R week)
    def _r_caps(self, when_ms: int) -> dict:
        d_r, w_r = self.store.r_sums(when_ms)
        day_hit = self.s.max_daily_loss_r > 0 and d_r <= -abs(self.s.max_daily_loss_r) + 1e-9
        week_hit = self.s.max_weekly_loss_r > 0 and w_r <= -abs(self.s.max_weekly_loss_r) + 1e-9
        return {"daily_r": round(d_r, 3), "weekly_r": round(w_r, 3),
                "daily_r_cap_hit": day_hit, "weekly_r_cap_hit": week_hit}

    def _entries_paused(self, when_ms: int) -> str | None:
        dt = datetime.fromtimestamp(when_ms / 1000, tz=timezone.utc)
        if self._daily_cap_hit(dt):
            return "daily_loss_cap"
        caps = self._r_caps(when_ms)
        if caps["daily_r_cap_hit"]:
            return "daily_r_cap"
        if caps["weekly_r_cap_hit"]:
            return "weekly_r_cap"
        return None

    def _pause_note(self, close_ms: int) -> str | None:
        dt = datetime.fromtimestamp(close_ms / 1000, tz=timezone.utc)
        if self._daily_cap_hit(dt):
            return "Paused till 00:00 UTC (%d losses)" % self.store.get_daily_losses(dt)
        caps = self._r_caps(close_ms)
        if caps["daily_r_cap_hit"]:
            return "Paused till 00:00 UTC (−%gR day)" % self.s.max_daily_loss_r
        if caps["weekly_r_cap_hit"]:
            return "Paused till Mon 00:00 UTC (−%gR week)" % self.s.max_weekly_loss_r
        return None

    def _send(self, text: str, priority: str = "urgent", alarm_kind: str | None = None,
              trade: dict | None = None) -> dict:
        if alarm_kind and self.alarm is not None:
            try:
                return self.alarm.send_actionable(text, priority, alarm_kind, trade)
            except Exception:
                log.exception("Alarm send failed; sending the normal alert")
        if hasattr(self.notifier, "send_alert"):
            return self.notifier.send_alert(text, priority=priority)
        return self.notifier.send(al.heading(text), al.plain(text), {"Priority": priority})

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
        # Match the backtest: the loss belongs to the UTC day of the exit bar's close.
        close_ms = ex["exit_bar_ms"] + MIN_MS
        close_time = datetime.fromtimestamp(close_ms / 1000, tz=timezone.utc)
        self.store.record_closed_result(close_ms, net_r)
        if net_r < 0:
            self.store.record_closed_trade_outcome(close_time, net_r)
        self.store.save()
        ev = {"event": "trade_closed", "side": trade["side"], "result": ex["result"],
              "exit_price": ex["exit_price"], "exit_bar_utc": iso(ex["exit_bar_ms"]),
              "net_r": round(net_r, 2), "net_pnl_usd": net_pnl, "balance": bal_after}
        if self.alarm is not None:
            self.alarm.trade_closed(trade)  # the trade is over: stop its unacknowledged reminders
        if self.s.notify_on_close and not trade.get("suppress_alerts"):
            text = al.close_message(trade, closed, self._pause_note(close_ms))
            # 72h / dead-trade exits ask the user to act -> urgent; normal SL/trail closes -> high
            kind = {"TIME": "close_time", "DEAD": "close_dead"}.get(ex["result"])
            ev["notification"] = self._send(text, "urgent" if kind else "high", kind, trade)
        events.append(ev)
        log.info("Active trade closed: %s %s pnl %.2f", trade["side"], ex["result"], net_pnl)

    def _advance(self, trade: dict, m1: list[dict], ctx) -> dict | None:
        atr_fn = ctx.atr4h_at if ctx is not None else None
        return advance_trade(trade, m1, None, self.s.trail_trigger_r, self.s.trail_dist_r, atr4h_fn=atr_fn,
                             atr_mult=self.s.atr_trail_mult, hold_bars=self.s.hold_bars,
                             dead_bars=self.s.dead_trade_bars, dead_mfe_r=self.s.dead_trade_mfe_r)

    def _manage_active(self, m1: list[dict], events: list, ctx=None) -> None:
        st = self.store.state
        trade = st.get("active_trade")
        if not trade:
            return
        was_active = bool(trade.get("trail_active"))
        ex = self._advance(trade, m1, ctx)
        if ex is not None:
            self._close_trade(trade, ex, events)
            return
        self._trail_notify(trade, was_active, events)

    # ------------------------------------------------------------------ main
    def scan(self, now: int | None = None, force: bool = False) -> dict:
        now = now_ms() if now is None else now
        self.last_fetched_data = None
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

    # ------------------------------------------------------------------ daily loss cap
    def _daily_cap_hit(self, when) -> bool:
        cap = self.s.max_daily_losses
        return cap > 0 and self.store.get_daily_losses(when) >= cap

    # ------------------------------------------------------------------ credit-saving gates
    def _quiet_reason(self, now: int) -> str | None:
        """'weekend' / 'asia_session' when no new v2 signal can happen, else None."""
        dt = datetime.fromtimestamp(now / 1000, tz=timezone.utc)
        if dt.weekday() >= 5:
            return "weekend"
        if dt.hour in self.s.skip_utc_hours or dt.hour in (10, 11):
            return "asia_session" if dt.hour in self.s.skip_utc_hours else "utc_10_11_skip"
        return None

    def _gate(self, now: int, force: bool) -> dict | None:
        """Skip (0 credits) when the daily loss cap is hit; Twelve Data also skips weekends/Asia
        when flat and throttles scans."""
        now_utc = datetime.fromtimestamp(now / 1000, tz=timezone.utc)
        paused = self._entries_paused(now) if self.store.state.get("active_trade") is None else None
        if paused is not None and paused != "daily_loss_cap":
            caps = self._r_caps(now)
            return {
                "version": "v3", "now_utc": iso(now), "now_ist": nt.ist_str(now),
                "data_provider": self.s.data_provider, "symbol": self.s.symbol, "active_trade": None,
                "status": paused + "_reached", "api_calls_made": 0, "signal_fired": False,
                "daily_r": caps["daily_r"], "weekly_r": caps["weekly_r"],
                "note": ("Daily -%gR stop reached - no new trades until 00:00 UTC." % self.s.max_daily_loss_r)
                if paused == "daily_r_cap" else
                ("Weekly -%gR stop reached - no new trades until Monday 00:00 UTC." % self.s.max_weekly_loss_r),
            }
        if paused == "daily_loss_cap":
            losses = self.store.get_daily_losses(now_utc)
            cap = self.s.max_daily_losses
            return {
                "version": "v3",
                "now_utc": iso(now),
                "now_ist": nt.ist_str(now),
                "data_provider": self.s.data_provider,
                "symbol": self.s.symbol,
                "active_trade": None,
                "status": "daily_loss_cap_reached",
                "daily_losses_today": losses,
                "max_daily_losses": cap,
                "daily_loss_cap_hit": True,
                "api_calls_made": 0,
                "signal_fired": False,
                "note": "Daily loss cap reached (%d/%d losses closed today) — paused until 00:00 UTC." % (losses, cap),
            }
        if self.s.data_provider != "twelvedata":
            return None
        st = self.store.state
        has_trade = bool(st.get("active_trade"))
        quiet = self._quiet_reason(now)
        base = {
            "version": "v3",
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
        self.last_fetched_data = data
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
            "version": "v3",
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
            self._manage_active(m1, events, ctx)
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
                ex = advance_trade(trade, m1[: k + 1], None, self.s.trail_trigger_r, self.s.trail_dist_r,
                                   atr4h_fn=ctx.atr4h_at, atr_mult=self.s.atr_trail_mult,
                                   hold_bars=self.s.hold_bars, dead_bars=self.s.dead_trade_bars,
                                   dead_mfe_r=self.s.dead_trade_mfe_r)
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
            if not ev.get("v3", ev.get("v2")):
                events.append({"event": "base_signal_rejected_by_v3", "side": ev["side"],
                               "c2_open_utc": ev["c2_open_utc"], "reason": ev.get("reject_reason")})
                continue
            if st.get("active_trade"):
                events.append({"event": "v2_skipped_trade_already_open", "side": ev["side"],
                               "c2_open_utc": ev["c2_open_utc"]})
                continue

            # Checked on every entry, including the same bar/scan in which the latest loss closed.
            signal_time = ev["signal_time_ms"]
            if self._daily_cap_hit(signal_time) or self._daily_cap_hit(now):
                when = now if self._daily_cap_hit(now) else signal_time
                events.append({"event": "v2_skipped_daily_loss_cap", "side": ev["side"],
                               "c2_open_utc": ev["c2_open_utc"],
                               "daily_losses_today": self.store.get_daily_losses(when),
                               "max_daily_losses": self.s.max_daily_losses})
                continue
            paused = self._entries_paused(signal_time) or self._entries_paused(now)
            if paused in ("daily_r_cap", "weekly_r_cap"):
                caps = self._r_caps(signal_time)
                events.append({"event": "v3_skipped_" + paused, "side": ev["side"],
                               "c2_open_utc": ev["c2_open_utc"], "daily_r": caps["daily_r"],
                               "weekly_r": caps["weekly_r"]})
                continue

            bal = float(st.get("balance", self.s.account_balance))
            sz = self.sizing(ev["risk"])
            trade = new_trade_state(ev["side"], ev["entry"], ev["initial_sl"], c2["t"] + MIN_MS)
            trade_no, trade_day = self.store.next_trade_number(ev["signal_time_ms"])
            trade.update(
                trade_no=trade_no,
                trade_day_ist=trade_day,
                max_hold_est_ms=max_hold_estimate_ms(ev["signal_time_ms"], self.s.hold_bars),
                level_age_h=ev.get("level_age_h"),
                dd_throttle_active=sz.get("dd_throttle_active", False),
                level=ev["level"],
                level_hour_utc=ev["level_hour_utc"],
                c2_open_ms=c2["t"],
                opened_at_ms=ev["signal_time_ms"],
                opened_at_utc=iso(ev["signal_time_ms"]),
                expires_at_ms=max_hold_estimate_ms(ev["signal_time_ms"], self.s.hold_bars),
                expires_at_utc=iso(max_hold_estimate_ms(ev["signal_time_ms"], self.s.hold_bars)),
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
            delayed_exit = False
            if (age_min > self.s.stale_alert_minutes and self.s.data_provider == "twelvedata"
                    and age_min <= self.s.twelvedata_stale_alert_minutes):
                # Only extend the alert window if the trade has not already exited.
                probe = dict(trade)
                delayed_exit = self._advance(probe, m1, ctx) is not None
                extended = not delayed_exit
            else:
                extended = False
            if age_min > self.s.stale_alert_minutes and not extended:
                rec["alert"] = "suppressed_stale_catchup"
                if delayed_exit:
                    trade["suppress_alerts"] = True
                events.append({"event": "v2_signal_stale_not_pushed", **rec})
            else:
                sent = self._send(al.new_trade_message(trade), "urgent", "new_trade", trade)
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
        summary["daily_losses_today"] = self.store.get_daily_losses(now)
        summary["max_daily_losses"] = self.s.max_daily_losses
        summary["daily_loss_cap_hit"] = self._daily_cap_hit(now)
        summary.update(self._r_caps(now))
        summary["dd_throttle_active"] = self.dd_throttle_active()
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
        last_notified = trade.get("last_notified_sl")
        if not was_active or last_notified is None:
            notify = True  # trail just turned on at +4.5R
        else:
            improved = (last_notified - trade["current_sl"]) if trade["side"] == "SHORT"                 else (trade["current_sl"] - last_notified)
            notify = improved >= self.s.trail_alert_min_points - 1e-9
        if not notify:
            return
        trade["last_notified_sl"] = trade["current_sl"]
        ev = {"event": "trail_sl_moved" if was_active else "trail_activated", "side": trade["side"],
              "current_sl": round(trade["current_sl"], 3), "best_price": round(trade["best_price"], 3)}
        if self.s.notify_on_trail and not trade.get("suppress_alerts"):
            ev["notification"] = self._send(al.move_sl_message(trade), "urgent", "move_sl", trade)
        events.append(ev)
