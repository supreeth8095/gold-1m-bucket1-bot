"""ntfy.sh push notifications."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from email.header import Header

import requests

log = logging.getLogger("bucket1.ntfy")

IST = timezone(timedelta(hours=5, minutes=30))
CONTRACT_OZ = 100  # typical XAUUSD contract: 1.00 lot = 100 oz


def ist_str(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=IST).strftime("%d %b %Y, %I:%M %p IST")


def lots_for(risk_usd_per_oz: float, dollar_risk: float) -> float:
    if risk_usd_per_oz <= 0:
        return 0.0
    return dollar_risk / (risk_usd_per_oz * CONTRACT_OZ)


def _p(x: float) -> str:
    return "%.2f" % x


def signal_message(sig: dict) -> tuple[str, str, dict]:
    side = sig["side"]
    title = "Gold Wick Sniper \u00b7 %s (1:3)" % side
    risk = sig["risk"]
    l25 = lots_for(risk, 25)
    l50 = lots_for(risk, 50)
    lines = [
        "Direction: %s" % side,
        "Entry (ref): %s" % _p(sig["entry"]),
        "Stop Loss: %s" % _p(sig["sl"]),
        "Take Profit (3R): %s" % _p(sig["tp"]),
        "Risk: $%s per oz" % _p(risk),
        "1H Level touched: %s (%s, level hour %s)" % (
            _p(sig["level"]), "1H high" if side == "SHORT" else "1H low", sig.get("level_hour_utc")),
        "4H Trend: %s (EMA20 %s / EMA50 %s)" % (sig.get("trend_4h"), _p(sig.get("h4_ema20", 0)), _p(sig.get("h4_ema50", 0))),
        "Prev 1H: %s, rejection wick %s%%" % (sig.get("prev1h_color"), sig.get("prev1h_rejection_wick_pct")),
        "Time: %s" % ist_str(sig["signal_time_ms"]),
        "",
        "Lot size (1 lot = 100 oz):",
        "  $25 risk (0.5%% of $5,000): %.2f lots" % l25,
        "  $50 risk (1%% of $5,000): %.2f lots" % l50,
        "Prices are Binance PAXGUSDT; your broker's XAUUSD may differ by a few $.",
    ]
    headers = {
        "Title": title,
        "Priority": "high",
        "Tags": "chart_with_downwards_trend" if side == "SHORT" else "chart_with_upwards_trend",
    }
    return title, "\n".join(lines), headers


def close_message(trade: dict, exit_info: dict) -> tuple[str, str, dict]:
    side = trade["side"]
    res = exit_info["result"]
    label = {"SL": "Stop Loss hit", "TP": "Take Profit hit", "TIME": "24h max hold reached"}.get(res, res)
    entry, px, risk = trade["entry"], exit_info["exit_price"], trade["risk"]
    r = ((entry - px) if side == "SHORT" else (px - entry)) / risk if risk else 0.0
    title = "GOLD %s closed: %s (%+.2fR)" % (side, res, r)
    lines = [
        "Trade closed: %s" % label,
        "Direction: %s" % side,
        "Entry (ref): %s" % _p(entry),
        "Exit: %s" % _p(px),
        "Result: %+.2fR (before spread)" % r,
        "Opened: %s" % ist_str(trade["opened_at_ms"]),
        "Closed bar: %s" % ist_str(exit_info["exit_bar_ms"]),
        "",
        "The bot is free for the next Gold Wick Sniper signal.",
    ]
    headers = {"Title": title, "Priority": "default", "Tags": "white_check_mark" if r > 0 else "x"}
    return title, "\n".join(lines), headers


def header_value(v: str) -> str:
    """HTTP headers are latin-1; ntfy decodes RFC 2047 encoded words, so UTF-8 titles survive."""
    try:
        v.encode("latin-1")
        return v
    except UnicodeEncodeError:
        return Header(v, "utf-8").encode()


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
            record["note"] = "DRY_RUN=true: not sent"
            log.info("[DRY RUN] ntfy suppressed: %s", title)
            self.sent.append(record)
            return record
        hdrs = dict(headers or {})
        hdrs.setdefault("Title", title)
        hdrs = {k: header_value(str(v)) for k, v in hdrs.items()}
        try:
            resp = self.session.post(self.base_url + "/" + self.topic, data=body.encode("utf-8"),
                                     headers=hdrs, timeout=self.timeout)
            record["ok"] = resp.status_code < 300
            record["http_status"] = resp.status_code
        except Exception as exc:
            record["error"] = "%s: %s" % (type(exc).__name__, exc)
            log.warning("ntfy send failed: %s", record["error"])
        self.sent.append(record)
        return record
