import json

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.market_data import MarketDataError
from app.notifier import Notifier
from app.state import StateStore
from app.strategy import MIN_MS
from tests.helpers import bar, make_daily, make_short_setup


class FakeClient:
    def __init__(self, m1, h1, h4, d1):
        self.m1, self.h1, self.h4, self.d1 = m1, h1, h4, d1
        self.fail = False

    def fetch_all(self, now_ms):
        if self.fail:
            raise MarketDataError("boom")
        return {"m1": list(self.m1), "h1": list(self.h1), "h4": list(self.h4), "d1": list(self.d1), "source": "fake"}


class FakeResp:
    def __init__(self, status=200):
        self.status_code = status


class FakeSession:
    """Mimics requests: header values must be latin-1 encodable, like real http.client."""

    def __init__(self, json_status=200):
        self.posts = []
        self.json_status = json_status

    def post(self, url, data=None, headers=None, timeout=None, json=None):
        for k, v in (headers or {}).items():
            str(k).encode("latin-1")
            str(v).encode("latin-1")
        self.posts.append({"url": url, "data": data.decode("utf-8"), "headers": headers or {}})
        if url.rstrip("/").endswith("ntfy.sh"):
            return FakeResp(self.json_status)
        return FakeResp(200)


def build(tmp_path, setup=None, daily="DOWN", session=None, **overrides):
    m1, h1, h4 = setup or make_short_setup()
    env = {"STATE_FILE": str(tmp_path / "state.json"), "NTFY_TOPIC": "unit-test-topic", "RANGE_NOTIFY_REGIME": "false"}
    env.update(overrides)
    settings = Settings.from_env(env)
    client = FakeClient(m1, h1, h4, make_daily(daily))
    session = session or FakeSession()
    notifier = Notifier(settings.ntfy_base_url, settings.ntfy_topic, settings.dry_run, session=session)
    store = StateStore(settings.state_file, settings.account_balance)
    app = create_app(settings, client=client, notifier=notifier, store=store)
    return TestClient(app), client, session, store


def after_c2(client):
    return client.m1[-1]["t"] + MIN_MS + 2000


def scan(tc, client, monkeypatch, **kw):
    monkeypatch.setattr("app.scanner.now_ms", lambda: after_c2(client))
    return tc.get("/scan", **kw)


def json_posts(session):
    return [json.loads(p["data"]) for p in session.posts]


def test_health_and_root(tmp_path):
    tc, *_ = build(tmp_path)
    for path in ("/", "/health"):
        r = tc.get(path)
        assert r.status_code == 200
        j = r.json()
        assert j["status"] == "running" and j["version"] == "3.2.0"
        assert "daily_trend" in j
        assert j["account"]["balance"] == 5000.0
        assert j["active_trade"] is None


def test_scan_fires_v2_short_once_with_emoji_alert(tmp_path, monkeypatch):
    tc, client, session, store = build(tmp_path)
    r = scan(tc, client, monkeypatch)
    assert r.status_code == 200
    j = r.json()
    assert j["signal_fired"] is True, j
    assert j["daily_trend"] == "BEARISH"
    assert j["daily_allows"] == "SHORT only"
    tr = j["active_trade"]
    assert tr["side"] == "SHORT"
    assert tr["initial_sl"] == pytest.approx(2010 * 1.0018)
    assert tr["lot_size"] == pytest.approx(round(int(50 // tr["risk"]) / 100, 2))
    posts = json_posts(session)
    assert len(posts) == 1
    p = posts[0]
    assert session.posts[0]["url"] == "https://ntfy.sh/"
    assert p["topic"] == "unit-test-topic"
    assert p["title"] == "\U0001F534 SELL \u2014 Trade 1 of 08-12-26"
    for word in ("Entry: 2003.50", "SL: 2013.62", "Target: ", "(+4.5R)", "Lot: "):
        assert word in p["message"], p["message"]
    assert p["message"].startswith("\u2014" * 16)
    assert p["priority"] == 5

    j2 = scan(tc, client, monkeypatch).json()
    assert j2["status"] == "already_scanned_this_minute"
    assert j2["signal_fired"] is False
    assert len(session.posts) == 1

    saved = json.loads((tmp_path / "state.json").read_text())
    assert saved["active_trade"]["side"] == "SHORT"
    assert saved["balance"] == 5000.0
    h = tc.get("/health").json()
    assert h["daily_trend"] == "BEARISH" and h["daily_ema20"] is not None


def test_post_scan_works(tmp_path, monkeypatch):
    tc, client, session, store = build(tmp_path)
    monkeypatch.setattr("app.scanner.now_ms", lambda: after_c2(client))
    assert tc.post("/scan").json()["signal_fired"] is True


def test_dry_run_and_ntfy_disabled_never_post(tmp_path, monkeypatch):
    tc, client, session, store = build(tmp_path, DRY_RUN="true")
    j = scan(tc, client, monkeypatch).json()
    assert j["signal_fired"] is True and j["dry_run"] is True
    assert tc.get("/test-alert").json()["dry_run"] is True
    assert session.posts == []
    tc2, client2, session2, _ = build(tmp_path / "b", NTFY_ENABLED="false")
    (tmp_path / "b").mkdir(exist_ok=True)
    assert scan(tc2, client2, monkeypatch).json()["dry_run"] is True
    assert session2.posts == []


def test_daily_filter_blocks_signal_via_api(tmp_path, monkeypatch):
    tc, client, session, store = build(tmp_path, daily="UP")
    j = scan(tc, client, monkeypatch).json()
    assert j["signal_fired"] is False
    assert j["daily_trend"] == "BULLISH"
    assert store.state["active_trade"] is None
    assert session.posts == []


def _append(client, o, h, l, c):
    t_next = client.m1[-1]["t"] + MIN_MS
    client.m1.append(bar(t_next, o, h, l, c))


def test_trail_activation_alert_antispam_and_close_updates_balance(tmp_path, monkeypatch):
    tc, client, session, store = build(tmp_path)
    assert scan(tc, client, monkeypatch).json()["signal_fired"] is True
    tr = store.state["active_trade"]
    entry, risk, oz = tr["entry"], tr["risk"], tr["oz"]

    # entry bar: quiet
    _append(client, entry, entry + 0.5, entry - 0.5, entry)
    scan(tc, client, monkeypatch)
    assert len(session.posts) == 1

    # +3R is not enough any more (v3 trail starts at +4.5R)
    _append(client, entry, entry, entry - 3.0 * risk, entry - 3.0 * risk + 0.2)
    scan(tc, client, monkeypatch)
    assert store.state["active_trade"]["trail_active"] is False
    assert len(session.posts) == 1

    # reaches +4.5R -> chandelier trail active alert
    _append(client, entry - 3.0 * risk, entry - 3.0 * risk, entry - 4.5 * risk, entry - 4.4 * risk)
    scan(tc, client, monkeypatch)
    tr = store.state["active_trade"]
    assert tr["trail_active"] is True
    atr = tr["trail_atr4h"]
    assert tr["current_sl"] == pytest.approx(entry - 4.5 * risk + 2.0 * atr)
    posts = json_posts(session)
    assert len(posts) == 2
    assert posts[1]["title"] == "🔄 MOVE SL — Trade 1 of 08-12-26"
    assert posts[1]["message"].startswith("🔄 MOVE SL")
    assert posts[1]["priority"] == 5

    # improves by less than 5 points -> no alert (anti-spam)
    sl_now = tr["current_sl"]
    best = entry - 4.5 * risk - 3.0
    _append(client, best + 1, best + 1, best, best + 0.5)
    scan(tc, client, monkeypatch)
    assert len(session.posts) == 2
    assert store.state["active_trade"]["current_sl"] < sl_now

    # improves by >= 5 points -> alert
    best = best - 8.0
    _append(client, best + 1, best + 1, best, best + 0.5)
    scan(tc, client, monkeypatch)
    assert len(session.posts) == 3

    # trail hit
    sl = store.state["active_trade"]["current_sl"]
    _append(client, sl - 0.5, sl + 0.3, sl - 0.6, sl)
    scan(tc, client, monkeypatch)
    assert store.state["active_trade"] is None
    closed = store.state["last_closed_trade"]
    assert closed["result"] == "TRAIL"
    expected = round((entry - sl - 0.32) * oz, 2)
    assert closed["net_pnl_usd"] == pytest.approx(expected)
    assert store.state["balance"] == pytest.approx(5000 + expected)
    assert store.state["closed_trades_count"] == 1
    posts = json_posts(session)
    assert len(posts) == 4
    assert "CLOSED" in posts[3]["title"] and posts[3]["title"].startswith("✅")
    assert posts[3]["message"].startswith("✅ CLOSED — Trade 1 of 08-12-26")
    assert "Balance: $" in posts[3]["message"]
    assert posts[3]["message"].endswith("—" * 16)


def test_stop_loss_close_loss_alert(tmp_path, monkeypatch):
    tc, client, session, store = build(tmp_path)
    scan(tc, client, monkeypatch)
    tr = store.state["active_trade"]
    _append(client, tr["entry"], tr["initial_sl"] + 0.5, tr["entry"] - 1, tr["initial_sl"])
    scan(tc, client, monkeypatch)
    closed = store.state["last_closed_trade"]
    assert closed["result"] == "SL"
    assert store.state["balance"] < 5000
    last = json_posts(session)[-1]
    assert last["title"].startswith("\u274C") and "CLOSED" in last["message"]
    assert last["message"].endswith("—" * 16)


def test_dead_trade_exit_after_1080_bars(tmp_path, monkeypatch):
    tc, client, session, store = build(tmp_path)
    scan(tc, client, monkeypatch)
    tr = store.state["active_trade"]
    e = tr["entry"]
    for _ in range(1080):
        _append(client, e, e + 0.3, e - 0.3, e + 0.1)
    for _ in range(10):
        scan(tc, client, monkeypatch)
        if store.state["active_trade"] is None:
            break
    assert store.state["last_closed_trade"]["result"] == "DEAD"
    assert store.state["last_closed_trade"]["bars_held"] == 1080
    last = json_posts(session)[-1]
    assert "DEAD TRADE" in last["title"] and last["priority"] == 5


def test_notify_on_close_false(tmp_path, monkeypatch):
    tc, client, session, store = build(tmp_path, NOTIFY_ON_CLOSE="false")
    scan(tc, client, monkeypatch)
    tr = store.state["active_trade"]
    _append(client, tr["entry"], tr["initial_sl"] + 1, tr["entry"], tr["initial_sl"] + 0.5)
    scan(tc, client, monkeypatch)
    assert store.state["last_closed_trade"]["result"] == "SL"
    assert len(session.posts) == 1


def test_signal_skipped_while_trade_open(tmp_path, monkeypatch):
    tc, client, session, store = build(tmp_path)
    scan(tc, client, monkeypatch)
    _append(client, 2003.5, 2004.0, 2002.0, 2003.0)
    scan(tc, client, monkeypatch)
    assert store.state["active_trade"] is not None
    assert len(session.posts) == 1


def test_lot_size_scales_with_balance(tmp_path, monkeypatch):
    tc, client, session, store = build(tmp_path)
    assert tc.get("/set-balance?amount=20000").json()["balance"] == 20000
    scan(tc, client, monkeypatch)
    tr = store.state["active_trade"]
    assert tr["oz"] == int(200 // tr["risk"])
    assert tr["lot_size"] == pytest.approx(tr["oz"] / 100)


def test_set_balance_and_reset_balance(tmp_path):
    tc, client, session, store = build(tmp_path)
    r = tc.post("/set-balance?amount=7500.5").json()
    assert r["status"] == "balance_updated" and r["balance"] == 7500.5
    assert store.state["peak_balance"] == 7500.5
    assert tc.get("/set-balance?amount=-5").status_code == 400
    assert tc.get("/set-balance").status_code == 400
    r = tc.get("/reset-balance").json()
    assert r["balance"] == 5000.0
    assert json.loads((tmp_path / "state.json").read_text())["balance"] == 5000.0


def test_reset_trade(tmp_path, monkeypatch):
    tc, client, session, store = build(tmp_path)
    scan(tc, client, monkeypatch)
    r = tc.post("/reset-trade").json()
    assert r["status"] == "cleared" and r["cleared_trade"]["side"] == "SHORT"
    assert store.state["active_trade"] is None
    assert tc.post("/reset-trade").json()["status"] == "no_active_trade"


def test_test_alert_endpoint_emoji_title(tmp_path):
    tc, client, session, store = build(tmp_path)
    r = tc.post("/test-alert")
    assert r.status_code == 200 and r.json()["status"] == "sent"
    assert len(session.posts) == 1
    assert "test" in json_posts(session)[0]["title"].lower()


def test_secret_protection(tmp_path, monkeypatch):
    tc, client, session, store = build(tmp_path, SCAN_SECRET="s3cret")
    monkeypatch.setattr("app.scanner.now_ms", lambda: after_c2(client))
    assert tc.get("/scan").status_code == 401
    assert tc.get("/scan?secret=wrong").status_code == 401
    assert tc.post("/test-alert").status_code == 401
    assert tc.post("/reset-trade").status_code == 401
    assert tc.get("/set-balance?amount=5000").status_code == 401
    assert tc.get("/health").status_code == 200
    assert tc.get("/scan?secret=s3cret").status_code == 200
    assert tc.get("/set-balance?amount=5000&secret=s3cret").status_code == 200
    assert tc.get("/test-alert", headers={"X-Scan-Secret": "s3cret"}).status_code == 200


def test_weekend_scan_no_signal(tmp_path, monkeypatch):
    from app.strategy import HOUR_MS
    from tests.helpers import shift
    m1, h1, h4 = make_short_setup()
    ms = 4 * 24 * HOUR_MS
    tc, client, session, store = build(tmp_path, setup=(shift(m1, ms), shift(h1, ms), shift(h4, ms)))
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


def test_corrupt_or_v1_state_starts_clean(tmp_path):
    p = tmp_path / "state.json"
    p.write_text("{not json")
    assert StateStore(str(p)).state["balance"] == 5000.0
    p.write_text(json.dumps({"version": 1, "active_trade": {"side": "LONG"}}))
    st = StateStore(str(p), 6000.0).state
    assert st["active_trade"] is None and st["balance"] == 6000.0


def test_catchup_after_missed_minutes(tmp_path, monkeypatch):
    m1, h1, h4 = make_short_setup()
    tc, client, session, store = build(tmp_path, setup=(m1[:-2], h1, h4))
    scan(tc, client, monkeypatch)
    assert session.posts == []
    client.m1 = m1
    monkeypatch.setattr("app.scanner.now_ms", lambda: m1[-1]["t"] + 2 * MIN_MS + 1000)
    j = tc.get("/scan").json()
    assert j.get("catchup_bars") == 2
    assert j["signal_fired"] is True
    assert len(session.posts) == 1


# ---------------- notifier encoding
def test_notifier_emoji_never_breaks_latin1_headers():
    from app import notifier as nt
    sess = FakeSession()
    n = Notifier("https://ntfy.sh", "t", session=sess)
    trade = {"side": "LONG", "entry": 4120.5, "risk": 12.5, "initial_sl": 4108.0, "best_price": 4158.0,
             "current_sl": 4145.5, "lot_size": 0.04}
    msgs = [
        nt.signal_message(dict(trade, sl=4108.0, actual_risk_usd=50.0, balance=5000.0,
                               trail_trigger_price=4158.0, daily_trend="BULLISH")),
        nt.signal_message(dict(trade, side="SHORT", sl=4108.0, actual_risk_usd=50.0, balance=5000.0,
                               trail_trigger_price=4083.0, daily_trend="BEARISH")),
        nt.trail_message(trade),
        nt.close_message(trade, {"result": "TRAIL", "exit_price": 4155.5, "net_r": 2.8,
                                 "net_pnl_usd": 138.72, "balance_after": 5138.72}),
        nt.close_message(trade, {"result": "SL", "exit_price": 4108.0, "net_r": -1.0,
                                 "net_pnl_usd": -51.28, "balance_after": 4948.72}),
    ]
    for title, body, headers in msgs:
        assert n.send(title, body, headers)["ok"]
    titles = [json.loads(p["data"])["title"] for p in sess.posts]
    assert titles[0] == "\U0001F7E2 Gold Wick Sniper v2 \u00b7 BUY"
    assert titles[1] == "\U0001F534 Gold Wick Sniper v2 \u00b7 SELL"
    assert titles[3] == "\u2705 Gold Wick Sniper v2 \u00b7 CLOSED (+2.8R)"
    assert titles[4] == "\u274C Gold Wick Sniper v2 \u00b7 CLOSED (-1.0R)"
    body0 = json.loads(sess.posts[0]["data"])["message"]
    assert body0.splitlines() == [
        "\U0001F4CD Entry: $4,120.50",
        "\U0001F6E1\uFE0F Stop Loss: $4,108.00 ($12.50 stop)",
        "\u2696\uFE0F Lot Size: 0.04 lots ($50.00 risk \u00b7 1.0% of $5,000.00)",
        "\U0001F680 Trail starts: $4,158.00 (+3R)",
        "\u23F1\uFE0F Max hold: 24h \u00b7 \U0001F4C8 Daily trend: UP",
    ]
    assert json.loads(sess.posts[2]["data"])["message"].splitlines() == [
        "\U0001F3AF Price hit: $4,158.00 (+3.0R)",
        "\U0001F6E1\uFE0F Move SL to: $4,145.50 (+2.0R locked)",
        "\u2696\uFE0F Lot Size: 0.04 lots",
    ]
    assert json.loads(sess.posts[3]["data"])["message"].splitlines() == [
        "\U0001F4CA BUY closed by Trailing SL at $4,155.50",
        "\U0001F4B0 P&L: +$138.72 (+2.8R)",
        "\U0001F3E6 New Balance: $5,138.72",
    ]


def test_notifier_falls_back_to_encoded_header_when_json_fails():
    from app import notifier as nt
    sess = FakeSession(json_status=500)
    n = Notifier("https://ntfy.sh", "t", session=sess)
    title, body, headers = nt.trail_message({"side": "LONG", "entry": 100, "risk": 1, "best_price": 103,
                                             "current_sl": 102, "lot_size": 0.01})
    res = n.send(title, body, headers)
    assert res["ok"] and res["method"] == "headers"
    assert len(sess.posts) == 2
    sess.posts[1]["headers"]["Title"].encode("latin-1")
