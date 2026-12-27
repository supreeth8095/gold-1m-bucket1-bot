"""Persistent bot state (JSON file) + in-memory copy.

Render Free has an ephemeral disk: the file survives restarts of the same instance only while the
instance lives, and is wiped on redeploy. A missing/corrupt file simply starts from a clean state.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading

log = logging.getLogger("bucket1.state")

STATE_VERSION = 1


def empty_state() -> dict:
    return {
        "version": STATE_VERSION,
        "last_c2_open_ms": None,     # last closed 1M bar (c2) already evaluated -> duplicate guard
        "last_alert": {},            # "SIDE|level_hour_ms" -> c2 close ms of last base signal (cooldown)
        "active_trade": None,
        "last_scan": None,
        "last_signal": None,
        "last_closed_trade": None,
        "recent_signals": [],
    }


class StateStore:
    def __init__(self, path: str):
        self.path = path
        self.lock = threading.Lock()
        self.state = self._load()

    def _load(self) -> dict:
        st = empty_state()
        try:
            if os.path.exists(self.path):
                with open(self.path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict) and data.get("version") == STATE_VERSION:
                    st.update(data)
                    log.info("Loaded state from %s", self.path)
                else:
                    log.warning("State file %s has unknown format; starting clean", self.path)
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
            # e.g. read-only filesystem: keep running with in-memory state
            log.warning("Could not save state file %s (%s); continuing in memory", self.path, exc)

    def reset_trade(self) -> dict | None:
        old = self.state.get("active_trade")
        self.state["active_trade"] = None
        self.save()
        return old
