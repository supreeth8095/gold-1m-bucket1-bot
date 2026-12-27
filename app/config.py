"""Environment-variable configuration."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def _dates(value: str | None) -> set[str]:
    if value is None:
        value = "2026-12-25,2027-01-01"
    return {d.strip() for d in value.split(",") if d.strip()}


@dataclass
class Settings:
    port: int = 8081
    ntfy_topic: str = "supreeth-gold-alerts-8492"
    ntfy_base_url: str = "https://ntfy.sh"
    scan_secret: str = ""
    notify_on_close: bool = True
    skip_dates: set[str] = field(default_factory=lambda: {"2026-12-25", "2027-01-01"})
    dry_run: bool = False
    state_file: str = "state.json"
    symbol: str = "PAXGUSDT"
    binance_urls: tuple[str, ...] = (
        "https://data-api.binance.vision/api/v3/klines",
        "https://api.binance.com/api/v3/klines",
    )
    http_timeout: float = 10.0
    # If the server was down, catch up on missed closed minutes so cooldown / open-trade
    # bookkeeping stays identical to the backtest. Missed signals older than
    # stale_alert_minutes are recorded but never pushed as fresh entries.
    catchup_max_minutes: int = 180
    stale_alert_minutes: int = 3

    @classmethod
    def from_env(cls, env: dict | None = None) -> "Settings":
        e = os.environ if env is None else env
        s = cls(
            port=int(e.get("PORT") or 8081),
            ntfy_topic=(e.get("NTFY_TOPIC") or "supreeth-gold-alerts-8492").strip(),
            ntfy_base_url=(e.get("NTFY_BASE_URL") or "https://ntfy.sh").strip().rstrip("/"),
            scan_secret=(e.get("SCAN_SECRET") or "").strip(),
            notify_on_close=_bool(e.get("NOTIFY_ON_CLOSE"), True),
            skip_dates=_dates(e.get("SKIP_DATES")),
            dry_run=_bool(e.get("DRY_RUN"), False),
            state_file=(e.get("STATE_FILE") or "state.json").strip(),
            symbol=(e.get("SYMBOL") or "PAXGUSDT").strip(),
        )
        urls = e.get("BINANCE_KLINES_URLS", "")
        if urls.strip():
            s.binance_urls = tuple(u.strip() for u in urls.split(",") if u.strip())
        if e.get("CATCHUP_MAX_MINUTES"):
            s.catchup_max_minutes = int(e["CATCHUP_MAX_MINUTES"])
        return s
