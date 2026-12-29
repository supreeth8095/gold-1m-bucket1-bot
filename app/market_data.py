"""Market-data clients (closed candles only) for 1m, 1h, 4h and 1d Gold candles.

  BinanceClient  - Binance spot PAXGUSDT klines (free, no key; prices differ from spot XAUUSD)
  TwelveDataClient - Twelve Data spot XAU/USD candles (free API key, works from India; cached HTF)
  OandaClient    - OANDA v20 XAU_USD spot candles (free Practice/Live API token; BID by default,
                   matching the Dukascopy BID backtest and Vantage BID charts)

Both return the same candle dict: {"t": open_ms, "o", "h", "l", "c", "ct": close_ms}
where close_ms is the last millisecond of the bar (Binance convention).
"""
from __future__ import annotations

import logging
import time

import requests

from .strategy import DAY_MS, H4_MS, HOUR_MS, MIN_MS, drop_unclosed

log = logging.getLogger("wicksniper.data")

M1_BARS = 4999     # v3: > 4320 so a 72h-old open trade can always be replayed from its entry bar
H1_BARS = 30
H4_BARS = 200
D1_BARS = 450      # v3: ~320 weekdays of Daily candles so EMA200 / ADX14 are warmed up


class MarketDataError(RuntimeError):
    pass


def parse_klines(rows: list) -> list[dict]:
    out = []
    for r in rows:
        out.append({
            "t": int(r[0]),
            "o": float(r[1]),
            "h": float(r[2]),
            "l": float(r[3]),
            "c": float(r[4]),
            "ct": int(r[6]),
        })
    return out


class BinanceClient:
    def __init__(self, urls: tuple[str, ...], symbol: str = "PAXGUSDT", timeout: float = 10.0, session=None):
        self.urls = tuple(urls)
        self.symbol = symbol
        self.timeout = timeout
        self.session = session or requests.Session()
        self.last_source: str | None = None

    def _get(self, params: dict) -> list:
        errors = []
        for url in self.urls:
            for attempt in range(2):
                try:
                    resp = self.session.get(url, params=params, timeout=self.timeout)
                    if resp.status_code == 200:
                        data = resp.json()
                        if isinstance(data, list):
                            self.last_source = url
                            return data
                        errors.append(url + ": unexpected payload")
                    else:
                        errors.append(url + ": HTTP " + str(resp.status_code))
                except Exception as exc:  # network error, bad JSON
                    errors.append(url + ": " + type(exc).__name__ + ": " + str(exc))
                if attempt == 0:
                    time.sleep(0.3)
        raise MarketDataError("Binance klines unavailable: " + " | ".join(errors))

    def klines(self, interval: str, limit: int, end_time: int | None = None) -> list[dict]:
        params = {"symbol": self.symbol, "interval": interval, "limit": limit}
        if end_time is not None:
            params["endTime"] = end_time
        return parse_klines(self._get(params))

    def closed(self, interval: str, want: int, now_ms: int) -> list[dict]:
        """Last 'want' strictly closed candles of 'interval' (paginates in chunks of <= 1000)."""
        collected: dict[int, dict] = {}
        end_time: int | None = None
        for _ in range(6):
            limit = max(2, min(1000, want - len(collected) + 1))  # +1: the forming candle gets dropped
            rows = self.klines(interval, limit, end_time)
            if not rows:
                break
            for c in drop_unclosed(rows, now_ms):
                collected[c["t"]] = c
            if len(collected) >= want:
                break
            oldest = min(r["t"] for r in rows)
            if end_time is not None and oldest - 1 >= end_time:
                break
            end_time = oldest - 1
        out = [collected[t] for t in sorted(collected)]
        return out[-want:]

    def fetch_all(self, now_ms: int) -> dict:
        m1 = self.closed("1m", M1_BARS, now_ms)
        h1 = self.closed("1h", H1_BARS, now_ms)
        h4 = self.closed("4h", H4_BARS, now_ms)
        d1 = self.closed("1d", D1_BARS, now_ms)
        if len(m1) < 120 or len(h1) < 25 or len(h4) < 60 or len(d1) < 60:
            raise MarketDataError("Not enough closed candles: 1m=%d 1h=%d 4h=%d 1d=%d"
                                  % (len(m1), len(h1), len(h4), len(d1)))
        return {"m1": m1, "h1": h1, "h4": h4, "d1": d1, "source": self.last_source}


# ====================================================================== OANDA v20
OANDA_BASE_URLS = {
    "practice": "https://api-fxpractice.oanda.com",
    "live": "https://api-fxtrade.oanda.com",
}
OANDA_GRANULARITY = {"1m": "M1", "1h": "H1", "4h": "H4", "1d": "D"}
INTERVAL_MS = {"1m": MIN_MS, "1h": HOUR_MS, "4h": H4_MS, "1d": DAY_MS}
OANDA_PRICE_KEY = {"B": "bid", "M": "mid", "A": "ask"}
OANDA_MAX_COUNT = 5000


def parse_oanda_candles(candles: list, interval: str, price: str = "B") -> list[dict]:
    """Convert OANDA v20 candles (UNIX time, complete flag) into closed candle dicts.

    Only candles with complete == True are kept (the still-forming candle is dropped).
    """
    key = OANDA_PRICE_KEY[price]
    period = INTERVAL_MS[interval]
    out = []
    for c in candles:
        if c.get("complete") is not True:
            continue
        px = c.get(key)
        if not isinstance(px, dict):
            raise MarketDataError("OANDA candle is missing '%s' prices (requested price=%s)" % (key, price))
        open_ms = int(round(float(c["time"]) * 1000.0))
        out.append({
            "t": open_ms,
            "o": float(px["o"]),
            "h": float(px["h"]),
            "l": float(px["l"]),
            "c": float(px["c"]),
            "ct": open_ms + period - 1,
        })
    return out


class OandaClient:
    """OANDA v20 REST candles: GET {base}/v3/instruments/{instrument}/candles."""

    provider = "oanda"

    def __init__(self, token: str, env: str = "practice", instrument: str = "XAU_USD", price: str = "B",
                 timeout: float = 10.0, session=None, base_url: str | None = None):
        self.token = (token or "").strip()
        self.env = (env or "practice").strip().lower()
        self.instrument = (instrument or "XAU_USD").strip()
        self.price = (price or "B").strip().upper()
        self.timeout = timeout
        self.session = session or requests.Session()
        self.base_url = (base_url or OANDA_BASE_URLS.get(self.env, "")).rstrip("/")
        self.symbol = self.instrument
        self.last_source: str | None = None

    def _check_config(self) -> None:
        if self.env not in OANDA_BASE_URLS and not self.base_url:
            raise MarketDataError("OANDA_ENV must be 'practice' or 'live' (got %r)" % self.env)
        if self.price not in OANDA_PRICE_KEY:
            raise MarketDataError("OANDA_PRICE must be 'B' (bid), 'M' (mid) or 'A' (ask) (got %r)" % self.price)
        if not self.token:
            raise MarketDataError(
                "OANDA_API_TOKEN is missing. The bot is set to use OANDA (DATA_PROVIDER=oanda or an OANDA "
                "setting is present) but no token was given. Create a free token in your OANDA account "
                "(Manage API Access) and add OANDA_API_TOKEN in Render > Environment, or set "
                "DATA_PROVIDER=binance to use the Binance PAXGUSDT feed.")

    def _url(self) -> str:
        return "%s/v3/instruments/%s/candles" % (self.base_url, self.instrument)

    def _get(self, params: dict) -> list:
        self._check_config()
        url = self._url()
        headers = {"Authorization": "Bearer " + self.token, "Accept-Datetime-Format": "UNIX"}
        errors = []
        for attempt in range(2):
            try:
                resp = self.session.get(url, params=params, headers=headers, timeout=self.timeout)
                code = resp.status_code
                if code == 200:
                    data = resp.json()
                    if isinstance(data, dict) and isinstance(data.get("candles"), list):
                        self.last_source = url
                        return data["candles"]
                    errors.append("unexpected payload")
                elif code in (401, 403):
                    raise MarketDataError(
                        "OANDA rejected the request (HTTP %d): the OANDA_API_TOKEN is wrong/expired, or it "
                        "belongs to the other environment. A Practice token only works with "
                        "OANDA_ENV=practice (%s) and a Live token only with OANDA_ENV=live (%s). "
                        "Currently OANDA_ENV=%s." % (code, OANDA_BASE_URLS["practice"], OANDA_BASE_URLS["live"],
                                                     self.env))
                elif code == 404:
                    raise MarketDataError("OANDA instrument %r not found (HTTP 404). Check OANDA_INSTRUMENT "
                                          "(default XAU_USD)." % self.instrument)
                elif code == 400:
                    detail = ""
                    try:
                        detail = str(resp.json().get("errorMessage", ""))
                    except Exception:
                        pass
                    raise MarketDataError("OANDA rejected the candle request (HTTP 400) %s" % detail)
                else:
                    errors.append("HTTP " + str(code))
            except MarketDataError:
                raise
            except Exception as exc:  # network error, timeout, bad JSON
                errors.append(type(exc).__name__ + ": " + str(exc).replace(self.token, "***"))
            if attempt == 0:
                time.sleep(0.3)
        raise MarketDataError("OANDA candles unavailable (%s, %s): %s"
                              % (self.env, self.instrument, " | ".join(errors)))

    def closed(self, interval: str, want: int, now_ms: int) -> list[dict]:
        """Last 'want' strictly closed candles of 'interval'."""
        count = min(OANDA_MAX_COUNT, want + 1)  # +1: the forming candle gets dropped
        params = {
            "granularity": OANDA_GRANULARITY[interval],
            "count": count,
            "price": self.price,
            # Align 4H/Daily candles to 00:00 UTC (OANDA default is 17:00 New York), so the 4H buckets
            # and Monday-Friday Daily bars match the UTC backtest and Binance.
            "dailyAlignment": 0,
            "alignmentTimezone": "UTC",
        }
        rows = parse_oanda_candles(self._get(params), interval, self.price)
        rows = drop_unclosed(rows, now_ms)  # extra safety on top of complete == True
        rows.sort(key=lambda c: c["t"])
        dedup = {c["t"]: c for c in rows}
        out = [dedup[t] for t in sorted(dedup)]
        return out[-want:]

    def fetch_all(self, now_ms: int) -> dict:
        m1 = self.closed("1m", M1_BARS, now_ms)
        h1 = self.closed("1h", H1_BARS, now_ms)
        h4 = self.closed("4h", H4_BARS, now_ms)
        d1 = self.closed("1d", D1_BARS, now_ms)
        if len(m1) < 120 or len(h1) < 25 or len(h4) < 60 or len(d1) < 60:
            raise MarketDataError("Not enough closed candles: 1m=%d 1h=%d 4h=%d 1d=%d"
                                  % (len(m1), len(h1), len(h4), len(d1)))
        return {"m1": m1, "h1": h1, "h4": h4, "d1": d1, "source": self.last_source}


# ====================================================================== Twelve Data
TWELVEDATA_INTERVAL = {"1m": "1min", "1h": "1h", "4h": "4h", "1d": "1day"}
TWELVEDATA_MAX_OUTPUTSIZE = 5000


def parse_twelvedata_time(value: str) -> int:
    """'YYYY-MM-DD HH:MM:SS' (intraday) or 'YYYY-MM-DD' (daily), requested with timezone=UTC -> epoch ms."""
    from datetime import datetime, timezone

    text = str(value).strip()
    fmt = "%Y-%m-%d" if len(text) == 10 else "%Y-%m-%d %H:%M:%S"
    dt = datetime.strptime(text[:19] if fmt != "%Y-%m-%d" else text, fmt).replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def parse_twelvedata_values(values: list, interval: str) -> list[dict]:
    """Convert Twelve Data 'values' rows into candle dicts (same shape as Binance/OANDA)."""
    period = INTERVAL_MS[interval]
    out = []
    for v in values:
        try:
            open_ms = parse_twelvedata_time(v["datetime"])
            out.append({
                "t": open_ms,
                "o": float(v["open"]),
                "h": float(v["high"]),
                "l": float(v["low"]),
                "c": float(v["close"]),
                "ct": open_ms + period - 1,
            })
        except (KeyError, TypeError, ValueError) as exc:
            raise MarketDataError("Twelve Data returned a candle the bot could not read (%s): %r"
                                  % (type(exc).__name__, v))
    return out


class TwelveDataClient:
    """Twelve Data spot XAU/USD candles: GET {base}/time_series.

    Credit saving (free plan = 800 credits/day, 1 credit per time_series call):
      - 1m is fetched on every active scan,
      - 1h / 4h / 1d are cached in memory per (symbol, interval, current UTC bucket), so each
        higher timeframe is refreshed at most once per its own bucket.
    """

    provider = "twelvedata"

    def __init__(self, api_key: str, symbol: str = "XAU/USD", timeout: float = 10.0, session=None,
                 base_url: str | None = None, on_call=None):
        self.api_key = (api_key or "").strip()
        self.symbol = (symbol or "XAU/USD").strip()
        self.timeout = timeout
        self.session = session or requests.Session()
        self.base_url = (base_url or "https://api.twelvedata.com").rstrip("/")
        self.last_source: str | None = None
        self.on_call = on_call          # called once per HTTP request (daily credit counter)
        self.cache: dict = {}           # (symbol, interval) -> {"bucket": int, "rows": [...]}
        self.cache_hits = 0
        self.cache_misses = 0

    def _hide(self, text: str) -> str:
        return text.replace(self.api_key, "***") if self.api_key else text

    def _check_config(self) -> None:
        if not self.api_key:
            raise MarketDataError(
                "TWELVEDATA_API_KEY is missing. The bot is set to use Twelve Data (DATA_FEED=twelvedata) "
                "but no API key was given. Create a free key at https://twelvedata.com/register and add "
                "TWELVEDATA_API_KEY in Render > Environment.")

    def _error(self, data, http_code) -> MarketDataError:
        code = data.get("code", http_code) if isinstance(data, dict) else http_code
        msg = data.get("message", "") if isinstance(data, dict) else ""
        hint = ""
        try:
            code_int = int(code)
        except (TypeError, ValueError):
            code_int = 0
        if code_int in (401, 403):
            hint = " Check TWELVEDATA_API_KEY (copy it again from your Twelve Data dashboard)."
        elif code_int == 429:
            hint = " Twelve Data credit limit reached (free plan: 8 credits/minute, 800 credits/day)."
        elif code_int == 404:
            hint = " Check TWELVEDATA_SYMBOL (default XAU/USD)."
        return MarketDataError(self._hide("Twelve Data error (code %s): %s.%s" % (code, msg, hint)))

    def _get(self, params: dict) -> list:
        self._check_config()
        url = self.base_url + "/time_series"
        errors = []
        for attempt in range(2):
            if self.on_call is not None:
                self.on_call()
            try:
                resp = self.session.get(url, params=params, timeout=self.timeout)
                code = resp.status_code
                try:
                    data = resp.json()
                except Exception:
                    data = None
                if isinstance(data, dict) and str(data.get("status", "")).lower() == "error":
                    err = self._error(data, code)
                    if code >= 500:
                        errors.append(str(err))
                    else:
                        raise err
                elif code == 200:
                    if isinstance(data, dict) and isinstance(data.get("values"), list):
                        self.last_source = url
                        return data["values"]
                    errors.append("unexpected payload")
                elif code in (401, 403, 404, 400):
                    raise self._error(data if isinstance(data, dict) else {}, code)
                else:
                    errors.append("HTTP " + str(code))
            except MarketDataError:
                raise
            except Exception as exc:  # network error, timeout
                errors.append(self._hide(type(exc).__name__ + ": " + str(exc)))
            if attempt == 0:
                time.sleep(0.3)
        raise MarketDataError("Twelve Data candles unavailable (%s): %s"
                              % (self.symbol, " | ".join(errors)))

    def _fetch_closed(self, interval: str, want: int, now_ms: int) -> list[dict]:
        outputsize = min(TWELVEDATA_MAX_OUTPUTSIZE, want + 1)  # +1: the forming candle gets dropped
        params = {
            "symbol": self.symbol,
            "interval": TWELVEDATA_INTERVAL[interval],
            "outputsize": outputsize,
            "timezone": "UTC",
            "order": "ASC",
            "apikey": self.api_key,
        }
        rows = parse_twelvedata_values(self._get(params), interval)
        # Closed bars only: drop any candle whose close time (open + interval) is later than now.
        rows = [c for c in rows if c["t"] + INTERVAL_MS[interval] <= now_ms]
        rows = drop_unclosed(rows, now_ms)
        rows.sort(key=lambda c: c["t"])
        dedup = {c["t"]: c for c in rows}
        out = [dedup[t] for t in sorted(dedup)]
        return out[-want:]

    def closed(self, interval: str, want: int, now_ms: int) -> list[dict]:
        """Last 'want' strictly closed candles of 'interval' (1h/4h/1d cached per UTC bucket)."""
        if interval == "1m":
            return self._fetch_closed(interval, want, now_ms)
        bucket = now_ms // INTERVAL_MS[interval]
        key = (self.symbol, interval)
        hit = self.cache.get(key)
        if hit is not None and hit["bucket"] == bucket and hit["want"] >= want:
            self.cache_hits += 1
            # Safety: never hand out a bar that is not closed yet.
            rows = [c for c in hit["rows"] if c["t"] + INTERVAL_MS[interval] <= now_ms]
            return rows[-want:]
        self.cache_misses += 1
        rows = self._fetch_closed(interval, want, now_ms)
        self.cache[key] = {"bucket": bucket, "rows": rows, "want": want}
        return rows

    def fetch_all(self, now_ms: int) -> dict:
        m1 = self.closed("1m", M1_BARS, now_ms)
        h1 = self.closed("1h", H1_BARS, now_ms)
        h4 = self.closed("4h", H4_BARS, now_ms)
        d1 = self.closed("1d", D1_BARS, now_ms)
        if len(m1) < 120 or len(h1) < 25 or len(h4) < 60 or len(d1) < 60:
            raise MarketDataError("Not enough closed candles: 1m=%d 1h=%d 4h=%d 1d=%d"
                                  % (len(m1), len(h1), len(h4), len(d1)))
        return {"m1": m1, "h1": h1, "h4": h4, "d1": d1, "source": self.last_source}


BinanceClient.provider = "binance"


def build_market_client(settings, on_call=None):
    """Create the candle client selected by settings.data_provider ('oanda', 'binance' or 'twelvedata')."""
    if settings.data_provider == "twelvedata":
        return TwelveDataClient(settings.twelvedata_api_key, settings.twelvedata_symbol, settings.http_timeout,
                                base_url=settings.twelvedata_base_url or None, on_call=on_call)
    if settings.data_provider == "oanda":
        return OandaClient(settings.oanda_api_token, settings.oanda_env, settings.oanda_instrument,
                           settings.oanda_price, settings.http_timeout,
                           base_url=settings.oanda_base_url or None)
    return BinanceClient(settings.binance_urls, settings.symbol, settings.http_timeout)
