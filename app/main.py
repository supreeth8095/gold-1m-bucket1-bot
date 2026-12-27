"""FastAPI web service for the Bucket 1 1-minute Gold alert bot."""
from __future__ import annotations

import hmac
import logging
import os
from datetime import datetime, timezone

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import JSONResponse

from . import __version__
from .config import Settings
from .market_data import BinanceClient, MarketDataError
from .notifier import Notifier, ist_str
from .scanner import Scanner, now_ms
from .state import StateStore
from .strategy import iso

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bucket1.api")


def create_app(settings: Settings | None = None, client=None, notifier=None, store=None) -> FastAPI:
    settings = settings or Settings.from_env()
    store = store or StateStore(settings.state_file)
    client = client or BinanceClient(settings.binance_urls, settings.symbol, settings.http_timeout)
    notifier = notifier or Notifier(settings.ntfy_base_url, settings.ntfy_topic, settings.dry_run)
    scanner = Scanner(settings, store, client, notifier)

    app = FastAPI(title="Gold Wick Sniper (1M Alert Bot)", version=__version__)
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
        return {
            "service": "Gold Wick Sniper (1M Alert Bot)",
            "version": __version__,
            "status": "running",
            "now_utc": iso(now),
            "now_ist": ist_str(now),
            "utc_weekday": datetime.fromtimestamp(now / 1000, tz=timezone.utc).strftime("%A"),
            "dry_run": settings.dry_run,
            "notify_on_close": settings.notify_on_close,
            "secret_required": bool(settings.scan_secret),
            "symbol": settings.symbol,
            "active_trade": st.get("active_trade"),
            "last_scan": st.get("last_scan"),
            "last_signal": st.get("last_signal"),
            "last_closed_trade": st.get("last_closed_trade"),
        }

    @app.get("/")
    def root():
        return status_payload()

    @app.get("/health")
    def health():
        return status_payload()

    def _scan():
        try:
            return scanner.scan()
        except MarketDataError as exc:
            log.warning("Scan failed: %s", exc)
            return JSONResponse(status_code=502, content={"status": "data_error", "error": str(exc)})

    @app.get("/scan")
    def scan_get(secret: str | None = Query(default=None), x_scan_secret: str | None = Header(default=None)):
        check_secret(secret, x_scan_secret)
        return _scan()

    @app.post("/scan")
    def scan_post(secret: str | None = Query(default=None), x_scan_secret: str | None = Header(default=None)):
        check_secret(secret, x_scan_secret)
        return _scan()

    def _test_alert():
        title = "Gold Wick Sniper \u00b7 Test Alert"
        body = ("This is a test push from your Gold Wick Sniper 1-minute Gold alert bot.\n"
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

    @app.post("/reset-trade")
    def reset_trade(secret: str | None = Query(default=None), x_scan_secret: str | None = Header(default=None)):
        check_secret(secret, x_scan_secret)
        with store.lock:
            old = store.reset_trade()
        return {"status": "cleared" if old else "no_active_trade", "cleared_trade": old}

    @app.get("/reset-trade")
    def reset_trade_get(secret: str | None = Query(default=None), x_scan_secret: str | None = Header(default=None)):
        check_secret(secret, x_scan_secret)
        with store.lock:
            old = store.reset_trade()
        return {"status": "cleared" if old else "no_active_trade", "cleared_trade": old}

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=Settings.from_env().port)
