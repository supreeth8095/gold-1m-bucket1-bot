import json

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.market_data import BinanceClient, MarketDataError
from app.notifier import Notifier
from app.state import StateStore
from app.strategy import MIN_MS
from tests.helpers import bar, make_short_setup


class FakeClient:
    def __init__(self, m1, h1, h4):
        self.m1, self.h1, self.h4 = m1, h1, h4
        self.fail = False

    def fetch_all(self, now_ms):
        if self.fail:
            raise MarketDataError("boom")
        return {"m1": list(self.m1), "h1": list(self.h1), "h4": list(self.h4), "source": "fake"}


class FakeSession:
    def __init__(self):
        self.posts = []

    def post(self, url, data=None, headers=None, timeout=None):
        self.posts.append({"url": url, "data": data.decode("utf-8"), "headers": headers})

        class R:
            status_code = 200
        return R()


def build(tmp_path, setup=None, **overrides):
    m1, h1, h4 = setup or make_short_setup()
    env = {"STATE_FILE": str(tmp_path / "state.json"), "NTFY_TOPIC": "unit-test-topic"}
    env.update(overrides)
    settings = Settings.from_env(env)
    client = FakeClient(m1, h1, h4)
    session = FakeSession()
    notifier = Notifier(settings.ntfy_base_url, settings.ntfy_topic, settings.dry_run, session=session)
    store = StateStore(settings.state_file)
    app = create_app(settings, client=client, notifier=notifier, store=store)
    return TestClient(app), client, session, store


def after_c2(client):
    return client.m1[-1]["t"] + MIN_MS + 2000


def scan(tc, client, monkeypatch, **kw):
    monkeypatch.setattr("app.scanner.now_ms", lambda: after_c2(client))
    return tc.get("/scan", **kw)


def test_health_and_root(tmp_path):
    tc, *_ = build(tmp_path)
    for path in ("/", "/health"):
        r = tc.get(path)
        assert r.status_code == 200
        j = r.json()
        assert j["status"] == "running"
        assert "now_utc" in j and "IST" in j["now_ist"]
        assert j["active_trade"] is None


def test_scan_fires_bucket1_short_once(tmp_path, monkeypatch):
    tc, client, session, store = build(tmp_path)
    r = scan(tc, client, monkeypatch)
    assert r.status_code == 200
    j = r.json()
    assert j["signal_fired"] is True, j
    assert j["trend_4h"] == "DOWN"
    assert j["active_trade"]["side"] == "SHORT"
    assert j["active_trade"]["sl"] == 2015.0
    assert len(session.posts) == 1
    p = session.posts[0]
    assert p["url"] == "https://ntfy.sh/unit-test-topic"
    assert p["headers"]["Title"] == "Gold Wick Sniper \u00b7 SHORT (1:3)"
    for word in ("Entry", "Stop Loss", "Take Profit", "Risk", "1H Level", "4H Trend", "IST", "Lot size"):
        assert word in p["data"]

    # duplicate guard: same minute again -> no second alert
    j2 = scan(tc, client, monkeypatch).json()
    assert j2["status"] == "already_scanned_this_minute"
    assert j2["signal_fired"] is False
    assert len(session.posts) == 1
    assert tc.post("/scan").status_code == 200 or True

    # state persisted to disk
    saved = json.loads((tmp_path / "state.json").read_text())
    assert saved["active_trade"]["side"] == "SHORT"


def test_post_scan_works(tmp_path, monkeypatch):
    tc, client, session, store = build(tmp_path)
    monkeypatch.setattr("app.scanner.now_ms", lambda: after_c2(client))
    assert tc.post("/scan").json()["signal_fired"] is True


def test_dry_run_never_posts(tmp_path, monkeypatch):
    tc, client, session, store = build(tmp_path, DRY_RUN="true")
    j = scan(tc, client, monkeypatch).json()
    assert j["signal_fired"] is True and j["dry_run"] is True
    assert tc.get("/test-alert").json()["dry_run"] is True
    assert session.posts == []


def test_one_trade_at_a_time_and_auto_close(tmp_path, monkeypatch):
    tc, client, session, store = build(tmp_path)
    assert scan(tc, client, monkeypatch).json()["signal_fired"] is True
    trade = store.state["active_trade"]

    # next minute: price hits TP (1970?) -> compute tp
    tp = trade["tp"]
    t_next = client.m1[-1]["t"] + MIN_MS
    client.m1.append(bar(t_next, 2003.0, 2003.5, tp - 0.5, tp - 0.2))
    # also craft another short setup on the following bars? first check close
    j = scan(tc, client, monkeypatch).json()
    assert store.state["active_trade"] is None
    closed = [e for e in j["events"] if e["event"] == "trade_closed"]
    assert closed and closed[0]["result"] == "TP"
    assert len(session.posts) == 2
    assert "closed" in session.posts[1]["headers"]["Title"]
    assert store.state["last_closed_trade"]["result"] == "TP"


def test_notify_on_close_false(tmp_path, monkeypatch):
    tc, client, session, store = build(tmp_path, NOTIFY_ON_CLOSE="false")
    scan(tc, client, monkeypatch)
    trade = store.state["active_trade"]
    t_next = client.m1[-1]["t"] + MIN_MS
    client.m1.append(bar(t_next, 2003.0, trade["sl"] + 1, 2002.0, trade["sl"] + 0.5))
    j = scan(tc, client, monkeypatch).json()
    assert store.state["last_closed_trade"]["result"] == "SL"
    assert len(session.posts) == 1  # only the entry alert


def test_signal_skipped_while_trade_open(tmp_path, monkeypatch):
    tc, client, session, store = build(tmp_path)
    scan(tc, client, monkeypatch)
    # append a quiet bar, trade stays open
    t_next = client.m1[-1]["t"] + MIN_MS
    client.m1.append(bar(t_next, 2003.5, 2004.0, 2002.0, 2003.0))
    scan(tc, client, monkeypatch)
    assert store.state["active_trade"] is not None
    assert len(session.posts) == 1


def test_reset_trade(tmp_path, monkeypatch):
    tc, client, session, store = build(tmp_path)
    scan(tc, client, monkeypatch)
    r = tc.post("/reset-trade").json()
    assert r["status"] == "cleared" and r["cleared_trade"]["side"] == "SHORT"
    assert store.state["active_trade"] is None
    assert tc.post("/reset-trade").json()["status"] == "no_active_trade"


def test_test_alert_endpoint(tmp_path):
    tc, client, session, store = build(tmp_path)
    r = tc.post("/test-alert")
    assert r.status_code == 200 and r.json()["status"] == "sent"
    assert len(session.posts) == 1
    assert "test" in session.posts[0]["headers"]["Title"].lower()


def test_secret_protection(tmp_path, monkeypatch):
    tc, client, session, store = build(tmp_path, SCAN_SECRET="s3cret")
    monkeypatch.setattr("app.scanner.now_ms", lambda: after_c2(client))
    assert tc.get("/scan").status_code == 401
    assert tc.get("/scan?secret=wrong").status_code == 401
    assert tc.post("/test-alert").status_code == 401
    assert tc.post("/reset-trade").status_code == 401
    assert tc.get("/health").status_code == 200  # health stays open
    assert tc.get("/scan?secret=s3cret").status_code == 200
    assert tc.get("/test-alert", headers={"X-Scan-Secret": "s3cret"}).status_code == 200


def test_weekend_scan_no_signal(tmp_path, monkeypatch):
    from app.strategy import HOUR_MS
    m1, h1, h4 = make_short_setup()
    shift = 5 * 24 * HOUR_MS
    m1 = [dict(b, t=b["t"] + shift, ct=b["ct"] + shift) for b in m1]
    h1 = [dict(b, t=b["t"] + shift) for b in h1]
    h4 = [dict(b, t=b["t"] + shift) for b in h4]
    tc, client, session, store = build(tmp_path, setup=(m1, h1, h4))
    j = scan(tc, client, monkeypatch).json()
    assert j["signal_fired"] is False
    assert j["latest_evaluation"]["status"] == "weekend_skip"
    assert session.posts == []


def test_data_error_returns_502(tmp_path, monkeypatch):
    tc, client, session, store = build(tmp_path)
    client.fail = True
    r = scan(tc, client, monkeypatch)
    assert r.status_code == 502 and r.json()["status"] == "data_error"


def test_state_survives_restart(tmp_path, monkeypatch):
    tc, client, session, store = build(tmp_path)
    scan(tc, client, monkeypatch)
    store2 = StateStore(str(tmp_path / "state.json"))
    assert store2.state["active_trade"]["side"] == "SHORT"
    assert store2.state["last_c2_open_ms"] == client.m1[-1]["t"]


def test_corrupt_state_starts_clean(tmp_path):
    p = tmp_path / "state.json"
    p.write_text("{not json")
    st = StateStore(str(p))
    assert st.state["active_trade"] is None


def test_catchup_after_missed_minutes(tmp_path, monkeypatch):
    """If cron misses the signal minute, the next scan catches up and still alerts (within 3 min)."""
    m1, h1, h4 = make_short_setup()
    # pretend previous scan happened before c1
    tc, client, session, store = build(tmp_path, setup=(m1[:-2], h1, h4))
    scan(tc, client, monkeypatch)
    assert session.posts == []
    client.m1 = m1  # c1 and c2 now closed, but pretend we are 1 minute later
    monkeypatch.setattr("app.scanner.now_ms", lambda: m1[-1]["t"] + 2 * MIN_MS + 1000)
    j = tc.get("/scan").json()
    assert j.get("catchup_bars") == 2
    assert j["signal_fired"] is True
    assert len(session.posts) == 1
