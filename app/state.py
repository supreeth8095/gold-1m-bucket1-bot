"""Persistent bot state (JSON file) + in-memory copy.

Render Free has an ephemeral disk: the file survives restarts of the same instance only while the
instance lives, and is wiped on redeploy. A missing/corrupt/older-version file starts from a clean
v2 state (balance = ACCOUNT_BALANCE).
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from datetime import date, datetime, timezone

log = logging.getLogger("wicksniper.state")

STATE_VERSION = 3


def utc_date_str(value) -> str:
    """UTC calendar date of a datetime, date, epoch-millisecond number or ISO string."""
    if isinstance(value, datetime):
        dt = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
        return dt.strftime("%Y-%m-%d")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
    if isinstance(value, str):
        text = value.strip()
        if len(text) == 10:
            return date.fromisoformat(text).isoformat()
        if text.endswith(" UTC"):
            text = text[:-4] + "+00:00"
        return utc_date_str(datetime.fromisoformat(text.replace("Z", "+00:00")))
    raise TypeError("Unsupported UTC time: %r" % (value,))


def empty_state(account_balance: float = 5000.0) -> dict:
    return {
        "version": STATE_VERSION,
        "last_c2_open_ms": None,     # last closed 1M bar (c2) already evaluated -> duplicate guard
        "last_alert": {},            # "SIDE|level_hour_ms" -> c2 close ms of last base signal (cooldown)
        "active_trade": None,        # open_trade
        "balance": float(account_balance),
        "peak_balance": float(account_balance),
        "closed_trades_count": 0,
        "total_pnl_usd": 0.0,
        "last_scan": None,
        "last_signal": None,
        "last_closed_trade": None,
        "recent_signals": [],
        "daily_trend": None,
        "last_scan_epoch": None,     # epoch seconds when the last real scan finished (scan throttle)
        "daily_losses_date_utc": None,  # UTC date on which the counted losing trades closed
        "daily_losses_count": 0,
        "api_usage": {},             # {"date": "YYYY-MM-DD" (UTC), "calls": n} Twelve Data credit counter
        "closed_results": [],        # v3: [{"t": exit close ms, "r": net R}] for the -2R/day and -5R/week stops
        "trade_seq": {},             # v3: {"date_ist": "DD-MM-YY", "count": n} trade numbering per IST day
    }


class StateStore:
    def __init__(self, path: str, account_balance: float = 5000.0):
        self.path = path
        self.account_balance = float(account_balance)
        self.lock = threading.RLock()  # re-entrant: the Twelve Data credit counter saves while a scan holds the lock
        self.state = self._load()

    def _load(self) -> dict:
        st = empty_state(self.account_balance)
        try:
            if os.path.exists(self.path):
                with open(self.path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict) and data.get("version") == 2:
                    # Upgrade a v2 state file in place: keep balance, open trade, cooldowns, loss count.
                    st.update(data)
                    st["version"] = STATE_VERSION
                    log.info("Upgraded v2 state from %s to v3", self.path)
                elif isinstance(data, dict) and data.get("version") == STATE_VERSION:
                    st.update(data)
                    log.info("Loaded state from %s", self.path)
                else:
                    log.warning("State file %s has unknown/old format; starting clean v2 state", self.path)
        except Exception as exc:
            log.warning("Could not read state file %s (%s); starting clean", self.path, exc)
        return st

    def save(self) -> None:
        try:
            folder = os.path.dirname(os.path.abspath(self.path))
            os.makedirs(folder, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=folder, prefix=".state-", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.state, f, indent=2, default=str)
            os.replace(tmp, self.path)
        except Exception as exc:
            log.warning("Could not save state file %s (%s); continuing in memory", self.path, exc)

    def reset_trade(self) -> dict | None:
        old = self.state.get("active_trade")
        self.state["active_trade"] = None
        self.save()
        return old

    def set_balance(self, amount: float) -> dict:
        st = self.state
        st["balance"] = round(float(amount), 2)
        st["peak_balance"] = round(max(float(st.get("peak_balance") or 0.0), float(amount)), 2)
        self.save()
        return {"balance": st["balance"], "peak_balance": st["peak_balance"]}

    # ------------------------------------------------------------------ daily loss cap (UTC close day)
    def get_daily_losses(self, now_utc) -> int:
        if self.state.get("daily_losses_date_utc") == utc_date_str(now_utc):
            return int(self.state.get("daily_losses_count") or 0)
        return 0

    def record_closed_trade_outcome(self, close_time_utc, pnl_r: float) -> int:
        """Count a losing trade on the UTC day it closed. Wins and breakeven trades do not count."""
        if pnl_r < 0:
            day = utc_date_str(close_time_utc)
            if self.state.get("daily_losses_date_utc") == day:
                self.state["daily_losses_count"] = int(self.state.get("daily_losses_count") or 0) + 1
            else:
                self.state["daily_losses_date_utc"] = day
                self.state["daily_losses_count"] = 1
            self.save()
        return self.get_daily_losses(close_time_utc)

    # ------------------------------------------------------------------ Twelve Data credit counter
    def api_calls_today(self, utc_date: str) -> int:
        usage = self.state.get("api_usage") or {}
        return int(usage.get("calls", 0)) if usage.get("date") == utc_date else 0

    def add_api_call(self, utc_date: str) -> int:
        usage = self.state.get("api_usage") or {}
        calls = int(usage.get("calls", 0)) + 1 if usage.get("date") == utc_date else 1
        self.state["api_usage"] = {"date": utc_date, "calls": calls}
        self.save()
        return calls

    # ------------------------------------------------------------------ v3: closed results (R) ledger
    def record_closed_result(self, close_ms: int, net_r: float) -> None:
        led = list(self.state.get("closed_results") or [])
        led.append({"t": int(close_ms), "r": float(net_r)})
        cutoff = int(close_ms) - 21 * 86_400_000
        self.state["closed_results"] = [x for x in led if int(x["t"]) >= cutoff][-500:]

    def r_sums(self, when_ms: int) -> tuple[float, float]:
        """(net R closed on the UTC day of when_ms, net R closed in the UTC week (Mon start) of when_ms)."""
        day = int(when_ms) // 86_400_000
        wk = (day + 3) // 7
        d_r = w_r = 0.0
        for x in self.state.get("closed_results") or []:
            xd = int(x["t"]) // 86_400_000
            if xd == day:
                d_r += float(x["r"])
            if (xd + 3) // 7 == wk:
                w_r += float(x["r"])
        return d_r, w_r

    # ------------------------------------------------------------------ v3: trade numbering per IST day
    def next_trade_number(self, opened_ms: int) -> tuple[int, str]:
        from datetime import timedelta
        ist = timezone(timedelta(hours=5, minutes=30))
        d = datetime.fromtimestamp(opened_ms / 1000, tz=ist).strftime("%d-%m-%y")
        seq = self.state.get("trade_seq") or {}
        n = int(seq.get("count", 0)) + 1 if seq.get("date_ist") == d else 1
        self.state["trade_seq"] = {"date_ist": d, "count": n}
        return n, d
