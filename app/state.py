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

log = logging.getLogger("wicksniper.state")

STATE_VERSION = 2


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
        "api_usage": {},             # {"date": "YYYY-MM-DD" (UTC), "calls": n} Twelve Data credit counter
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
                if isinstance(data, dict) and data.get("version") == STATE_VERSION:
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
