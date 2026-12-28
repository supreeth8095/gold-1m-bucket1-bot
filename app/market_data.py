"""Binance spot PAXGUSDT kline fetching (closed candles only): 1m, 1h, 4h and 1d."""
from __future__ import annotations

import logging
import time

import requests

from .strategy import drop_unclosed

log = logging.getLogger("wicksniper.data")

M1_BARS = 1600     # > 1440 so a 24h-old open trade can always be replayed from its entry bar
H1_BARS = 30
H4_BARS = 200
D1_BARS = 220      # ~150 weekdays of Daily candles for EMA20/EMA50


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
