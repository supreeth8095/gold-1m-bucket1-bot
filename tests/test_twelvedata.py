"""Twelve Data XAU/USD feed tests (no network: every HTTP call is faked)."""
import json
from datetime import datetime, timezone

import pytest
import requests
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.market_data import (D1_BARS, H1_BARS, H4_BARS, M1_BARS, BinanceClient, MarketDataError,
                             OandaClient, TwelveDataClient, build_market_client,
                             parse_twelvedata_time, parse_twelvedata_values)
from app.notifier import Notifier
from app.state import StateStore
from app.strategy import DAY_MS, H4_MS, HOUR_MS, MIN_MS
from tests.helpers import make_daily, make_short_setup
from tests.test_api import FakeSession

PERIOD = {"1min": MIN_MS, "1h": HOUR_MS, "4h": H4_MS, "1day": DAY_MS}


def utc_ms(y, mo, d, h=0, mi=0):
    return int(datetime(y, mo, d, h, mi, tzinfo=timezone.utc).timestamp() * 1000)


def td_row(t_ms, o, h, l, c, daily=False):
    dt = datetime.fromtimestamp(t_ms / 1000, tz=timezone.utc)
    stamp = dt.strftime("%Y-%m-%d") if daily else dt.strftime("%Y-%m-%d %H:%M:%S")
    return {"datetime": stamp, "open": "%.5f" % o, "high": "%.5f" % h, "low": "%.5f" % l, "close": "%.5f" % c}


class Resp:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


# ------------------------------------------------------------------ parsing
def test_parse_intraday_and_daily_timestamps_as_utc():
    assert parse_twelvedata_time("2026-12-28 12:59:00") == utc_ms(2026, 12, 28, 12, 59)
    assert parse_twelvedata_time("2026-12-28") == utc_ms(2026, 12, 28)


@pytest.mark.parametrize("interval,period", [("1m", MIN_MS), ("1h", HOUR_MS), ("4h", H4_MS), ("1d", DAY_MS)])
def test_parse_values_shape_and_close_time(interval, period):
    t = utc_ms(2026, 12, 28, 8)
    rows = parse_twelvedata_values([td_row(t, 3597.0, 3598.3, 3596.5, 3597.2, daily=(interval == "1d"))], interval)
    assert len(rows) == 1
    c = rows[0]
    assert set(c) == {"t", "o", "h", "l", "c", "ct"}
    assert c["ct"] == c["t"] + period - 1
    assert (c["o"], c["h"], c["l"], c["c"]) == pytest.approx((3597.0, 3598.3, 3596.5, 3597.2))
    if interval == "1d":
        assert c["t"] == utc_ms(2026, 12, 28)


def test_parse_bad_row_raises_market_data_error():
    with pytest.raises(MarketDataError, match="could not read"):
        parse_twelvedata_values([{"datetime": "2026-12-28 10:00:00", "open": "1"}], "1m")


# ------------------------------------------------------------------ client
class FakeTD:
    """Continuous series per interval; the newest candle is still forming. Records every call."""

    def __init__(self, status=200, payload=None, raise_exc=None):
        self.calls = []
        self.status = status
        self.payload = payload
        self.raise_exc = raise_exc
        self.now = utc_ms(2026, 12, 28, 13, 5) + 20_000   # Monday 13:05:20 UTC

    def get(self, url, params=None, timeout=None):
        self.calls.append({"url": url, "params": dict(params)})
        if self.raise_exc:
            raise self.raise_exc
        if self.payload is not None or self.status != 200:
            return Resp(self.status, self.payload if self.payload is not None else {})
        period = PERIOD[params["interval"]]
        forming = (self.now // period) * period
        n = params["outputsize"]
        rows = [td_row(forming - k * period, 2000, 2001, 1999, 2000.5, daily=(params["interval"] == "1day"))
                for k in range(n - 1, -1, -1)]
        return Resp(200, {"meta": {"symbol": params["symbol"]}, "values": rows, "status": "ok"})

    def intervals(self):
        return [c["params"]["interval"] for c in self.calls]


def test_request_shape_interval_mapping_and_closed_only():
    fake = FakeTD()
    c = TwelveDataClient("key-123", session=fake)
    for interval, td in (("1m", "1min"), ("1h", "1h"), ("4h", "4h"), ("1d", "1day")):
        out = c.closed(interval, 40, fake.now)
        call = fake.calls[-1]
        assert call["url"] == "https://api.twelvedata.com/time_series"
        p = call["params"]
        assert p["symbol"] == "XAU/USD" and p["interval"] == td
        assert p["outputsize"] == 41 and p["timezone"] == "UTC" and p["order"] == "ASC"
        assert p["apikey"] == "key-123"
        assert len(out) == 40
        period = PERIOD[td]
        assert all(b["t"] + period <= fake.now for b in out)       # no forming bar
        assert out[-1]["t"] == (fake.now // period) * period - period


def test_forming_candle_dropped_even_if_returned_and_desc_order_sorted():
    now = utc_ms(2026, 12, 28, 13, 5) + 30_000
    cur = (now // MIN_MS) * MIN_MS
    rows = [td_row(cur - 2 * MIN_MS, 1, 2, 0.5, 1.5), td_row(cur - MIN_MS, 1, 2, 0.5, 1.5),
            td_row(cur, 1, 2, 0.5, 1.5)]
    fake = FakeTD(payload={"values": list(reversed(rows)), "status": "ok"})
    out = TwelveDataClient("k", session=fake).closed("1m", 10, now)
    assert [b["t"] for b in out] == [cur - 2 * MIN_MS, cur - MIN_MS]
    # exactly at the close boundary the bar counts as closed
    out = TwelveDataClient("k", session=fake).closed("1m", 10, cur + MIN_MS)
    assert out[-1]["t"] == cur


def test_custom_base_url_and_symbol():
    fake = FakeTD()
    c = TwelveDataClient("k", symbol="XAU/USD", base_url="https://example.test/", session=fake)
    c.closed("1m", 5, fake.now)
    assert fake.calls[0]["url"] == "https://example.test/time_series"


def test_fetch_all_counts_and_credit_count():
    fake = FakeTD()
    counted = []
    c = TwelveDataClient("k", session=fake, on_call=lambda: counted.append(1))
    d = c.fetch_all(fake.now)
    assert len(d["m1"]) == M1_BARS and len(d["h1"]) == H1_BARS
    assert len(d["h4"]) == H4_BARS and len(d["d1"]) == D1_BARS
    assert fake.intervals() == ["1min", "1h", "4h", "1day"]
    assert len(counted) == 4
    assert fake.calls[0]["params"]["outputsize"] == M1_BARS + 1


# ------------------------------------------------------------------ cache
def test_htf_cache_hits_within_bucket_and_refresh_on_rollover():
    fake = FakeTD()
    c = TwelveDataClient("k", session=fake)
    t0 = utc_ms(2026, 12, 28, 13, 5)
    c.fetch_all(t0)
    assert len(fake.calls) == 4
    # same hour: only 1m is fetched again
    fake.now = t0 + 10 * MIN_MS
    c.fetch_all(fake.now)
    assert fake.intervals()[4:] == ["1min"]
    # next hour: 1h refreshes, 4h (12:00-16:00 bucket) and 1d stay cached
    fake.now = utc_ms(2026, 12, 28, 14, 1)
    c.fetch_all(fake.now)
    assert fake.intervals()[5:] == ["1min", "1h"]
    # next 4h bucket (16:00): 1h and 4h refresh, 1d stays
    fake.now = utc_ms(2026, 12, 28, 16, 1)
    c.fetch_all(fake.now)
    assert fake.intervals()[7:] == ["1min", "1h", "4h"]
    # next UTC day: everything refreshes
    fake.now = utc_ms(2026, 12, 29, 8, 1)
    c.fetch_all(fake.now)
    assert fake.intervals()[10:] == ["1min", "1h", "4h", "1day"]
    assert c.cache_hits > 0


def test_cached_rows_never_include_unclosed_bar():
    fake = FakeTD()
    c = TwelveDataClient("k", session=fake)
    t0 = utc_ms(2026, 12, 28, 13, 5)
    h1 = c.closed("1h", H1_BARS, t0)
    again = c.closed("1h", H1_BARS, t0 + MIN_MS)
    assert [b["t"] for b in again] == [b["t"] for b in h1]
    assert len(fake.calls) == 1


# ------------------------------------------------------------------ errors
def test_error_payload_raises_descriptive_error():
    fake = FakeTD(status=200, payload={"code": 401, "message": "Invalid API key", "status": "error"})
    with pytest.raises(MarketDataError) as e:
        TwelveDataClient("bad-key", session=fake).closed("1m", 5, fake.now)
    msg = str(e.value)
    assert "Twelve Data error" in msg and "401" in msg and "Invalid API key" in msg
    assert "TWELVEDATA_API_KEY" in msg and "bad-key" not in msg
    assert len(fake.calls) == 1


def test_rate_limit_error_mentions_credit_limit():
    fake = FakeTD(status=429, payload={"code": 429, "message": "You have run out of API credits", "status": "error"})
    with pytest.raises(MarketDataError, match="credit limit"):
        TwelveDataClient("k", session=fake).closed("1m", 5, fake.now)


def test_missing_key_makes_no_request():
    fake = FakeTD()
    with pytest.raises(MarketDataError, match="TWELVEDATA_API_KEY is missing"):
        TwelveDataClient("", session=fake).closed("1m", 5, fake.now)
    assert fake.calls == []


def test_network_error_key_not_leaked():
    fake = FakeTD(raise_exc=requests.ConnectionError("boom secret-key-xyz"))
    with pytest.raises(MarketDataError) as e:
        TwelveDataClient("secret-key-xyz", session=fake).closed("1m", 5, fake.now)
    assert "Twelve Data candles unavailable" in str(e.value)
    assert "secret-key-xyz" not in str(e.value)
    assert len(fake.calls) == 2


# ------------------------------------------------------------------ config / selection
def test_config_feed_selection_and_defaults():
    assert Settings.from_env({}).data_provider == "binance"
    assert Settings.from_env({}).min_scan_interval_seconds == 0
    s = Settings.from_env({"DATA_FEED": "twelvedata", "TWELVEDATA_API_KEY": "abc"})
    assert s.data_provider == "twelvedata" and s.symbol == "XAU/USD"
    assert s.min_scan_interval_seconds == 110
    assert s.twelvedata_base_url == "https://api.twelvedata.com"
    assert Settings.from_env({"DATA_PROVIDER": "twelvedata"}).data_provider == "twelvedata"
    s = Settings.from_env({"DATA_FEED": "twelvedata", "MIN_SCAN_INTERVAL_SECONDS": "60"})
    assert s.min_scan_interval_seconds == 60
    s = Settings.from_env({"DATA_FEED": "binance", "TWELVEDATA_API_KEY": "abc", "OANDA_API_TOKEN": "x"})
    assert s.data_provider == "binance" and s.min_scan_interval_seconds == 0
    s = Settings.from_env({"DATA_FEED": "oanda", "OANDA_API_TOKEN": "x"})
    assert s.data_provider == "oanda" and s.symbol == "XAU_USD"
    # a Twelve Data key alone does not change the old automatic behaviour
    assert Settings.from_env({"TWELVEDATA_API_KEY": "abc"}).data_provider == "binance"
    s = Settings.from_env({"DATA_FEED": "twelvedata", "TWELVEDATA_SYMBOL": "XAU/EUR"})
    assert s.symbol == "XAU/EUR"


def test_build_market_client_types():
    assert isinstance(build_market_client(Settings.from_env({})), BinanceClient)
    assert isinstance(build_market_client(Settings.from_env({"OANDA_API_TOKEN": "a"})), OandaClient)
    c = build_market_client(Settings.from_env({"DATA_FEED": "twelvedata", "TWELVEDATA_API_KEY": "a"}))
    assert isinstance(c, TwelveDataClient) and c.provider == "twelvedata"


# ------------------------------------------------------------------ app endpoints
class SetupTD:
    """Serves the synthetic SHORT setup candles (helpers) as Twelve Data payloads."""

    def __init__(self):
        m1, h1, h4 = make_short_setup()
        self.data = {"1min": m1, "1h": h1, "4h": h4, "1day": make_daily("DOWN")}
        self.calls = []
        self.error = None

    def get(self, url, params=None, timeout=None):
        self.calls.append(params["interval"])
        if self.error:
            return Resp(200, self.error)
        rows = self.data[params["interval"]][-params["outputsize"]:]
        period = PERIOD[params["interval"]]
        daily = params["interval"] == "1day"
        vals = [td_row(b["t"], b["o"], b["h"], b["l"], b["c"], daily) for b in rows]
        last = rows[-1]
        vals.append(td_row(last["t"] + period, last["c"], last["c"], last["c"], last["c"], daily))
        return Resp(200, {"values": vals, "status": "ok"})


def build_td_app(tmp_path, fake, **extra):
    env = {"STATE_FILE": str(tmp_path / "state.json"), "NTFY_TOPIC": "unit-test-topic",
           "DATA_FEED": "twelvedata", "TWELVEDATA_API_KEY": "td-secret-key", "RANGE_NOTIFY_REGIME": "false"}
    env.update(extra)
    settings = Settings.from_env(env)
    client = TwelveDataClient(settings.twelvedata_api_key, settings.twelvedata_symbol, session=fake)
    session = FakeSession()
    notifier = Notifier(settings.ntfy_base_url, settings.ntfy_topic, settings.dry_run, session=session)
    store = StateStore(settings.state_file, settings.account_balance)
    return TestClient(create_app(settings, client=client, notifier=notifier, store=store)), session, store, client


def setup_now(fake):
    return fake.data["1min"][-1]["t"] + MIN_MS + 2000


def test_health_shows_twelvedata_and_credit_counter(tmp_path, monkeypatch):
    fake = SetupTD()
    tc, _, store, _ = build_td_app(tmp_path, fake)
    monkeypatch.setattr("app.scanner.now_ms", lambda: setup_now(fake))
    for path in ("/", "/health"):
        j = tc.get(path).json()
        assert j["data_provider"] == "twelvedata" and j["symbol"] == "XAU/USD"
        assert j["twelvedata_api_key_set"] is True
        assert j["api_daily_limit"] == 800 and j["api_calls_today"] == 0
        assert j["min_scan_interval_seconds"] == 110
        assert "td-secret-key" not in json.dumps(j)
    assert tc.get("/scan").json()["status"] == "ok"
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    j = tc.get("/health").json()
    assert j["api_calls_today"] == 4
    assert store.api_calls_today(today) == 4
    # counter survives a restart (persisted in the state file)
    assert StateStore(store.path).api_calls_today(today) == 4
    assert store.api_calls_today("1999-01-01") == 0


def test_scan_end_to_end_fires_v2_short(tmp_path, monkeypatch):
    fake = SetupTD()
    tc, session, store, _ = build_td_app(tmp_path, fake)
    m1 = fake.data["1min"]
    monkeypatch.setattr("app.scanner.now_ms", lambda: setup_now(fake))
    r = tc.get("/scan")
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["data_provider"] == "twelvedata" and j["symbol"] == "XAU/USD"
    assert j["candles"]["m1_closed"] == len(fake.data["1min"])
    assert j["price"] == pytest.approx(m1[-1]["c"])
    assert j["signal_fired"] is True, j
    assert j["active_trade"]["side"] == "SHORT"
    posts = [json.loads(p["data"]) for p in session.posts]
    assert len(posts) == 1 and posts[0]["title"] == "\U0001F534 SELL \u2014 Trade 1 of 08-12-26"


def test_throttle_and_force_bypass(tmp_path, monkeypatch):
    fake = SetupTD()
    tc, _, store, _ = build_td_app(tmp_path, fake)
    t = [setup_now(fake)]
    monkeypatch.setattr("app.scanner.now_ms", lambda: t[0])
    assert tc.get("/scan").json()["status"] == "ok"
    n = len(fake.calls)
    t[0] += 60_000
    r = tc.get("/scan")
    assert r.status_code == 200
    j = r.json()
    assert j["status"] == "throttled" and 45 <= j["next_scan_in_sec"] <= 50
    assert len(fake.calls) == n
    t[0] += 20_000
    assert tc.post("/scan?force=1").json()["status"] in ("ok", "already_scanned_this_minute")
    assert len(fake.calls) > n
    n = len(fake.calls)
    t[0] += 111_000
    assert tc.get("/scan").json()["status"] in ("ok", "already_scanned_this_minute")
    assert len(fake.calls) > n


def test_weekend_and_asia_skip_when_flat_costs_no_credits(tmp_path, monkeypatch):
    fake = SetupTD()
    tc, _, store, _ = build_td_app(tmp_path, fake)
    for now, reason in ((utc_ms(2026, 12, 26, 14), "weekend"),        # Saturday
                        (utc_ms(2026, 12, 27, 14), "weekend"),        # Sunday
                        (utc_ms(2026, 12, 28, 3, 30), "asia_session")):
        monkeypatch.setattr("app.scanner.now_ms", lambda now=now: now)
        j = tc.get("/scan").json()
        assert j["status"] == "skipped" and j["reason"] == reason
    assert fake.calls == []
    assert tc.get("/health").json()["api_calls_today"] == 0


def test_open_trade_during_asia_is_monitored_at_relaxed_interval(tmp_path, monkeypatch):
    fake = SetupTD()
    tc, _, store, _ = build_td_app(tmp_path, fake)
    m1 = fake.data["1min"]
    last = m1[-1]
    from app.strategy import new_trade_state
    store.state["active_trade"] = new_trade_state("SHORT", last["c"], last["c"] + 10.0, last["t"] - 60 * MIN_MS)
    t = [utc_ms(2026, 12, 28, 3, 0)]
    monkeypatch.setattr("app.scanner.now_ms", lambda: t[0])
    j = tc.get("/scan").json()
    assert j["status"] in ("ok", "already_scanned_this_minute"), j
    assert len(fake.calls) > 0
    n = len(fake.calls)
    t[0] += 120_000
    j = tc.get("/scan").json()
    assert j["status"] == "throttled" and j["min_scan_interval_seconds"] == 300
    assert len(fake.calls) == n
    t[0] += 181_000
    assert tc.get("/scan").json()["status"] in ("ok", "already_scanned_this_minute")
    assert len(fake.calls) > n


def test_scan_error_returns_502(tmp_path, monkeypatch):
    fake = SetupTD()
    fake.error = {"code": 401, "message": "Invalid API key", "status": "error"}
    tc, session, _, _ = build_td_app(tmp_path, fake)
    monkeypatch.setattr("app.scanner.now_ms", lambda: setup_now(fake))
    r = tc.get("/scan")
    assert r.status_code == 502 and r.json()["status"] == "data_error"
    assert "TWELVEDATA_API_KEY" in r.json()["error"]
    assert session.posts == []


def test_binance_and_oanda_are_not_gated(tmp_path, monkeypatch):
    env = {"STATE_FILE": str(tmp_path / "s.json")}
    s = Settings.from_env(env)
    app = create_app(s, client=object(), notifier=Notifier(s.ntfy_base_url, s.ntfy_topic, True, session=FakeSession()),
                     store=StateStore(s.state_file, s.account_balance))
    sc = app.state.scanner
    assert sc._gate(utc_ms(2026, 12, 26, 3), False) is None
    j = TestClient(app).get("/health").json()
    assert "api_calls_today" not in j
