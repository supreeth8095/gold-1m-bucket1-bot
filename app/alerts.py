"""Gold Wick Sniper v3 alert texts (approved Telegram layout) + Telegram Bot API sender.

Layout rules approved by the user:
  - emoji only in the heading line, numbers in bold (<b>), every line short (fits one phone line),
  - the dashed line only at the very top of the new-trade message and at the very bottom of the
    final closing message,
  - trade label "Trade N of DD-MM-YY" (N = trades opened that IST day, date in IST), times in IST.
ntfy receives the same text without the <b> tags.
"""
from __future__ import annotations

import html
import logging
import re
from datetime import datetime, timedelta, timezone

import requests

log = logging.getLogger("wicksniper.alerts")

IST = timezone(timedelta(hours=5, minutes=30))
LINE = "—" * 16  # ————————————————
MINUS = "−"


def ist_dt(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=IST)


def trade_label(trade: dict) -> str:
    n = trade.get("trade_no")
    d = trade.get("trade_day_ist")
    if not n or not d:
        opened = trade.get("opened_at_ms") or trade.get("entry_bar_ms")
        dt = ist_dt(opened) if opened else datetime.now(IST)
        n = n or 1
        d = d or dt.strftime("%d-%m-%y")
    return "Trade %s of %s" % (n, d)


def _p(x: float) -> str:
    return "%.2f" % float(x)


def _r(x: float) -> str:
    x = float(x)
    if abs(x) < 0.05:
        return "0.0R"
    return ("+" if x > 0 else MINUS) + "%.1fR" % abs(x)


def _usd(x: float, signed: bool = True) -> str:
    x = float(x)
    v = "{:,.0f}".format(abs(x)) if abs(x) >= 10 or abs(x - round(x)) < 0.005 else "{:,.2f}".format(abs(x))
    if not signed:
        return ("-" if x < 0 else "") + "$" + v
    if abs(x) < 0.5 and v in ("0", "0.00"):
        return "$0"
    return ("+" if x >= 0 else MINUS) + "$" + v


def _b(x) -> str:
    return "<b>%s</b>" % x


def plain(text: str) -> str:
    """ntfy / plain-text version: drop the bold tags and unescape HTML entities."""
    return html.unescape(re.sub(r"</?b>", "", text))


def new_trade_message(trade: dict) -> str:
    side = trade["side"]
    head = ("\🟢 <b>BUY — %s</b>" if side == "LONG" else "\U0001F534 <b>SELL — %s</b>") % trade_label(trade)
    risk_usd = float(trade.get("actual_risk_usd", trade["risk"] * float(trade.get("oz", 1.0))))
    mh = trade.get("max_hold_est_ms")
    mh_txt = ist_dt(mh).strftime("%d-%m %H:%M") if mh else "-"
    lines = [
        LINE,
        head,
        "Entry: %s" % _b(_p(trade["entry"])),
        "SL: %s (risk %s)" % (_b(_p(trade["initial_sl"])), _b("$" + "{:,.0f}".format(round(risk_usd)))),
        "Target: %s (+4.5R)" % _b(_p(trade["trail_trigger_price"])),
        "Lot: %s · Max hold: %s" % (_b("%.2f" % float(trade.get("lot_size", 0.01))), _b(mh_txt)),
    ]
    return chr(10).join(lines)


def move_sl_message(trade: dict) -> str:
    sl = float(trade["current_sl"])
    risk = float(trade["risk"])
    locked = ((trade["entry"] - sl) if trade["side"] == "SHORT" else (sl - trade["entry"])) / risk if risk else 0.0
    return chr(10).join([
        "\U0001F504 <b>MOVE SL — %s</b>" % trade_label(trade),
        "New SL: %s (locks %s)" % (_b(_p(sl)), _b(_r(locked))),
    ])


def close_message(trade: dict, closed: dict, pause_note: str | None = None) -> str:
    res = closed["result"]
    label = trade_label(trade)
    net_r = float(closed["net_r"])
    pnl = float(closed["net_pnl_usd"])
    win = pnl > 0
    if res == "TIME":
        head = "⌛ <b>72H LIMIT — CLOSE %s</b>" % label
    elif res == "DEAD":
        head = "⏰ <b>DEAD TRADE — CLOSE %s</b>" % label
    else:
        head = "%s <b>CLOSED — %s</b>" % ("✅" if win else "❌", label)
    lines = [
        head,
        "Exit: %s · %s" % (_b(_p(closed["exit_price"])), _b("%s · %s" % (_r(net_r), _usd(pnl)))),
        "Balance: %s" % _b(_usd(closed["balance_after"], signed=False)),
    ]
    if pause_note:
        lines.append(pause_note)
    lines.append(LINE)
    return chr(10).join(lines)


def range_trade_label(trade: dict) -> str:
    n = trade.get("trade_no")
    d = trade.get("trade_day_ist")
    if not n or not d:
        opened = trade.get("opened_at_ms")
        dt = ist_dt(opened) if opened else datetime.now(IST)
        n = n or 1
        d = d or dt.strftime("%d-%m-%y")
    return "Range Trade %s of %s" % (n, d)


def range_entry_message(trade: dict) -> str:
    risk_usd = float(trade.get("actual_risk_usd", trade["risk"] * float(trade.get("oz", 1.0))))
    lines = [
        LINE,
        "🟢 <b>BUY — %s</b>" % range_trade_label(trade),
        "Entry: %s" % _b(_p(trade["entry"])),
        "SL: %s (risk %s)" % (_b(_p(trade["sl"])), _b("$" + "{:,.0f}".format(round(risk_usd)))),
        "TP: %s" % _b(_p(trade["tp"])),
        "Lot: %s · Max hold: %s" % (_b("%.2f" % float(trade.get("lot_size", 0.01))), _b("48h")),
    ]
    return chr(10).join(lines)


def range_close_message(trade: dict, closed: dict) -> str:
    res = closed["result"]
    label = range_trade_label(trade)
    net_r = float(closed["net_r"])
    pnl = float(closed["net_pnl_usd"])
    win = pnl > 0
    if res == "TIME":
        head = "⌛ <b>48H LIMIT — CLOSE %s</b>" % label
    else:
        head = "%s <b>CLOSED — %s</b>" % ("✅" if win else "❌", label)
    tag = " (%s)" % res if res in ("TP", "SL") else ""
    lines = [
        head,
        "Exit: %s%s · %s" % (_b(_p(closed["exit_price"])), tag, _b("%s · %s" % (_r(net_r), _usd(pnl)))),
        "Balance: %s" % _b(_usd(closed["balance_after"], signed=False)),
        LINE,
    ]
    return chr(10).join(lines)


def range_regime_message(active: bool, eff12m: float, eff12m_max: float = 0.15) -> str:
    if active:
        return chr(10).join([
            "📊 <b>Range strategy ON this month</b>",
            "Sideways market (12m eff %s &lt; %s)" % (_b("%.2f" % eff12m), _b("%.2f" % eff12m_max)),
        ])
    return chr(10).join([
        "📊 <b>Range strategy OFF this month</b>",
        "Trending market (12m eff %s &gt;= %s)" % (_b("%.2f" % eff12m), _b("%.2f" % eff12m_max)),
    ])


def heading(text: str) -> str:
    """Plain heading line (used as the ntfy title)."""
    for ln in plain(text).splitlines():
        if ln.strip() and ln.strip() != LINE:
            return ln.strip()
    return "Gold Wick Sniper v3"


class TelegramSender:
    """Minimal Telegram Bot API client (sendMessage with HTML parse mode)."""

    def __init__(self, token: str, chat_id: str, timeout: float = 10.0, session=None,
                 base_url: str = "https://api.telegram.org"):
        self.token = (token or "").strip()
        self.chat_id = str(chat_id or "").strip()
        self.timeout = timeout
        self.session = session or requests.Session()
        self.base_url = base_url.rstrip("/")

    @property
    def configured(self) -> bool:
        return bool(self.token and self.chat_id)

    def _hide(self, text: str) -> str:
        return text.replace(self.token, "***") if self.token else text

    def _call(self, method: str, payload: dict | None = None, http_get: bool = False) -> dict:
        url = "%s/bot%s/%s" % (self.base_url, self.token, method)
        try:
            if http_get:
                resp = self.session.get(url, params=payload or {}, timeout=self.timeout)
            else:
                resp = self.session.post(url, json=payload or {}, timeout=self.timeout)
            try:
                data = resp.json()
            except Exception:
                data = {}
            ok = resp.status_code < 300 and bool(data.get("ok", resp.status_code < 300))
            out = {"ok": ok, "http_status": resp.status_code}
            if not ok:
                out["error"] = self._hide(str(data.get("description", "HTTP %s" % resp.status_code)))
            out["data"] = data
            return out
        except Exception as exc:
            return {"ok": False, "error": self._hide("%s: %s" % (type(exc).__name__, exc))}

    def send_html(self, text: str, reply_markup: dict | None = None, disable_notification: bool = False) -> dict:
        payload = {"chat_id": self.chat_id, "text": text, "parse_mode": "HTML",
                   "disable_web_page_preview": True}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if disable_notification:
            payload["disable_notification"] = True
        res = self._call("sendMessage", payload)
        data = res.pop("data", None) or {}
        try:
            res["message_id"] = (data.get("result") or {}).get("message_id")
        except Exception:
            res["message_id"] = None
        return res

    def get_updates(self) -> dict:
        return self._call("getUpdates", {}, http_get=True)

    # ------------------------------------------------------------------ Got it alarm helpers
    def get_updates_filtered(self, offset=None, allowed_updates=None, timeout: int = 0,
                             http_timeout: float | None = None) -> dict:
        import json as _json
        params: dict = {"timeout": int(timeout)}
        if offset is not None:
            params["offset"] = int(offset)
        if allowed_updates is not None:
            params["allowed_updates"] = _json.dumps(list(allowed_updates))
        url = "%s/bot%s/getUpdates" % (self.base_url, self.token)
        try:
            resp = self.session.get(url, params=params, timeout=http_timeout or self.timeout)
            try:
                data = resp.json()
            except Exception:
                data = {}
            ok = resp.status_code < 300 and bool(data.get("ok", False))
            out = {"ok": ok, "http_status": resp.status_code, "data": data}
            if not ok:
                out["error"] = self._hide(str(data.get("description", "HTTP %s" % resp.status_code)))
            return out
        except Exception as exc:
            return {"ok": False, "error": self._hide("%s: %s" % (type(exc).__name__, exc))}

    def delete_message(self, message_id) -> dict:
        res = self._call("deleteMessage", {"chat_id": self.chat_id, "message_id": message_id})
        res.pop("data", None)
        return res

    def edit_reply_markup(self, message_id, reply_markup: dict | None = None) -> dict:
        payload = {"chat_id": self.chat_id, "message_id": message_id,
                   "reply_markup": reply_markup if reply_markup is not None else {"inline_keyboard": []}}
        res = self._call("editMessageReplyMarkup", payload)
        res.pop("data", None)
        return res

    def edit_text(self, message_id, text: str, reply_markup: dict | None = None) -> dict:
        """Edit a message's text. Without reply_markup the inline button is removed."""
        payload = {"chat_id": self.chat_id, "message_id": message_id, "text": text, "parse_mode": "HTML",
                   "disable_web_page_preview": True,
                   "reply_markup": reply_markup if reply_markup is not None else {"inline_keyboard": []}}
        res = self._call("editMessageText", payload)
        res.pop("data", None)
        return res

    def answer_callback(self, callback_query_id, text: str = "") -> dict:
        payload = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text
        res = self._call("answerCallbackQuery", payload)
        res.pop("data", None)
        return res


class AlertRouter:
    """Sends each alert to the configured channels (Telegram primary, ntfy backup).

    channels: subset of {"telegram", "ntfy"}. A channel whose config is missing is skipped.
    """

    def __init__(self, ntfy=None, telegram: TelegramSender | None = None, channels=("telegram", "ntfy"),
                 dry_run: bool = False):
        self.ntfy = ntfy
        self.telegram = telegram
        self.channels = tuple(channels)
        self.dry_run = dry_run
        self.sent: list[dict] = []

    def active_channels(self) -> list[str]:
        out = []
        if "telegram" in self.channels and self.telegram is not None and self.telegram.configured:
            out.append("telegram")
        if "ntfy" in self.channels and self.ntfy is not None and getattr(self.ntfy, "topic", ""):
            out.append("ntfy")
        return out

    def send_alert(self, text_html: str, priority: str = "urgent", tags: str = "",
                   telegram_markup: dict | None = None) -> dict:
        title = heading(text_html)
        result = {"title": title, "channels": {}}
        if self.dry_run:
            result["dry_run"] = True
            result["ok"] = True
            result["note"] = "DRY_RUN=true: not sent"
            self.sent.append(dict(result, text=text_html))
            return result
        active = self.active_channels()
        if "telegram" in active:
            if telegram_markup is not None:
                result["channels"]["telegram"] = self.telegram.send_html(text_html, reply_markup=telegram_markup)
            else:
                result["channels"]["telegram"] = self.telegram.send_html(text_html)
        if "ntfy" in active:
            body = plain(text_html)  # same content, without the <b> tags
            result["channels"]["ntfy"] = self.ntfy.send(title, body, {"Title": title, "Priority": priority,
                                                                     "Tags": tags})
        result["ok"] = any(v.get("ok") for v in result["channels"].values()) if result["channels"] else False
        if not active:
            result["note"] = "no alert channel configured"
        self.sent.append(dict(result, text=text_html))
        return result

    # backwards compatible simple send (used by /test-alert)
    def send(self, title: str, body: str, headers: dict | None = None) -> dict:
        text = "<b>%s</b>\n%s" % (html.escape(title), html.escape(body))
        pr = (headers or {}).get("Priority", "urgent")
        return self.send_alert(text, priority=pr, tags=(headers or {}).get("Tags", ""))
