"""FastAPI web service for the Gold Wick Sniper v2 1-minute Gold alert bot."""
from __future__ import annotations

import hmac
import logging
import os
from datetime import datetime, timezone

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import JSONResponse

from . import __version__
from .config import Settings
from .market_data import MarketDataError, build_market_client
from .notifier import Notifier, ist_str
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
    notifier = notifier or Notifier(settings.ntfy_base_url, settings.ntfy_topic, settings.dry_run)
    scanner = Scanner(settings, store, client, notifier)

    app = FastAPI(title="Gold Wick Sniper v2 (1M Alert Bot)", version=__version__)
    app.state.settings = settings
    app.state.store = store
    app.state.scanner = scanner
    app.state.notifier = notifier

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
        return {
            "service": "Gold Wick Sniper v2 (1M Alert Bot)",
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
            "account": scanner.account_summary(),
            "active_trade": st.get("active_trade"),
            "last_scan": st.get("last_scan"),
            "last_signal": st.get("last_signal"),
            "last_closed_trade": st.get("last_closed_trade"),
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
    def root():
        return provider_payload()

    @app.get("/health")
    def health():
        return provider_payload()

    def _scan(force: bool = False):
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
        title = "\U0001F514 Gold Wick Sniper v2 \u00b7 Test Alert"
        body = ("This is a test push from your Gold Wick Sniper v2 alert bot.\n"
                "Time: %s\nIf you can read this, ntfy alerts are working." % ist_str(now_ms()))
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

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=Settings.from_env().port)
