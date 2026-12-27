from app.market_data import BinanceClient, MarketDataError
from app.strategy import MIN_MS

import pytest


class Resp:
    def __init__(self, status, data):
        self.status_code = status
        self._data = data

    def json(self):
        return self._data


def kline(t, period=MIN_MS):
    return [t, "2000", "2001", "1999", "2000.5", "1", t + period - 1, "0", 1, "0", "0", "0"]


class FakeBinance:
    """Serves a continuous 1M series; the last bar is still forming at now."""

    def __init__(self, n_total=5000, fail_first=False):
        self.calls = []
        self.fail_first = fail_first
        self.start = 0
        self.n_total = n_total

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, dict(params)))
        if self.fail_first and "data-api" in url:
            return Resp(451, {})
        limit = params["limit"]
        end = params.get("endTime")
        last_open = (self.n_total - 1) * MIN_MS
        if end is not None:
            last_open = min(last_open, (end // MIN_MS) * MIN_MS)
        first = max(0, last_open - (limit - 1) * MIN_MS)
        rows = [kline(t) for t in range(first, last_open + 1, MIN_MS)]
        return Resp(200, rows)


NOW = 5000 * MIN_MS - 30_000  # 30s into the last (forming) bar, open = 4999*MIN


def test_fetches_1500_closed_1m_in_two_pages_and_drops_forming():
    fake = FakeBinance()
    c = BinanceClient(("https://data-api.binance.vision/api/v3/klines",), session=fake)
    out = c.closed("1m", 1500, NOW)
    assert len(out) == 1500
    assert out[-1]["t"] == 4998 * MIN_MS  # forming bar 4999 dropped
    assert all(b["ct"] < NOW for b in out)
    assert len(fake.calls) == 2
    assert fake.calls[0][1]["limit"] == 1000
    assert fake.calls[1][1]["limit"] == 502


def test_fallback_to_second_url():
    fake = FakeBinance(fail_first=True)
    c = BinanceClient(("https://data-api.binance.vision/api/v3/klines", "https://api.binance.com/api/v3/klines"),
                      session=fake)
    out = c.closed("1h", 30, NOW)
    assert len(out) == 30
    assert c.last_source.startswith("https://api.binance.com")


def test_all_sources_fail():
    class Bad:
        def get(self, *a, **k):
            raise OSError("down")

    c = BinanceClient(("https://x",), session=Bad())
    with pytest.raises(MarketDataError):
        c.closed("1m", 10, NOW)
