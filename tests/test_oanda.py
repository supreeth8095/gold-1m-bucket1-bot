"""OANDA v20 XAU_USD feed tests (no network: every HTTP call is faked)."""
import json

import pytest
import requests
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.market_data import (D1_BARS, H1_BARS, H4_BARS, M1_BARS, MarketDataError, OandaClient,
                             build_market_client, parse_oanda_candles)
from app.notifier import Notifier
from app.state import StateStore
from app.strategy import DAY_MS, H4_MS, HOUR_MS, MIN_MS
from tests.helpers import make_daily, make_short_setup
from tests.test_api import FakeSession

PERIOD = {"M1": MIN_MS, "H1": HOUR_MS, "H4": H4_MS, "D": DAY_MS}


def ocandle(t_ms, o, h, l, c, complete=True, spread=0.4):
    """OANDA candle with bid/mid/ask; mid = bid + spread/2, ask = bid + spread."""
    def px(off):
        return {"o": "%.3f" % (o + off), "h": "%.3f" % (h + off), "l": "%.3f" % (l + off), "c": "%.3f" % (c + off)}
    return {"complete": complete, "volume": 10, "time": "%.9f" % (t_ms / 1000.0),
            "bid": px(0.0), "mid": px(spread / 2), "ask": px(spread)}


class Resp:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


# ------------------------------------------------------------------ parsing
def test_parse_bid_mid_ask_and_timestamps():
    t = 1_797_000_000_000
    rows = [ocandle(t, 3597.0, 3598.3, 3596.5, 3597.2)]
    for price, off in (("B", 0.0), ("M", 0.2), ("A", 0.4)):
        out = parse_oanda_candles(rows, "1m", price)
        assert len(out) == 1
        c = out[0]
        assert c["t"] == t and c["ct"] == t + MIN_MS - 1
        assert c["o"] == pytest.approx(3597.0 + off)
        assert c["h"] == pytest.approx(3598.3 + off)
        assert c["l"] == pytest.approx(3596.5 + off)
        assert c["c"] == pytest.approx(3597.2 + off)
        assert set(c) == {"t", "o", "h", "l", "c", "ct"}


def test_parse_skips_incomplete_candles_and_sets_close_time_per_interval():
    t = 1_797_000_000_000 - (1_797_000_000_000 % DAY_MS)
    for interval, period in (("1m", MIN_MS), ("1h", HOUR_MS), ("4h", H4_MS), ("1d", DAY_MS)):
        rows = [ocandle(t, 1, 2, 0.5, 1.5), ocandle(t + period, 1, 2, 0.5, 1.5, complete=False),
                {"time": "%.9f" % ((t + 2 * period) / 1000), "bid": {"o": "1", "h": "1", "l": "1", "c": "1"}}]
        out = parse_oanda_candles(rows, interval, "B")
        assert [c["t"] for c in out] == [t]
        assert out[0]["ct"] == t + period - 1


# ------------------------------------------------------------------ client requests
class FakeOanda:
    """Serves continuous candle series per granularity; the newest candle is still forming."""

    def __init__(self, status=200, payload=None, raise_exc=None):
        self.calls = []
        self.status = status
        self.payload = payload
        self.raise_exc = raise_exc

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append({"url": url, "params": dict(params), "headers": dict(headers or {})})
        if self.raise_exc:
            raise self.raise_exc
        if self.status != 200:
            return Resp(self.status, self.payload if self.payload is not None else {"errorMessage": "x"})
        period = PERIOD[params["granularity"]]
        now = FakeOanda.now
        forming_open = (now // period) * period
        n = params["count"]
        rows = []
        for k in range(n - 1, -1, -1):
            t = forming_open - k * period
            rows.append(ocandle(t, 2000, 2001, 1999, 2000.5, complete=(k != 0)))
        return Resp(200, {"instrument": "XAU_USD", "granularity": params["granularity"], "candles": rows})


FakeOanda.now = 1_797_012_345_000


def test_request_shape_headers_and_closed_only():
    fake = FakeOanda()
    c = OandaClient("tok-123", "practice", session=fake)
    now = FakeOanda.now
    out = c.closed("1m", M1_BARS, now)
    call = fake.calls[0]
    assert call["url"] == "https://api-fxpractice.oanda.com/v3/instruments/XAU_USD/candles"
    assert call["headers"]["Authorization"] == "Bearer tok-123"
    assert call["headers"]["Accept-Datetime-Format"] == "UNIX"
    p = call["params"]
    assert p["granularity"] == "M1" and p["price"] == "B"
    assert p["count"] == M1_BARS + 1
    assert p["dailyAlignment"] == 0 and p["alignmentTimezone"] == "UTC"
    assert len(out) == M1_BARS
    assert all(b["ct"] < now for b in out)
    assert out[-1]["t"] == (now // MIN_MS) * MIN_MS - MIN_MS  # forming minute dropped


def test_granularity_mapping_live_env_and_count_cap():
    fake = FakeOanda()
    c = OandaClient("tok", "live", instrument="XAU_USD", price="M", session=fake)
    for interval, gran in (("1m", "M1"), ("1h", "H1"), ("4h", "H4"), ("1d", "D")):
        c.closed(interval, 50, FakeOanda.now)
        assert fake.calls[-1]["params"]["granularity"] == gran
        assert fake.calls[-1]["params"]["count"] == 51
        assert fake.calls[-1]["params"]["price"] == "M"
    assert fake.calls[-1]["url"].startswith("https://api-fxtrade.oanda.com/")
    c.closed("1m", 6000, FakeOanda.now)
    assert fake.calls[-1]["params"]["count"] == 5000


def test_fetch_all_counts():
    fake = FakeOanda()
    c = OandaClient("tok", session=fake)
    d = c.fetch_all(FakeOanda.now)
    assert len(d["m1"]) == M1_BARS and len(d["h1"]) == H1_BARS
    assert len(d["h4"]) == H4_BARS and len(d["d1"]) == D1_BARS
    assert d["source"].endswith("/v3/instruments/XAU_USD/candles")


# ------------------------------------------------------------------ errors
def test_missing_token_error_is_clear_and_makes_no_request():
    fake = FakeOanda()
    c = OandaClient("", "practice", session=fake)
    with pytest.raises(MarketDataError) as e:
        c.closed("1m", 10, FakeOanda.now)
    assert "OANDA_API_TOKEN is missing" in str(e.value)
    assert fake.calls == []


@pytest.mark.parametrize("code", [401, 403])
def test_401_403_error_mentions_token_and_env(code):
    fake = FakeOanda(status=code)
    c = OandaClient("bad-token", "live", session=fake)
    with pytest.raises(MarketDataError) as e:
        c.closed("1m", 10, FakeOanda.now)
    msg = str(e.value)
    assert "HTTP %d" % code in msg and "OANDA_API_TOKEN" in msg and "OANDA_ENV=live" in msg
    assert "bad-token" not in msg
    assert len(fake.calls) == 1  # no pointless retry on auth errors


def test_network_error_message_and_token_not_leaked():
    fake = FakeOanda(raise_exc=requests.ConnectionError("cannot reach host (secret-tok)"))
    c = OandaClient("secret-tok", session=fake)
    with pytest.raises(MarketDataError) as e:
        c.closed("1m", 10, FakeOanda.now)
    assert "OANDA candles unavailable" in str(e.value)
    assert "secret-tok" not in str(e.value)
    assert len(fake.calls) == 2


def test_bad_env_or_price_setting():
    with pytest.raises(MarketDataError, match="OANDA_ENV"):
        OandaClient("tok", "demo", session=FakeOanda()).closed("1m", 5, FakeOanda.now)
    with pytest.raises(MarketDataError, match="OANDA_PRICE"):
        OandaClient("tok", "practice", price="X", session=FakeOanda()).closed("1m", 5, FakeOanda.now)


# ------------------------------------------------------------------ provider selection
def test_auto_provider_selection():
    assert Settings.from_env({}).data_provider == "binance"
    assert Settings.from_env({}).symbol == "PAXGUSDT"
    s = Settings.from_env({"OANDA_API_TOKEN": "abc"})
    assert s.data_provider == "oanda" and s.symbol == "XAU_USD"
    assert Settings.from_env({"OANDA_API_TOKEN": "   "}).data_provider == "binance"
    s = Settings.from_env({"DATA_PROVIDER": "binance", "OANDA_API_TOKEN": "abc"})
    assert s.data_provider == "binance" and s.symbol == "PAXGUSDT"
    s = Settings.from_env({"DATA_PROVIDER": "OANDA"})
    assert s.data_provider == "oanda" and s.symbol == "XAU_USD"
    s = Settings.from_env({"OANDA_API_TOKEN": "abc", "OANDA_INSTRUMENT": "XAG_USD"})
    assert s.symbol == "XAG_USD"
    s = Settings.from_env({"OANDA_API_TOKEN": "abc", "OANDA_ENV": "Live", "OANDA_PRICE": "m"})
    assert s.oanda_env == "live" and s.oanda_price == "M"


def test_build_market_client_types():
    from app.market_data import BinanceClient
    assert isinstance(build_market_client(Settings.from_env({})), BinanceClient)
    c = build_market_client(Settings.from_env({"OANDA_API_TOKEN": "abc"}))
    assert isinstance(c, OandaClient) and c.provider == "oanda"


# ------------------------------------------------------------------ app endpoints
def to_oanda(candles, period):
    return [ocandle(b["t"], b["o"], b["h"], b["l"], b["c"]) for b in candles]


class SetupOanda:
    """Returns the synthetic SHORT setup candles (helpers) as OANDA payloads."""

    def __init__(self):
        m1, h1, h4 = make_short_setup()
        self.data = {"M1": m1, "H1": h1, "H4": h4, "D": make_daily("DOWN")}
        self.calls = []
        self.fail_status = None

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append(params["granularity"])
        if self.fail_status:
            return Resp(self.fail_status, {})
        rows = self.data[params["granularity"]][-params["count"]:]
        period = PERIOD[params["granularity"]]
        candles = to_oanda(rows, period)
        last = rows[-1]
        candles.append(ocandle(last["t"] + period, last["c"], last["c"], last["c"], last["c"], complete=False))
        return Resp(200, {"candles": candles})


def build_oanda_app(tmp_path, fake, **env_extra):
    env = {"STATE_FILE": str(tmp_path / "state.json"), "NTFY_TOPIC": "unit-test-topic",
           "OANDA_API_TOKEN": "practice-token", "RANGE_NOTIFY_REGIME": "false"}
    env.update(env_extra)
    settings = Settings.from_env(env)
    client = OandaClient(settings.oanda_api_token, settings.oanda_env, settings.oanda_instrument,
                         settings.oanda_price, session=fake)
    session = FakeSession()
    notifier = Notifier(settings.ntfy_base_url, settings.ntfy_topic, settings.dry_run, session=session)
    store = StateStore(settings.state_file, settings.account_balance)
    return TestClient(create_app(settings, client=client, notifier=notifier, store=store)), session, store


def test_health_and_root_show_provider(tmp_path):
    tc, *_ = build_oanda_app(tmp_path, SetupOanda())
    for path in ("/", "/health"):
        j = tc.get(path).json()
        assert j["data_provider"] == "oanda"
        assert j["symbol"] == "XAU_USD"
        assert j["oanda_env"] == "practice"
        assert j["oanda_token_set"] is True
        assert "practice-token" not in json.dumps(j)

    env = {"STATE_FILE": str(tmp_path / "b.json")}
    s = Settings.from_env(env)
    app = create_app(s, client=object(), notifier=Notifier(s.ntfy_base_url, s.ntfy_topic, True, session=FakeSession()),
                     store=StateStore(s.state_file, s.account_balance))
    j = TestClient(app).get("/health").json()
    assert j["data_provider"] == "binance" and j["symbol"] == "PAXGUSDT"
    assert "oanda_env" not in j


def test_scan_end_to_end_with_mocked_oanda_fires_v2_short(tmp_path, monkeypatch):
    fake = SetupOanda()
    tc, session, store = build_oanda_app(tmp_path, fake)
    m1 = fake.data["M1"]
    monkeypatch.setattr("app.scanner.now_ms", lambda: m1[-1]["t"] + MIN_MS + 2000)
    r = tc.get("/scan")
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["data_provider"] == "oanda" and j["symbol"] == "XAU_USD"
    assert sorted(set(fake.calls)) == ["D", "H1", "H4", "M1"]
    assert j["candles"]["m1_closed"] == len(fake.data["M1"])  # fake has fewer bars than M1_BARS
    assert j["latest_closed_1m_utc"] is not None and j["price"] == pytest.approx(m1[-1]["c"])
    assert j["signal_fired"] is True, j
    assert j["daily_trend"] == "BEARISH"
    tr = j["active_trade"]
    assert tr["side"] == "SHORT"
    assert tr["level"] == pytest.approx(2010.0)
    assert tr["initial_sl"] == pytest.approx(2010 * 1.0018)
    posts = [json.loads(p["data"]) for p in session.posts]
    assert len(posts) == 1
    assert posts[0]["title"] == "🔴 SELL — Trade 1 of 08-12-26"


def test_scan_with_oanda_401_returns_502_with_clear_error(tmp_path, monkeypatch):
    fake = SetupOanda()
    fake.fail_status = 401
    tc, session, store = build_oanda_app(tmp_path, fake)
    r = tc.get("/scan")
    assert r.status_code == 502
    assert r.json()["status"] == "data_error"
    assert "OANDA_API_TOKEN" in r.json()["error"]
    assert session.posts == []


def test_default_app_client_is_oanda_when_token_set(tmp_path, monkeypatch):
    monkeypatch.setenv("STATE_FILE", str(tmp_path / "s.json"))
    monkeypatch.setenv("OANDA_API_TOKEN", "abc")
    monkeypatch.delenv("DATA_PROVIDER", raising=False)
    app = create_app()
    assert isinstance(app.state.scanner.client, OandaClient)
    monkeypatch.delenv("OANDA_API_TOKEN")
    app = create_app()
    from app.market_data import BinanceClient
    assert isinstance(app.state.scanner.client, BinanceClient)
