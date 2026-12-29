import pytest

from tests.helpers import bar
from tests.test_api import build, json_posts
from app.strategy import MIN_MS


def delayed_scan(tmp_path, monkeypatch, age, later=(), provider="twelvedata"):
    env = {"DATA_FEED": provider}
    if provider == "twelvedata":
        env["TWELVEDATA_API_KEY"] = "test-key"
    tc, client, session, store = build(tmp_path, **env)
    store.state["last_c2_open_ms"] = client.m1[-2]["t"]
    signal = client.m1[-1]["t"] + MIN_MS
    for i, price_mode in enumerate(later):
        t = signal + i * MIN_MS
        if price_mode == "stop":
            client.m1.append(bar(t, 2003.5, 2020, 2003, 2019))
        else:
            client.m1.append(bar(t, 2003.5, 2004, 2003, 2003.5))
    monkeypatch.setattr("app.scanner.now_ms", lambda: signal + int(age * MIN_MS))
    r = tc.get("/scan")
    assert r.status_code == 200, r.text
    return tc, client, session, store, signal


@pytest.mark.parametrize("age,later,provider,expected", [
    (1, (), "twelvedata", True),
    (3.5, ("flat", "flat"), "twelvedata", True),
    (5, ("flat", "flat", "flat", "flat"), "twelvedata", True),
    (5.1, ("flat", "flat", "flat", "flat", "flat"), "twelvedata", False),
    (4, ("stop", "flat"), "twelvedata", False),
    (4, ("flat", "flat"), "binance", False),
])
def test_delayed_entry_alerts(tmp_path, monkeypatch, age, later, provider, expected):
    tc, _, session, store, signal = delayed_scan(tmp_path, monkeypatch, age, later, provider)
    posts = json_posts(session)
    assert bool(posts) is expected, posts
    if expected:
        assert len(posts) == 1
        assert "SELL" in posts[0]["title"]
    elif "stop" in later:
        assert store.state["active_trade"] is None
        assert store.state["closed_trades_count"] == 1

    before = len(session.posts)
    monkeypatch.setattr("app.scanner.now_ms", lambda: signal + 8 * MIN_MS)
    tc.get("/scan")
    assert len(session.posts) == before
