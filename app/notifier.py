"""ntfy.sh push notifications (Gold Wick Sniper v2, 3 clean alert types with emoji).

Emoji safety: HTTP headers must be latin-1, so emoji titles are NEVER put in raw headers.
Messages are published through ntfy's JSON endpoint (POST <base_url>/ with a UTF-8 JSON body that
carries topic + title), which supports full UTF-8 titles. If the JSON publish fails, we fall back to
the header publish with an RFC 2047 encoded title (still no crash), and finally to an ASCII title.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from email.header import Header

import requests

log = logging.getLogger("wicksniper.ntfy")

IST = timezone(timedelta(hours=5, minutes=30))
BRAND = "Gold Wick Sniper v2"


def ist_str(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=IST).strftime("%d %b %Y, %I:%M %p IST")


def _p(x: float) -> str:
    return "{:,.2f}".format(x)


def _money(x: float) -> str:
    return ("-$" if x < 0 else "$") + "{:,.2f}".format(abs(x))


def _signed_money(x: float) -> str:
    return ("+" if x >= 0 else "-") + "$" + "{:,.2f}".format(abs(x))


def side_word(side: str) -> str:
    return "BUY" if side == "LONG" else "SELL"


def daily_trend_text(trend: str | None) -> str:
    if trend == "BULLISH":
        return "\U0001F4C8 Daily trend: UP"
    if trend == "BEARISH":
        return "\U0001F4C9 Daily trend: DOWN"
    return "Daily trend: %s" % (trend or "UNKNOWN")


def signal_message(sig: dict) -> tuple[str, str, dict]:
    """Entry alert. sig needs side, entry, initial_sl/sl, risk, lot_size, actual_risk_usd, risk_pct,
    balance, trail_trigger_price, daily_trend."""
    side = sig["side"]
    icon = "\U0001F7E2" if side == "LONG" else "\U0001F534"
    title = "%s %s \u00b7 %s" % (icon, BRAND, side_word(side))
    sl = sig.get("initial_sl", sig.get("sl"))
    pct = sig.get("risk_pct", 0.01) * 100.0
    lines = [
        "\U0001F4CD Entry: $%s" % _p(sig["entry"]),
        "\U0001F6E1\uFE0F Stop Loss: $%s ($%s stop)" % (_p(sl), _p(sig["risk"])),
        "\u2696\uFE0F Lot Size: %.2f lots (%s risk \u00b7 %.1f%% of %s)" % (
            sig["lot_size"], _money(sig["actual_risk_usd"]), pct, _money(sig["balance"])),
        "\U0001F680 Trail starts: $%s (+%gR)" % (_p(sig["trail_trigger_price"]), sig.get("trail_trigger_r", 3.0)),
        "\u23F1\uFE0F Max hold: 24h \u00b7 %s" % daily_trend_text(sig.get("daily_trend")),
    ]
    headers = {"Title": title, "Priority": "high",
               "Tags": "chart_with_downwards_trend" if side == "SHORT" else "chart_with_upwards_trend"}
    return title, "\n".join(lines), headers


def trail_message(trade: dict) -> tuple[str, str, dict]:
    """Trailing SL update alert."""
    side = trade["side"]
    entry, risk = trade["entry"], trade["risk"]
    best, sl = trade["best_price"], trade["current_sl"]
    best_r = ((entry - best) if side == "SHORT" else (best - entry)) / risk if risk else 0.0
    locked_r = ((entry - sl) if side == "SHORT" else (sl - entry)) / risk if risk else 0.0
    title = "\U0001F504 %s \u00b7 MOVE SL" % BRAND
    lines = [
        "\U0001F3AF Price hit: $%s (%+.1fR)" % (_p(best), best_r),
        "\U0001F6E1\uFE0F Move SL to: $%s (%+.1fR locked)" % (_p(sl), locked_r),
        "\u2696\uFE0F Lot Size: %.2f lots" % trade.get("lot_size", 0.0),
    ]
    return title, "\n".join(lines), {"Title": title, "Priority": "high", "Tags": "arrows_counterclockwise"}


def close_message(trade: dict, closed: dict, daily_losses_today: int = 0,
                  max_daily_losses: int = 0) -> tuple[str, str, dict]:
    """Trade closed alert. closed: result, exit_price, net_r, net_pnl_usd, balance_after."""
    res = closed["result"]
    how = {"TRAIL": "Trailing SL", "SL": "Stop Loss", "TIME": "24h max hold"}.get(res, res)
    net_r = closed["net_r"]
    pnl = closed["net_pnl_usd"]
    icon = "\u2705" if pnl > 0 else "\u274C"
    title = "%s %s \u00b7 CLOSED (%+.1fR)" % (icon, BRAND, net_r)
    lines = [
        "\U0001F4CA %s closed by %s at $%s" % (side_word(trade["side"]), how, _p(closed["exit_price"])),
        "\U0001F4B0 P&L: %s (%+.1fR)" % (_signed_money(pnl), net_r),
        "\U0001F3E6 New Balance: %s" % _money(closed["balance_after"]),
    ]
    if max_daily_losses > 0 and daily_losses_today >= max_daily_losses:
        lines.append("Daily cap hit (%d/%d losses) — paused until 00:00 UTC (5:30 AM IST)"
                     % (daily_losses_today, max_daily_losses))
    headers = {"Title": title, "Priority": "default", "Tags": "white_check_mark" if pnl > 0 else "x"}
    return title, "\n".join(lines), headers


def header_value(v: str) -> str:
    """HTTP headers are latin-1; ntfy decodes RFC 2047 encoded words, so UTF-8 titles survive."""
    try:
        v.encode("latin-1")
        return v
    except UnicodeEncodeError:
        return Header(v, "utf-8").encode()


def ascii_title(v: str) -> str:
    return v.encode("ascii", "ignore").decode("ascii").strip(" \u00b7") or "Gold Wick Sniper v2"


_PRIORITY = {"min": 1, "low": 2, "default": 3, "high": 4, "urgent": 5, "max": 5}


class Notifier:
    def __init__(self, base_url: str, topic: str, dry_run: bool = False, timeout: float = 10.0, session=None):
        self.base_url = base_url.rstrip("/")
        self.topic = topic
        self.dry_run = dry_run
        self.timeout = timeout
        self.session = session or requests.Session()
        self.sent: list[dict] = []  # log of attempted notifications (useful for dry-run checks)

    def send(self, title: str, body: str, headers: dict | None = None) -> dict:
        record = {"title": title, "body": body, "dry_run": self.dry_run, "ok": False}
        if self.dry_run:
            record["ok"] = True
            record["note"] = "DRY_RUN=true / NTFY_ENABLED=false: not sent"
            log.info("[DRY RUN] ntfy suppressed: %s", ascii_title(title))
            self.sent.append(record)
            return record
        hdrs = dict(headers or {})
        payload = {"topic": self.topic, "title": title, "message": body}
        if "Priority" in hdrs:
            payload["priority"] = _PRIORITY.get(str(hdrs["Priority"]).lower(), 3)
        if hdrs.get("Tags"):
            payload["tags"] = [t.strip() for t in str(hdrs["Tags"]).split(",") if t.strip()]
        try:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            resp = self.session.post(self.base_url + "/", data=data,
                                     headers={"Content-Type": "application/json; charset=utf-8"},
                                     timeout=self.timeout)
            record["http_status"] = resp.status_code
            record["method"] = "json"
            if resp.status_code < 300:
                record["ok"] = True
                self.sent.append(record)
                return record
        except Exception as exc:
            record["json_error"] = "%s: %s" % (type(exc).__name__, exc)
        # Fallback: header publish with RFC 2047 title (latin-1 safe)
        try:
            h2 = {k: header_value(str(v)) for k, v in hdrs.items()}
            h2.setdefault("Title", header_value(title))
            resp = self.session.post(self.base_url + "/" + self.topic, data=body.encode("utf-8"),
                                     headers=h2, timeout=self.timeout)
            record["http_status"] = resp.status_code
            record["method"] = "headers"
            record["ok"] = resp.status_code < 300
        except Exception as exc:
            record["error"] = "%s: %s" % (type(exc).__name__, exc)
            log.warning("ntfy send failed: %s", record["error"])
        self.sent.append(record)
        return record
