"""FastAPI web service for the Gold Wick Sniper v3 1-minute Gold alert bot."""
from __future__ import annotations

import html
import hmac
import json
import logging
import os
from datetime import datetime, timezone

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse

from . import __version__
from .config import Settings
from .market_data import MarketDataError, build_market_client
from .alerts import AlertRouter, TelegramSender
from .alarm import AlarmManager
from .notifier import Notifier, ist_str
from .range_strategy import RangeRunner
from . import scanner as scanner_mod
from .scanner import Scanner, now_ms
from .state import StateStore
from .strategy import iso

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("wicksniper.api")


def _truthy(value: str | None) -> bool:
    return value is not None and value.strip().lower() in {"1", "true", "yes", "y", "on"}


def create_app(settings: Settings | None = None, client=None, notifier=None, store=None) -> FastAPI:
    settings = settings or Settings.from_env()
    store = store or StateStore(settings.state_file, settings.account_balance)

    def count_api_call() -> None:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with store.lock:
            store.add_api_call(day)

    client = client or build_market_client(settings, on_call=count_api_call)
    if getattr(client, "provider", "") == "twelvedata" and getattr(client, "on_call", None) is None:
        client.on_call = count_api_call
    if notifier is None or isinstance(notifier, Notifier):
        ntfy = notifier or Notifier(settings.ntfy_base_url, settings.ntfy_topic, settings.dry_run)
        telegram = TelegramSender(settings.telegram_bot_token, settings.telegram_chat_id, settings.http_timeout)
        notifier = AlertRouter(ntfy, telegram, settings.alert_channels, settings.dry_run)
    scanner = Scanner(settings, store, client, notifier)
    alarm = AlarmManager(settings, store, notifier)
    scanner.alarm = alarm
    range_runner = RangeRunner(settings, store, client, notifier, alarm=alarm)

    app = FastAPI(title="Gold Wick Sniper v3 (1M Alert Bot)", version=__version__)
    app.state.settings = settings
    app.state.store = store
    app.state.scanner = scanner
    app.state.notifier = notifier
    app.state.alarm = alarm
    app.state.range_runner = range_runner

    def check_secret(secret: str | None, header: str | None) -> None:
        if not settings.scan_secret:
            return
        given = secret or header or ""
        if not hmac.compare_digest(given, settings.scan_secret):
            raise HTTPException(status_code=401, detail="Missing or wrong scan secret")

    def status_payload() -> dict:
        now = now_ms()
        st = store.state
        daily = st.get("daily_trend") or {"daily_trend": "UNKNOWN (run /scan once)"}
        daily_losses = store.get_daily_losses(datetime.fromtimestamp(now / 1000, tz=timezone.utc))
        return {
            "service": "Gold Wick Sniper v3 (1M Alert Bot)",
            "version": __version__,
            "status": "running",
            "now_utc": iso(now),
            "now_ist": ist_str(now),
            "utc_weekday": datetime.fromtimestamp(now / 1000, tz=timezone.utc).strftime("%A"),
            "dry_run": settings.dry_run,
            "notify_on_close": settings.notify_on_close,
            "notify_on_trail": settings.notify_on_trail,
            "secret_required": bool(settings.scan_secret),
            "symbol": settings.symbol,
            "data_provider": settings.data_provider,
            "daily_trend": daily.get("daily_trend"),
            "daily_ema20": daily.get("d_ema20"),
            "daily_ema50": daily.get("d_ema50"),
            "daily_bar_utc": daily.get("daily_bar_utc"),
            "skip_utc_hours": sorted(settings.skip_utc_hours),
            "max_risk_usd": settings.max_risk_usd,
            "max_daily_losses": settings.max_daily_losses,
            "daily_losses_today": daily_losses,
            "daily_loss_cap_hit": bool(settings.max_daily_losses > 0 and daily_losses >= settings.max_daily_losses),
            "alert_channels_active": notifier.active_channels() if hasattr(notifier, "active_channels") else ["ntfy"],
            "telegram_configured": bool(settings.telegram_bot_token and settings.telegram_chat_id),
            "dd_throttle": settings.dd_throttle,
            "max_hold_bars": settings.hold_bars,
            "dead_trade_bars": settings.dead_trade_bars,
            "account": scanner.account_summary(),
            "active_trade": st.get("active_trade"),
            "last_scan": st.get("last_scan"),
            "last_signal": st.get("last_signal"),
            "last_closed_trade": st.get("last_closed_trade"),
            "alarm": alarm.status(),
            "range": range_runner.health_payload(),
        }

    def provider_payload() -> dict:
        payload = status_payload()
        if settings.data_provider == "oanda":
            payload["oanda_env"] = settings.oanda_env
            payload["oanda_price"] = settings.oanda_price
            payload["oanda_token_set"] = bool(settings.oanda_api_token)
        if settings.data_provider == "twelvedata":
            day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            payload["twelvedata_api_key_set"] = bool(settings.twelvedata_api_key)
            payload["min_scan_interval_seconds"] = settings.min_scan_interval_seconds
            payload["api_calls_today"] = store.api_calls_today(day)
            payload["api_daily_limit"] = settings.twelvedata_daily_limit
            payload["api_usage_date_utc"] = day
        return payload

    @app.get("/")
    def root(format: str | None = Query(default=None)):
        payload = provider_payload()
        if (format or "").lower() != "html":
            return payload  # default stays JSON for existing clients
        if payload["max_daily_losses"] == 0:
            cap_text = "Daily loss cap is disabled"
        elif payload["daily_loss_cap_hit"]:
            cap_text = "Paused until 00:00 UTC (5:30 AM IST)"
        else:
            cap_text = "New trades allowed"
        rows = [
            ("Losses closed today (UTC)", payload["daily_losses_today"]),
            ("Maximum daily losses", payload["max_daily_losses"]),
            ("Daily loss cap hit", "Yes" if payload["daily_loss_cap_hit"] else "No"),
            ("New entries", cap_text),
            ("Symbol", payload["symbol"]),
            ("Daily trend", payload["daily_trend"]),
            ("Balance", payload["account"]["balance"]),
        ]
        table = "".join("<tr><th>%s</th><td>%s</td></tr>" % (html.escape(str(k)), html.escape(str(v)))
                        for k, v in rows)
        page = (
            '<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            "<title>Gold Wick Sniper v3</title>"
            "<style>body{font-family:sans-serif;max-width:760px;margin:2rem auto;padding:0 1rem}"
            "th,td{text-align:left;padding:.5rem;border-bottom:1px solid #ddd}pre{overflow:auto}</style>"
            "</head><body><h1>Gold Wick Sniper v3</h1><table>" + table + "</table>"
            '<p><a href="/?format=json">View JSON</a></p><details><summary>Full status</summary><pre>'
            + html.escape(json.dumps(payload, indent=2, default=str))
            + "</pre></details></body></html>"
        )
        return HTMLResponse(page)

    @app.get("/health")
    def health():
        return provider_payload()

    def _scan(force: bool = False):
        # Got it alarm first: reads button taps and repeats unacknowledged alerts. Telegram only,
        # so it also runs when the scan itself is throttled / skipped / paused (no Twelve Data credits).
        alarm_info = alarm.tick()
        result = _scan_inner(force)
        # Isolated, fail-safe range strategy tick (reuses v3's fetched bars when available).
        range_info = None
        try:
            range_info = range_runner.tick(scanner_mod.now_ms(), fetched=scanner.last_fetched_data)
        except Exception as exc:
            log.exception("Range runner unexpected error (v3 unaffected)")
            range_info = {"status": "error", "error": str(exc)}
        if isinstance(result, dict):
            if alarm_info and alarm_info.get("status") != "telegram_not_configured":
                result["alarm"] = alarm_info
            if range_info is not None and range_info.get("status") != "disabled":
                result["range"] = range_info
        return result

    def _scan_inner(force: bool = False):
        try:
            return scanner.scan(force=force)
        except MarketDataError as exc:
            log.warning("Scan failed: %s", exc)
            return JSONResponse(status_code=502, content={"status": "data_error", "error": str(exc)})

    @app.get("/scan")
    def scan_get(secret: str | None = Query(default=None), x_scan_secret: str | None = Header(default=None),
                 force: str | None = Query(default=None)):
        check_secret(secret, x_scan_secret)
        return _scan(_truthy(force))

    @app.post("/scan")
    def scan_post(secret: str | None = Query(default=None), x_scan_secret: str | None = Header(default=None),
                  force: str | None = Query(default=None)):
        check_secret(secret, x_scan_secret)
        return _scan(_truthy(force))

    def _test_alert():
        title = "\U0001F514 Gold Wick Sniper v3 \u00b7 Test Alert"
        body = ("This is a test push from your Gold Wick Sniper v3 alert bot.\n"
                "Time: %s\nIf you can read this, alerts are working." % ist_str(now_ms()))
        res = notifier.send(title, body, {"Title": title, "Tags": "bell"})
        return {"status": "sent" if res.get("ok") else "failed", "dry_run": settings.dry_run, "result": res}

    @app.post("/test-alert")
    def test_alert_post(secret: str | None = Query(default=None), x_scan_secret: str | None = Header(default=None)):
        check_secret(secret, x_scan_secret)
        return _test_alert()

    @app.get("/test-alert")
    def test_alert_get(secret: str | None = Query(default=None), x_scan_secret: str | None = Header(default=None)):
        check_secret(secret, x_scan_secret)
        return _test_alert()

    def _reset_trade():
        with store.lock:
            old = store.reset_trade()
            if old:
                alarm.trade_closed(old)  # trade cleared by hand: stop its Got it reminders
        return {"status": "cleared" if old else "no_active_trade", "cleared_trade": old,
                "note": "Balance is not changed. If you closed the trade yourself, update it with /set-balance?amount=..."}

    @app.post("/reset-trade")
    def reset_trade(secret: str | None = Query(default=None), x_scan_secret: str | None = Header(default=None)):
        check_secret(secret, x_scan_secret)
        return _reset_trade()

    @app.get("/reset-trade")
    def reset_trade_get(secret: str | None = Query(default=None), x_scan_secret: str | None = Header(default=None)):
        check_secret(secret, x_scan_secret)
        return _reset_trade()

    def _set_balance(amount: float | None):
        if amount is None or amount <= 0 or amount != amount or amount > 1e12:
            raise HTTPException(status_code=400, detail="Pass a positive amount, e.g. /set-balance?amount=5000")
        with store.lock:
            old = store.state.get("balance")
            res = store.set_balance(amount)
        return {"status": "balance_updated", "previous_balance": old, **res,
                "next_trade_risk_budget_usd": round(res["balance"] * settings.risk_pct, 2)}

    @app.post("/set-balance")
    def set_balance_post(amount: float | None = Query(default=None), secret: str | None = Query(default=None),
                         x_scan_secret: str | None = Header(default=None)):
        check_secret(secret, x_scan_secret)
        return _set_balance(amount)

    @app.get("/set-balance")
    def set_balance_get(amount: float | None = Query(default=None), secret: str | None = Query(default=None),
                        x_scan_secret: str | None = Header(default=None)):
        check_secret(secret, x_scan_secret)
        return _set_balance(amount)

    def _reset_balance():
        with store.lock:
            old = store.state.get("balance")
            store.state["balance"] = round(settings.account_balance, 2)
            store.state["peak_balance"] = round(settings.account_balance, 2)
            store.save()
        return {"status": "balance_reset", "previous_balance": old, "balance": store.state["balance"],
                "peak_balance": store.state["peak_balance"]}

    @app.post("/reset-balance")
    def reset_balance_post(secret: str | None = Query(default=None), x_scan_secret: str | None = Header(default=None)):
        check_secret(secret, x_scan_secret)
        return _reset_balance()

    @app.get("/reset-balance")
    def reset_balance_get(secret: str | None = Query(default=None), x_scan_secret: str | None = Header(default=None)):
        check_secret(secret, x_scan_secret)
        return _reset_balance()

    def _telegram_test():
        tg = getattr(notifier, "telegram", None)
        if tg is None or not tg.configured:
            return {"status": "not_configured",
                    "telegram_bot_token_set": bool(settings.telegram_bot_token),
                    "telegram_chat_id_set": bool(settings.telegram_chat_id),
                    "help": "Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID. See /telegram-chat-id and README."}
        text = chr(10).join(["🔔 <b>Gold Wick Sniper v3 · Telegram test</b>",
                                     "Time: <b>%s</b>" % ist_str(now_ms()),
                                     "If you can read this, Telegram alerts are working."])
        if settings.dry_run:
            return {"status": "dry_run", "dry_run": True, "preview": text}
        res = tg.send_html(text)
        return {"status": "sent" if res.get("ok") else "failed", "result": res}

    @app.get("/telegram-test")
    def telegram_test_get(secret: str | None = Query(default=None), x_scan_secret: str | None = Header(default=None)):
        check_secret(secret, x_scan_secret)
        return _telegram_test()

    @app.post("/telegram-test")
    def telegram_test_post(secret: str | None = Query(default=None), x_scan_secret: str | None = Header(default=None)):
        check_secret(secret, x_scan_secret)
        return _telegram_test()

    @app.get("/telegram-chat-id")
    def telegram_chat_id(secret: str | None = Query(default=None), x_scan_secret: str | None = Header(default=None)):
        check_secret(secret, x_scan_secret)
        if not settings.telegram_bot_token:
            return {"status": "not_configured", "help": "Set TELEGRAM_BOT_TOKEN first (from @BotFather)."}
        tg = getattr(notifier, "telegram", None) or TelegramSender(settings.telegram_bot_token, "")
        # Ask for normal messages explicitly (the alarm poll narrows allowed_updates to button taps)
        # and never pass an offset, so nothing is confirmed/consumed here.
        if hasattr(tg, "get_updates_filtered"):
            res = tg.get_updates_filtered(offset=None, allowed_updates=["message", "channel_post", "edited_message"],
                                          timeout=0)
        else:
            res = tg.get_updates()
        if not res.get("ok"):
            return {"status": "failed", "error": res.get("error"), "http_status": res.get("http_status")}
        chats = {}
        for upd in (res.get("data") or {}).get("result", []) or []:
            msg = upd.get("message") or upd.get("channel_post") or upd.get("edited_message") or {}
            chat = msg.get("chat") or {}
            if "id" in chat:
                chats[str(chat["id"])] = {"chat_id": chat["id"], "type": chat.get("type"),
                                          "name": chat.get("title") or chat.get("username") or chat.get("first_name")}
        return {"status": "ok", "chats": list(chats.values()),
                "help": "Open your bot in Telegram, send it any message (e.g. /start), then reload this page. "
                        "Copy chat_id into TELEGRAM_CHAT_ID in Render."}

    # ------------------------------------------------------------------ Got it alarm
    def _test_alarm():
        if not alarm.enabled():
            return {"status": "not_available",
                    "alarm_enabled": settings.alarm_enabled,
                    "telegram_configured": bool(settings.telegram_bot_token and settings.telegram_chat_id),
                    "dry_run": settings.dry_run,
                    "help": "Needs ALARM_ENABLED=true (default), TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, "
                            "Telegram in ALERT_CHANNELS, and DRY_RUN=false."}
        text = chr(10).join([
            "\u2014" * 16,
            "\U0001F534 <b>SELL \u2014 TEST ALARM</b>",
            "Entry: <b>4012.50</b>",
            "SL: <b>4022.50</b> (risk <b>$50</b>)",
            "Target: <b>3967.50</b> (+4.5R)",
            "Lot: <b>0.05</b> \u00b7 Max hold: <b>15-12 14:05</b>",
        ])
        with store.lock:
            res = alarm.send_actionable(text, "urgent", "test", None, telegram_only=True)
        tg_ok = ((res.get("channels") or {}).get("telegram") or {}).get("ok")
        return {"status": "sent" if tg_ok else "failed", "result": res, "alarm": alarm.status(),
                "help": "Tap nothing yet: the alert repeats about every %g s (on each cron /scan) for up to %g min. "
                        "Tap \u2705 Got it to stop it. Only Telegram gets the button and reminders; "
                        "this test does not send ntfy." % (settings.alarm_repeat_seconds, settings.alarm_max_minutes)}

    @app.get("/telegram-test-alarm")
    def telegram_test_alarm_get(secret: str | None = Query(default=None), x_scan_secret: str | None = Header(default=None)):
        check_secret(secret, x_scan_secret)
        return _test_alarm()

    @app.post("/telegram-test-alarm")
    def telegram_test_alarm_post(secret: str | None = Query(default=None), x_scan_secret: str | None = Header(default=None)):
        check_secret(secret, x_scan_secret)
        return _test_alarm()

    @app.get("/alarm-stop")
    def alarm_stop_get(secret: str | None = Query(default=None), x_scan_secret: str | None = Header(default=None)):
        check_secret(secret, x_scan_secret)
        return alarm.stop()

    @app.post("/alarm-stop")
    def alarm_stop_post(secret: str | None = Query(default=None), x_scan_secret: str | None = Header(default=None)):
        check_secret(secret, x_scan_secret)
        return alarm.stop()

    @app.post("/telegram-webhook")
    async def telegram_webhook(request: Request,
                               x_telegram_bot_api_secret_token: str | None = Header(default=None)):
        expected = settings.telegram_webhook_secret
        if not expected or not hmac.compare_digest(x_telegram_bot_api_secret_token or "", expected):
            raise HTTPException(status_code=403, detail="Missing or wrong Telegram webhook secret")
        try:
            update = await request.json()
        except Exception:
            return {"ok": True, "status": "ignored"}
        cq = update.get("callback_query") if isinstance(update, dict) else None
        if not cq:
            return {"ok": True, "status": "ignored"}
        try:
            return {"ok": True, **alarm.handle_callback(cq)}
        except Exception as exc:
            log.warning("Webhook callback failed: %s", exc)
            return {"ok": True, "status": "error"}

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=Settings.from_env().port)
