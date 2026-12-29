"""Daily loss cap: losses are counted on the UTC day the trade closes."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from app.config import Settings
from app.state import StateStore
from app.strategy import DAY_MS, MIN_MS, iso, new_trade_state
from tests.helpers import bar, shift
from tests.test_api import build, json_posts
from tests.test_twelvedata import SetupTD, build_td_app, setup_now

PAUSE = "Paused till 00:00 UTC (2 losses)"


def dt(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


class Env:
    def __init__(self, tmp_path, monkeypatch, **extra):
        self.fake = SetupTD()
        self.tc, self.session, self.store, self.client = build_td_app(tmp_path, self.fake, **extra)
        self.scanner = self.tc.app.state.scanner
        self.monkeypatch = monkeypatch
        self.now = setup_now(self.fake)
        monkeypatch.setattr("app.scanner.now_ms", lambda: self.now)
        monkeypatch.setattr("app.main.now_ms", lambda: self.now)

    @property
    def m1(self):
        return self.fake.data["1min"]

    def open_trade_closing_now(self, outcome="loss", opened=None):
        """Open a trade that the newest candle closes as a loss, win or breakeven."""
        last = self.m1[-1]
        start = last["t"] if opened is None else opened
        if outcome == "loss":
            tr = new_trade_state("LONG", 2005.0, 2004.0, start)
            last.update(o=2005.0, h=max(last["h"], 2005.0), l=min(last["l"], 2003.0))
        else:
            # Short with a trailing stop at 2006; the newest candle's high reaches it.
            entry = 2010.0 if outcome == "win" else 2006.0 + self.scanner.s.spread_usd
            tr = new_trade_state("SHORT", entry, 2020.0, start)
            tr.update(trail_active=True, current_sl=2006.0, best_price=2005.0)
            last.update(o=2005.5, h=max(last["h"], 2006.6))
        self.store.state["active_trade"] = tr
        return tr

    def scan(self, path="/scan"):
        r = self.tc.get(path)
        assert r.status_code == 200, r.text
        return r.json()

    def close_messages(self):
        return [p["message"] for p in json_posts(self.session) if "CLOSED" in p["title"]]

    def next_bar(self):
        last = self.m1[-1]
        self.m1.append(bar(last["t"] + MIN_MS, 2003.5, 2004.0, 2003.0, 2003.5))
        self.now = setup_now(self.fake)

    def next_day(self):
        for key in self.fake.data:
            self.fake.data[key] = shift(self.fake.data[key], DAY_MS)
        self.now = setup_now(self.fake)


@pytest.fixture
def make_env(tmp_path, monkeypatch):
    return lambda **extra: Env(tmp_path, monkeypatch, **extra)


def seed(store, when, n):
    for _ in range(n):
        store.record_closed_trade_outcome(dt(when) if isinstance(when, int) else when, -1.0)


def test_config_default_and_overrides():
    assert Settings().max_daily_losses == 2
    assert Settings.from_env({}).max_daily_losses == 2
    assert Settings.from_env({"MAX_DAILY_LOSSES": ""}).max_daily_losses == 2
    assert Settings.from_env({"MAX_DAILY_LOSSES": "0"}).max_daily_losses == 0
    assert Settings.from_env({"MAX_DAILY_LOSSES": "3"}).max_daily_losses == 3
    assert Settings.from_env({"MAX_DAILY_LOSSES": "bad"}).max_daily_losses == 2
    assert Settings.from_env({"MAX_DAILY_LOSSES": "-1"}).max_daily_losses == 2


def test_state_persists_and_old_state_is_compatible(tmp_path):
    path = tmp_path / "state.json"
    store = StateStore(str(path))
    assert store.state["daily_losses_count"] == 0
    store.save()
    old = json.loads(path.read_text())
    old.pop("daily_losses_date_utc")
    old.pop("daily_losses_count")
    old["balance"] = 5100.0
    path.write_text(json.dumps(old))

    store = StateStore(str(path))
    t = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)
    assert store.get_daily_losses(t) == 0
    assert store.state["balance"] == 5100.0
    store.record_closed_trade_outcome(t, -1.0)
    store.record_closed_trade_outcome(t, 2.0)
    store.record_closed_trade_outcome(t, 0.0)
    assert store.get_daily_losses(t) == 1
    saved = json.loads(path.read_text())
    assert saved["daily_losses_date_utc"] == "2026-12-28"
    assert saved["daily_losses_count"] == 1

    store = StateStore(str(path))
    store.record_closed_trade_outcome(t + timedelta(hours=1), -0.5)
    assert store.get_daily_losses(t) == 2
    tomorrow = t + timedelta(days=1)
    assert store.get_daily_losses(tomorrow) == 0
    store.record_closed_trade_outcome(tomorrow, -1.0)
    assert store.state["daily_losses_date_utc"] == "2026-12-29"
    assert store.state["daily_losses_count"] == 1


def test_state_uses_utc_not_local_timezone(tmp_path):
    store = StateStore(str(tmp_path / "state.json"))
    ist = timezone(timedelta(hours=5, minutes=30))
    # 02:00 IST on Dec 29 is still Dec 28 in UTC.
    store.record_closed_trade_outcome(datetime(2026, 12, 29, 2, 0, tzinfo=ist), -1)
    assert store.state["daily_losses_date_utc"] == "2026-12-28"


def test_first_loss_allows_new_entry_on_same_scan(make_env):
    e = make_env()
    e.open_trade_closing_now("loss")
    j = e.scan()
    assert e.store.state["last_closed_trade"]["net_r"] < 0
    assert e.store.state["daily_losses_count"] == 1
    assert j["signal_fired"] is True, j
    assert e.store.state["active_trade"] is not None
    assert all("Daily cap hit" not in m for m in e.close_messages())


def test_second_loss_blocks_same_scan_and_later_scans_use_no_credits(make_env):
    e = make_env()
    seed(e.store, e.now, 1)
    e.open_trade_closing_now("loss")
    j = e.scan()

    assert e.store.state["closed_trades_count"] == 1
    assert e.store.state["daily_losses_count"] == 2
    assert e.store.state["active_trade"] is None
    assert j["signal_fired"] is False
    assert any(ev["event"] == "v2_skipped_daily_loss_cap" for ev in j["events"])
    assert j["daily_loss_cap_hit"] is True
    saved = json.loads(open(e.store.path).read())
    assert saved["daily_losses_count"] == 2
    assert PAUSE in e.close_messages()[-1]

    calls = len(e.fake.calls)
    credits = dict(e.store.state["api_usage"])
    e.now += 120_000
    for path in ("/scan", "/scan?force=1"):
        blocked = e.scan(path)
        assert blocked["status"] == "daily_loss_cap_reached"
        assert blocked["daily_losses_today"] == 2
        assert blocked["max_daily_losses"] == 2
        assert blocked["api_calls_made"] == 0
        assert blocked["note"] == "Daily loss cap reached (2/2 losses closed today) — paused until 00:00 UTC."
    r = e.tc.post("/scan")
    assert r.status_code == 200 and r.json()["status"] == "daily_loss_cap_reached"
    assert len(e.fake.calls) == calls
    assert e.store.state["api_usage"] == credits


def test_two_actual_losses_stop_the_day(make_env):
    e = make_env()
    # First loss, and the same candle creates a new trade.
    e.open_trade_closing_now("loss")
    assert e.scan()["signal_fired"] is True
    tr = e.store.state["active_trade"]
    assert tr["side"] == "SHORT"
    e.m1.append(bar(e.m1[-1]["t"] + 2 * MIN_MS, tr["entry"], tr["initial_sl"] + 1,
                    tr["entry"], tr["initial_sl"]))
    e.now = setup_now(e.fake)
    j = e.scan()
    assert e.store.state["closed_trades_count"] == 2
    assert j["daily_losses_today"] == 2
    assert e.store.state["active_trade"] is None
    calls = len(e.fake.calls)
    e.now += 120_000
    assert e.scan()["status"] == "daily_loss_cap_reached"
    assert len(e.fake.calls) == calls


@pytest.mark.parametrize("outcome", ["win", "breakeven"])
def test_winning_and_breakeven_trades_do_not_count(make_env, outcome):
    e = make_env(SPREAD_USD="0.5")
    seed(e.store, e.now, 1)
    e.open_trade_closing_now(outcome)
    j = e.scan()
    closed = e.store.state["last_closed_trade"]
    assert closed is not None, j
    if outcome == "win":
        assert closed["net_r"] > 0
    else:
        assert closed["net_r"] == pytest.approx(0.0, abs=1e-9)
    assert e.store.get_daily_losses(dt(e.now)) == 1
    assert j["signal_fired"] is True, j
    assert "Daily cap hit" not in e.close_messages()[-1]


def test_trade_opened_yesterday_counts_on_close_day(make_env):
    e = make_env()
    seed(e.store, e.now, 1)
    yesterday = e.now - DAY_MS
    tr = e.open_trade_closing_now("loss", opened=e.m1[-1]["t"])
    tr["opened_at_ms"] = yesterday
    tr["opened_at_utc"] = iso(yesterday)
    e.scan()
    assert e.store.state["daily_losses_date_utc"] == dt(e.now).strftime("%Y-%m-%d")
    assert e.store.state["daily_losses_count"] == 2
    assert e.store.state["active_trade"] is None


def test_yesterdays_losses_do_not_carry_into_today(make_env):
    e = make_env()
    seed(e.store, e.now - DAY_MS, 2)
    e.open_trade_closing_now("loss")
    j = e.scan()
    assert e.store.state["daily_losses_date_utc"] == dt(e.now).strftime("%Y-%m-%d")
    assert e.store.state["daily_losses_count"] == 1
    assert j["signal_fired"] is True


def test_delayed_scan_counts_actual_exit_day(make_env):
    e = make_env()
    e.open_trade_closing_now("loss")
    exit_day = dt(e.now).strftime("%Y-%m-%d")
    e.now += DAY_MS
    e.scan()
    assert e.store.state["daily_losses_date_utc"] == exit_day
    assert e.store.get_daily_losses(dt(e.now)) == 0


def test_midnight_exit_matches_backtest_bar_close(tmp_path):
    # Backtest convention: close time = exit bar open + 1 minute.
    tc, _, _, store = build(tmp_path)
    scanner = tc.app.state.scanner
    tr = new_trade_state("LONG", 2005.0, 2000.0, 0)
    t = int(datetime(2026, 12, 28, 23, 59, tzinfo=timezone.utc).timestamp() * 1000)
    scanner._close_trade(tr, {"result": "SL", "exit_price": 2000.0, "exit_bar_ms": t - MIN_MS}, [])
    assert store.state["daily_losses_date_utc"] == "2026-12-28"
    scanner._close_trade(tr, {"result": "SL", "exit_price": 2000.0, "exit_bar_ms": t}, [])
    assert store.state["daily_losses_date_utc"] == "2026-12-29"
    assert store.state["daily_losses_count"] == 1


def test_automatic_reset_at_utc_midnight(make_env):
    e = make_env()
    seed(e.store, e.now, 2)
    midnight = (e.now // DAY_MS + 1) * DAY_MS
    e.now = midnight - 1000
    assert e.scan()["status"] == "daily_loss_cap_reached"
    assert e.fake.calls == []
    assert e.tc.get("/health").json()["daily_loss_cap_hit"] is True

    e.now = midnight
    h = e.tc.get("/health").json()
    assert h["daily_losses_today"] == 0
    assert h["daily_loss_cap_hit"] is False
    # Default Asia skip still applies at midnight; the daily cap itself has expired.
    assert e.scan()["status"] == "skipped"

    e.next_day()
    j = e.scan()
    assert j["status"] == "ok", j
    assert len(e.fake.calls) > 0
    assert j["signal_fired"] is True


def test_reset_at_midnight_fetches_immediately_when_trading_hours_allow(make_env):
    e = make_env(SKIP_UTC_HOURS="")
    seed(e.store, e.now, 2)
    e.now = (e.now // DAY_MS + 1) * DAY_MS
    assert e.scan()["status"] == "ok"
    assert len(e.fake.calls) > 0


def test_zero_disables_cap(make_env):
    e = make_env(MAX_DAILY_LOSSES="0")
    seed(e.store, e.now, 3)
    e.open_trade_closing_now("loss")
    j = e.scan()
    assert len(e.fake.calls) > 0
    assert j["signal_fired"] is True, j
    assert "Daily cap hit" not in e.close_messages()[-1]
    h = e.tc.get("/health").json()
    assert h["max_daily_losses"] == 0
    assert h["daily_losses_today"] == 4
    assert h["daily_loss_cap_hit"] is False


@pytest.mark.parametrize("provider", ["binance", "oanda"])
def test_cap_applies_to_other_providers_without_fetching(tmp_path, monkeypatch, provider):
    tc, client, _, store = build(tmp_path, DATA_FEED=provider)
    now = client.m1[-1]["t"] + MIN_MS + 2000
    monkeypatch.setattr("app.scanner.now_ms", lambda: now)
    seed(store, now, 2)

    def fail(_):
        raise AssertionError("market data must not be fetched")

    client.fetch_all = fail
    r = tc.get("/scan?force=1")
    assert r.status_code == 200
    assert r.json()["status"] == "daily_loss_cap_reached"
    assert r.json()["api_calls_made"] == 0


def test_open_trade_is_still_monitored_when_cap_is_hit(make_env):
    e = make_env()
    seed(e.store, e.now, 2)
    last = e.m1[-1]
    e.store.state["active_trade"] = new_trade_state("SHORT", 2010.0, 2020.0, last["t"])
    j = e.scan()
    assert len(e.fake.calls) > 0
    assert j["status"] == "ok"
    assert e.store.state["active_trade"] is not None


def test_cap_still_records_when_close_notifications_disabled(make_env):
    e = make_env(NOTIFY_ON_CLOSE="false")
    seed(e.store, e.now, 1)
    e.open_trade_closing_now("loss")
    e.scan()
    assert e.store.state["daily_losses_count"] == 2
    assert e.store.state["active_trade"] is None
    assert e.close_messages() == []


def test_health_and_dashboard_expose_daily_cap(make_env):
    e = make_env()
    h = e.tc.get("/health").json()
    assert h["max_daily_losses"] == 2
    assert h["daily_losses_today"] == 0
    assert h["daily_loss_cap_hit"] is False

    seed(e.store, e.now, 2)
    for path in ("/health", "/"):
        h = e.tc.get(path).json()
        assert h["max_daily_losses"] == 2
        assert h["daily_losses_today"] == 2
        assert h["daily_loss_cap_hit"] is True

    r = e.tc.get("/?format=html")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert "Losses closed today (UTC)" in r.text
    assert "Maximum daily losses" in r.text
    assert "Daily loss cap hit" in r.text
    assert "Paused until 00:00 UTC" in r.text
    assert e.fake.calls == []
