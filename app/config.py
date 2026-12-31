"""Environment-variable configuration (Gold Wick Sniper v3)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field

from .strategy import V2Params


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def _dates(value: str | None) -> set[str]:
    if value is None:
        return set()
    return {d.strip() for d in value.split(",") if d.strip()}


def _hours(value: str | None, default: str = "0,1,2,3,4,5,6") -> set[int]:
    if value is None:
        value = default
    out = set()
    for part in value.split(","):
        part = part.strip()
        if part:
            h = int(part)
            if 0 <= h <= 23:
                out.add(h)
    return out


def _float(e: dict, key: str, default: float) -> float:
    v = e.get(key)
    try:
        return float(v) if v is not None and str(v).strip() != "" else default
    except ValueError:
        return default


@dataclass
class Settings:
    port: int = 8081
    ntfy_topic: str = "supreeth-gold-alerts-8492"
    ntfy_base_url: str = "https://ntfy.sh"
    scan_secret: str = ""
    notify_on_close: bool = True
    notify_on_trail: bool = True
    skip_dates: set[str] = field(default_factory=set)
    dry_run: bool = False
    state_file: str = "state.json"
    symbol: str = "PAXGUSDT"
    binance_urls: tuple[str, ...] = (
        "https://data-api.binance.vision/api/v3/klines",
        "https://api.binance.com/api/v3/klines",
    )
    http_timeout: float = 10.0
    # data provider: "oanda" (spot XAU_USD), "binance" (PAXGUSDT) or "twelvedata" (spot XAU/USD)
    data_provider: str = "binance"
    twelvedata_api_key: str = ""
    twelvedata_symbol: str = "XAU/USD"
    twelvedata_base_url: str = "https://api.twelvedata.com"
    twelvedata_daily_limit: int = 800
    # Minimum seconds between two real scans. Default 110 for Twelve Data (keeps the free
    # 800 credits/day safe even if cron-job.org pings every minute), 0 for Binance/OANDA.
    min_scan_interval_seconds: float = 0.0
    # Twelve Data only: while a trade is open during Asia / weekend, check it at most this often.
    open_trade_monitor_interval_seconds: float = 300.0
    oanda_api_token: str = ""
    oanda_env: str = "practice"
    oanda_instrument: str = "XAU_USD"
    oanda_price: str = "B"
    oanda_base_url: str = ""   # optional override (testing); normally derived from OANDA_ENV
    catchup_max_minutes: int = 180
    stale_alert_minutes: int = 3
    # Twelve Data scans about every 2 minutes and its candles can arrive slightly late.
    twelvedata_stale_alert_minutes: int = 5
    # v2 strategy
    touch_zone_pct: float = 0.0012
    sl_buffer_pct: float = 0.0018
    min_risk_usd: float = 1.0
    min_risk_pct: float = 0.0005
    max_risk_usd: float = 20.0
    # Stop new entries after this many losing trades close on the same UTC day. 0 = disabled.
    max_daily_losses: int = 2
    skip_utc_hours: set[int] = field(default_factory=lambda: {0, 1, 2, 3, 4, 5, 6})
    trail_trigger_r: float = 4.5
    trail_dist_r: float = 1.0
    trail_notify_step_r: float = 0.5
    spread_usd: float = 0.32
    # v2 sizing
    account_balance: float = 5000.0
    risk_pct: float = 0.01
    min_lot_size: float = 0.01
    lot_step: float = 0.01
    # v3
    atr_trail_mult: float = 2.0
    hold_bars: int = 4320
    dead_trade_bars: int = 1080
    dead_trade_mfe_r: float = 1.0
    max_daily_loss_r: float = 2.0     # stop new entries for the UTC day at -2R (0 = off)
    max_weekly_loss_r: float = 5.0    # stop new entries for the UTC week (Mon start) at -5R (0 = off)
    dd_throttle: bool = False        # optional: 0.5x risk while balance > 15% below peak
    dd_throttle_pct: float = 0.15
    dd_throttle_mult: float = 0.5
    trail_alert_min_points: float = 5.0
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    alert_channels: tuple[str, ...] = ("telegram", "ntfy")
    # Got it alarm
    alarm_enabled: bool = True
    alarm_repeat_seconds: float = 60.0
    alarm_max_minutes: float = 30.0
    telegram_webhook_secret: str = ""
    telegram_webhook_mode: bool = False   # true = don't poll getUpdates (a webhook is set)
    # Range (sideways-market) strategy (additive to v3)
    range_enabled: bool = True
    range_risk_pct: float = 0.5           # percent of range paper balance (0.5 = 0.5%)
    range_eff12_max: float = 0.15         # monthly 12m efficiency cutoff (< 0.15 -> ON)
    range_notify_regime: bool = True      # send startup + monthly flip regime alerts

    def params(self) -> V2Params:
        return V2Params(
            touch_zone_pct=self.touch_zone_pct,
            sl_buffer_pct=self.sl_buffer_pct,
            min_risk_usd=self.min_risk_usd,
            min_risk_pct=self.min_risk_pct,
            max_risk_usd=self.max_risk_usd,
            skip_utc_hours=self.skip_utc_hours,
            trail_trigger_r=self.trail_trigger_r,
            trail_dist_r=self.trail_dist_r,
        )

    @classmethod
    def from_env(cls, env: dict | None = None) -> "Settings":
        e = os.environ if env is None else env
        dry = _bool(e.get("DRY_RUN"), False)
        if "NTFY_ENABLED" in e and not _bool(e.get("NTFY_ENABLED"), True):
            dry = True
        s = cls(
            port=int(e.get("PORT") or e.get("SERVER_PORT") or 8081),
            ntfy_topic=(e.get("NTFY_TOPIC") or "supreeth-gold-alerts-8492").strip(),
            ntfy_base_url=(e.get("NTFY_BASE_URL") or "https://ntfy.sh").strip().rstrip("/"),
            scan_secret=(e.get("SCAN_SECRET") or "").strip(),
            notify_on_close=_bool(e.get("NOTIFY_ON_CLOSE"), True),
            notify_on_trail=_bool(e.get("NOTIFY_ON_TRAIL"), True),
            skip_dates=_dates(e.get("SKIP_DATES")),
            dry_run=dry,
            state_file=(e.get("STATE_FILE") or "state.json").strip(),
            symbol=(e.get("SYMBOL") or "PAXGUSDT").strip(),
        )
        s.oanda_api_token = (e.get("OANDA_API_TOKEN") or "").strip()
        s.oanda_env = (e.get("OANDA_ENV") or "practice").strip().lower()
        s.oanda_instrument = (e.get("OANDA_INSTRUMENT") or "XAU_USD").strip()
        s.oanda_price = (e.get("OANDA_PRICE") or "B").strip().upper()
        s.oanda_base_url = (e.get("OANDA_BASE_URL") or "").strip().rstrip("/")
        s.twelvedata_api_key = (e.get("TWELVEDATA_API_KEY") or "").strip()
        s.twelvedata_symbol = (e.get("TWELVEDATA_SYMBOL") or "XAU/USD").strip()
        s.twelvedata_base_url = (e.get("TWELVEDATA_BASE_URL") or "https://api.twelvedata.com").strip().rstrip("/")
        # DATA_FEED is the newer name; DATA_PROVIDER still works. DATA_FEED wins if both are set.
        provider = (e.get("DATA_FEED") or "").strip().lower() or (e.get("DATA_PROVIDER") or "").strip().lower()
        if provider in ("oanda", "binance", "twelvedata"):
            s.data_provider = provider
        else:
            # Not set (or unknown): OANDA as soon as a token is pasted, otherwise keep Binance.
            s.data_provider = "oanda" if s.oanda_api_token else "binance"
        if s.data_provider == "oanda":
            s.symbol = s.oanda_instrument
        elif s.data_provider == "twelvedata":
            s.symbol = s.twelvedata_symbol
        default_interval = 110.0 if s.data_provider == "twelvedata" else 0.0
        s.min_scan_interval_seconds = max(0.0, _float(e, "MIN_SCAN_INTERVAL_SECONDS", default_interval))
        s.open_trade_monitor_interval_seconds = max(
            0.0, _float(e, "OPEN_TRADE_MONITOR_INTERVAL_SECONDS", s.open_trade_monitor_interval_seconds))
        try:
            if (e.get("TWELVEDATA_DAILY_LIMIT") or "").strip():
                s.twelvedata_daily_limit = int(e["TWELVEDATA_DAILY_LIMIT"])
        except ValueError:
            pass
        urls = e.get("BINANCE_KLINES_URLS", "")
        if urls.strip():
            s.binance_urls = tuple(u.strip() for u in urls.split(",") if u.strip())
        if e.get("CATCHUP_MAX_MINUTES"):
            s.catchup_max_minutes = int(e["CATCHUP_MAX_MINUTES"])
        s.touch_zone_pct = _float(e, "TOUCH_ZONE_PCT", s.touch_zone_pct)
        s.sl_buffer_pct = _float(e, "SL_BUFFER_PCT", s.sl_buffer_pct)
        s.min_risk_usd = _float(e, "MIN_RISK_USD", s.min_risk_usd)
        s.min_risk_pct = _float(e, "MIN_RISK_PCT", s.min_risk_pct)
        s.max_risk_usd = _float(e, "MAX_RISK_USD", s.max_risk_usd)
        try:
            raw_cap = (e.get("MAX_DAILY_LOSSES") or "").strip()
            if raw_cap:
                cap = int(raw_cap)
                if cap >= 0:
                    s.max_daily_losses = cap
        except ValueError:
            pass  # invalid value: keep the safe default of 2
        s.skip_utc_hours = _hours(e.get("SKIP_UTC_HOURS"))
        s.trail_trigger_r = _float(e, "TRAIL_TRIGGER_R", s.trail_trigger_r)
        s.trail_dist_r = _float(e, "TRAIL_DIST_R", s.trail_dist_r)
        s.trail_notify_step_r = _float(e, "TRAIL_NOTIFY_STEP_R", s.trail_notify_step_r)
        s.spread_usd = _float(e, "SPREAD_USD", s.spread_usd)
        s.account_balance = _float(e, "ACCOUNT_BALANCE", s.account_balance)
        s.risk_pct = _float(e, "RISK_PCT", s.risk_pct)
        s.min_lot_size = _float(e, "MIN_LOT_SIZE", s.min_lot_size)
        s.lot_step = _float(e, "LOT_STEP", s.lot_step)
        s.atr_trail_mult = _float(e, "ATR_TRAIL_MULT", s.atr_trail_mult)
        s.max_daily_loss_r = max(0.0, _float(e, "MAX_DAILY_LOSS_R", s.max_daily_loss_r))
        s.max_weekly_loss_r = max(0.0, _float(e, "MAX_WEEKLY_LOSS_R", s.max_weekly_loss_r))
        s.dd_throttle = _bool(e.get("DD_THROTTLE"), False)
        s.trail_alert_min_points = max(0.0, _float(e, "TRAIL_ALERT_MIN_POINTS", s.trail_alert_min_points))
        s.telegram_bot_token = (e.get("TELEGRAM_BOT_TOKEN") or "").strip()
        s.telegram_chat_id = (e.get("TELEGRAM_CHAT_ID") or "").strip()
        raw_ch = (e.get("ALERT_CHANNELS") or "").strip().lower()
        if raw_ch:
            ch = tuple(c.strip() for c in raw_ch.replace(";", ",").split(",") if c.strip() in ("telegram", "ntfy"))
            s.alert_channels = ch or ("telegram", "ntfy")
        s.alarm_enabled = _bool(e.get("ALARM_ENABLED"), True)
        s.alarm_repeat_seconds = max(10.0, _float(e, "ALARM_REPEAT_SECONDS", s.alarm_repeat_seconds))
        s.alarm_max_minutes = max(1.0, _float(e, "ALARM_MAX_MINUTES", s.alarm_max_minutes))
        s.telegram_webhook_secret = (e.get("TELEGRAM_WEBHOOK_SECRET") or "").strip()
        s.telegram_webhook_mode = _bool(e.get("TELEGRAM_WEBHOOK_MODE"), False)
        s.range_enabled = _bool(e.get("RANGE_ENABLED"), True)
        s.range_risk_pct = max(0.01, _float(e, "RANGE_RISK_PCT", s.range_risk_pct))
        s.range_eff12_max = max(0.0, _float(e, "RANGE_EFF12_MAX", s.range_eff12_max))
        s.range_notify_regime = _bool(e.get("RANGE_NOTIFY_REGIME"), True)
        return s
