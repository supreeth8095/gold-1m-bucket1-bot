"""Telegram "Got it" alarm (repeat until acknowledged).

Actionable alerts (new BUY/SELL, MOVE SL, 72H LIMIT close, DEAD TRADE close) are sent to Telegram with an
inline "\u2705 Got it" button. Until the button is tapped, every /scan call (also throttled / skipped / paused
scans, which cost no Twelve Data credits) checks Telegram for the tap and, if the alert is still
unacknowledged, re-sends it as a reminder at most every ALARM_REPEAT_SECONDS, for at most
ALARM_MAX_MINUTES. Each reminder deletes the previous reminder copy; the first message stays.

Only ONE alarm is active at a time: a newer actionable alert supersedes the older one, and when a trade
closes its alarm stops (a 72h / dead-trade close then starts its own alarm).

The alarm state lives in the normal state file. Telegram errors are logged and never break scanning.
"""
from __future__ import annotations

import logging
import time
import uuid

from . import alerts as al

log = logging.getLogger("wicksniper.alarm")

CALLBACK_PREFIX = "gotit:"


def now_ms() -> int:
    return int(time.time() * 1000)


def reminder_text(text: str, n: int) -> str:
    """Same approved message with 'bell Reminder N' added in front of the heading line."""
    lines = text.split("\n")
    for i, ln in enumerate(lines):
        if ln.strip() and ln.strip() != al.LINE:
            lines[i] = "\U0001F514 Reminder %d \u00b7 %s" % (n, ln)
            break
    return "\n".join(lines)


def acknowledged_text(text: str, ack_ms: int) -> str:
    """Append the acknowledged line (before the closing dashed line, if the message has one)."""
    line = "\u2705 Acknowledged <b>%s IST</b>" % al.ist_dt(ack_ms).strftime("%H:%M")
    lines = text.split("\n")
    if lines and lines[-1].strip() == al.LINE:
        lines.insert(len(lines) - 1, line)
    else:
        lines.append(line)
    return "\n".join(lines)


def trade_key(trade: dict | None) -> str | None:
    if not trade:
        return None
    prefix = (trade.get("strategy") + "|") if trade.get("strategy") else ""
    return "%s%s|%s|%s" % (prefix, trade.get("trade_no"), trade.get("trade_day_ist"),
                           trade.get("opened_at_ms") or trade.get("entry_bar_ms"))


class AlarmManager:
    def __init__(self, settings, store, notifier):
        self.s = settings
        self.store = store
        self.notifier = notifier

    # ------------------------------------------------------------------ helpers
    @property
    def telegram(self):
        return getattr(self.notifier, "telegram", None)

    def enabled(self) -> bool:
        tg = self.telegram
        if not (getattr(self.s, "alarm_enabled", True) and tg is not None and tg.configured):
            return False
        if getattr(self.notifier, "dry_run", False):
            return False
        if hasattr(self.notifier, "active_channels") and "telegram" not in self.notifier.active_channels():
            return False
        return True

    def _alarm(self) -> dict | None:
        a = self.store.state.get("alarm")
        return a if isinstance(a, dict) and a.get("alert_id") else None

    def _active(self) -> dict | None:
        a = self._alarm()
        return a if a is not None and a.get("status") == "active" else None

    def _save(self) -> None:
        self.store.save()

    def _tg(self, method: str, *args, **kwargs) -> dict:
        tg = self.telegram
        if tg is None:
            return {"ok": False, "error": "telegram not configured"}
        try:
            return getattr(tg, method)(*args, **kwargs)
        except Exception as exc:
            log.warning("Telegram %s failed: %s", method, exc)
            return {"ok": False, "error": str(exc)}

    def _delete(self, message_id) -> None:
        if message_id:
            res = self._tg("delete_message", message_id)
            if not res.get("ok"):
                log.info("Could not delete Telegram message %s: %s", message_id, res.get("error"))

    def _remove_button(self, message_id) -> None:
        if message_id:
            self._tg("edit_reply_markup", message_id, None)

    def keyboard(self, alert_id: str) -> dict:
        return {"inline_keyboard": [[{"text": "\u2705 Got it", "callback_data": CALLBACK_PREFIX + alert_id}]]}

    # ------------------------------------------------------------------ sending actionable alerts
    def send_actionable(self, text: str, priority: str, kind: str, trade: dict | None,
                        telegram_only: bool = False) -> dict:
        """Send an actionable alert: Telegram with the Got it button (starts the alarm), ntfy once as before."""
        router = hasattr(self.notifier, "send_alert")
        if not self.enabled():
            if router:
                return self.notifier.send_alert(text, priority=priority)
            return self.notifier.send(al.heading(text), al.plain(text), {"Priority": priority})
        with self.store.lock:
            alert_id = uuid.uuid4().hex[:10]
            if telegram_only:
                tg_res = self._tg("send_html", text, reply_markup=self.keyboard(alert_id))
                res = {"title": al.heading(text), "channels": {"telegram": tg_res}, "ok": bool(tg_res.get("ok"))}
            else:
                res = self.notifier.send_alert(text, priority=priority, telegram_markup=self.keyboard(alert_id))
            try:
                tg_res = (res.get("channels") or {}).get("telegram") or {}
                if tg_res.get("ok"):
                    self._start(alert_id, kind, trade_key(trade), text, tg_res.get("message_id"), now_ms())
                else:
                    log.warning("Actionable alert not delivered to Telegram; no alarm started")
            except Exception as exc:
                log.warning("Could not start alarm: %s", exc)
            return res

    def _start(self, alert_id: str, kind: str, tkey: str | None, text: str, message_id, t: int) -> None:
        old = self._active()
        if old is not None:
            self._finish(old, "superseded")
        self.store.state["alarm"] = {
            "alert_id": alert_id, "kind": kind, "trade_key": tkey, "text": text,
            "original_message_id": message_id, "reminder_message_id": None,
            "first_sent_ms": int(t), "last_sent_ms": int(t), "repeat_count": 0,
            "acknowledged": False, "acknowledged_ms": None, "status": "active",
        }
        self._save()

    def _finish(self, alarm: dict, status: str) -> None:
        """Stop an alarm that was not acknowledged: delete its reminder copy and remove its button."""
        self._delete(alarm.get("reminder_message_id"))
        alarm["reminder_message_id"] = None
        self._remove_button(alarm.get("original_message_id"))
        alarm["status"] = status
        alarm["ended_ms"] = now_ms()

    def trade_closed(self, trade: dict) -> None:
        """A trade closed: stop its alarm (a 72h / dead close starts a new one right after)."""
        try:
            with self.store.lock:
                a = self._active()
                if a is None or a.get("kind") == "test":
                    return
                if a.get("trade_key") in (None, trade_key(trade)):
                    self._finish(a, "trade_closed")
                    self._save()
        except Exception as exc:
            log.warning("Alarm trade-close handling failed: %s", exc)

    # ------------------------------------------------------------------ per /scan tick
    def tick(self, t: int | None = None) -> dict:
        """Called on every /scan: read Got it taps, then send a reminder if one is due. Never raises."""
        t = now_ms() if t is None else t
        out: dict = {}
        try:
            with self.store.lock:
                if self.telegram is None or not self.telegram.configured:
                    return {"status": "telegram_not_configured"}
                if not getattr(self.s, "alarm_enabled", True):
                    return {"status": "disabled"}
                if getattr(self.s, "telegram_webhook_mode", False):
                    out["acks"] = "webhook_mode"
                else:
                    out["acks"] = self._poll(t)
                out.update(self._maybe_repeat(t))
        except Exception as exc:
            log.warning("Alarm tick failed: %s", exc)
            out["error"] = str(exc)
        return out

    def _poll(self, t: int) -> dict:
        offset = self.store.state.get("tg_offset")
        res = self._tg("get_updates_filtered", offset=offset, allowed_updates=["callback_query"], timeout=0,
                       http_timeout=5.0)
        if not res.get("ok"):
            return {"ok": False, "error": res.get("error")}
        updates = (res.get("data") or {}).get("result") or []
        handled = 0
        max_id = None
        for upd in updates:
            try:
                uid = int(upd.get("update_id"))
                max_id = uid if max_id is None else max(max_id, uid)
            except Exception:
                pass
            cq = upd.get("callback_query") if isinstance(upd, dict) else None
            if cq:
                self.handle_callback(cq, t)
                handled += 1
        if max_id is not None:
            self.store.state["tg_offset"] = max_id + 1
            self._save()
        return {"ok": True, "updates": len(updates), "callbacks": handled}

    def handle_callback(self, cq: dict, t: int | None = None) -> dict:
        """Process one Telegram callback_query (from getUpdates or the webhook)."""
        t = now_ms() if t is None else t
        cq_id = cq.get("id")
        data = str(cq.get("data") or "")
        chat_id = str(((cq.get("message") or {}).get("chat") or {}).get("id", ""))
        if not data.startswith(CALLBACK_PREFIX):
            self._tg("answer_callback", cq_id, "")
            return {"status": "ignored"}
        alert_id = data[len(CALLBACK_PREFIX):]
        tg = self.telegram
        if chat_id and tg is not None and tg.chat_id and chat_id != str(tg.chat_id):
            self._tg("answer_callback", cq_id, "")
            return {"status": "wrong_chat"}
        with self.store.lock:
            a = self._alarm()
            if a is None or a.get("alert_id") != alert_id:
                self._tg("answer_callback", cq_id, "This alert is no longer active")
                return {"status": "unknown_alert"}
            if a.get("acknowledged"):
                self._tg("answer_callback", cq_id, "Already acknowledged \u2705")
                return {"status": "already_acknowledged"}
            self._tg("answer_callback", cq_id, "Got it \u2705")
            self._delete(a.get("reminder_message_id"))
            a["reminder_message_id"] = None
            orig = a.get("original_message_id")
            if orig:
                res = self._tg("edit_text", orig, acknowledged_text(a.get("text") or "", t))
                if not res.get("ok"):
                    self._remove_button(orig)
            a["acknowledged"] = True
            a["acknowledged_ms"] = int(t)
            if a.get("status") in ("active", "expired"):
                a["status"] = "acknowledged"
            self._save()
            return {"status": "acknowledged", "alert_id": alert_id}

    def _maybe_repeat(self, t: int) -> dict:
        a = self._active()
        if a is None:
            return {"alarm": "none"}
        if not self.enabled():
            return {"alarm": "disabled"}
        max_ms = float(self.s.alarm_max_minutes) * 60_000
        if t - int(a["first_sent_ms"]) >= max_ms:
            a["status"] = "expired"
            a["ended_ms"] = int(t)
            self._save()
            return {"alarm": "expired"}
        if t - int(a["last_sent_ms"]) < float(self.s.alarm_repeat_seconds) * 1000:
            return {"alarm": "waiting"}
        n = int(a.get("repeat_count") or 0) + 1
        res = self._tg("send_html", reminder_text(a["text"], n), reply_markup=self.keyboard(a["alert_id"]))
        if not res.get("ok"):
            return {"alarm": "reminder_failed", "error": res.get("error")}
        self._delete(a.get("reminder_message_id"))
        a["reminder_message_id"] = res.get("message_id")
        a["repeat_count"] = n
        a["last_sent_ms"] = int(t)
        self._save()
        return {"alarm": "reminder_sent", "reminder": n}

    # ------------------------------------------------------------------ manual controls
    def stop(self) -> dict:
        with self.store.lock:
            a = self._alarm()
            if a is None or a.get("status") not in ("active", "expired"):
                return {"status": "no_active_alarm"}
            self._finish(a, "stopped")
            self._save()
            return {"status": "stopped", "alert_id": a["alert_id"]}

    def status(self) -> dict:
        try:
            a = self._alarm()
        except Exception:
            a = None
        out = {
            "enabled": bool(getattr(self.s, "alarm_enabled", True)),
            "repeat_seconds": getattr(self.s, "alarm_repeat_seconds", 60),
            "max_minutes": getattr(self.s, "alarm_max_minutes", 30),
            "ack_mode": "webhook" if getattr(self.s, "telegram_webhook_mode", False) else "getUpdates on each /scan",
            "active": False,
            "repeats_so_far": 0,
            "acknowledged": False,
        }
        if a is None:
            return out
        try:
            out.update({
                "active": a.get("status") == "active",
                "status": a.get("status"),
                "alert_id": a.get("alert_id"),
                "kind": a.get("kind"),
                "repeats_so_far": int(a.get("repeat_count") or 0),
                "acknowledged": bool(a.get("acknowledged")),
            })
            if a.get("first_sent_ms"):
                out["first_sent_ist"] = al.ist_dt(a["first_sent_ms"]).strftime("%d-%m-%y %H:%M:%S")
            if a.get("last_sent_ms"):
                out["last_sent_ist"] = al.ist_dt(a["last_sent_ms"]).strftime("%d-%m-%y %H:%M:%S")
            if a.get("acknowledged_ms"):
                out["acknowledged_ist"] = al.ist_dt(a["acknowledged_ms"]).strftime("%d-%m-%y %H:%M:%S")
        except Exception as exc:
            out["error"] = "bad alarm state: %s" % exc
        return out
