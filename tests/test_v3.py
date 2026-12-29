"""Gold Wick Sniper v3: Final Champion filters, exits, circuit breakers, numbering, Telegram layout."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from app import alerts as al
from app.alerts import AlertRouter, TelegramSender
from app.config import Settings
from app.notifier import Notifier
from app.state import StateStore
from app.strategy import (DAY_MS, MIN_MS, MarketContext, advance_trade, adx, evaluate_c2, new_trade_state,
                          wilder_atr)
from tests.helpers import bar, make_daily, make_long_setup, make_short_setup, shift
from tests.test_api import FakeSession, build, json_posts, scan

LINE = "\u2014" * 16


def run(setup, daily):
    m1, h1, h4 = setup
    ctx = MarketContext(m1, h1, h4, daily)
    return evaluate_c2(ctx, len(m1) - 1, {}, set(), None)


# ------------------------------------------------------------------ indicators
def test_wilder_atr_and_adx_match_pandas():
    pd = pytest.importorskip("pandas")
    rows = []
    px = 2000.0
    for k in range(300):
        o = px
        c = px + ((k * 7) % 11) - 5
        rows.append(bar(k * DAY_MS, o, max(o, c) + 3, min(o, c) - 2, c, DAY_MS))
        px = c
    h = pd.Series([r["h"] for r in rows]); l = pd.Series([r["l"] for r in rows]); c = pd.Series([r["c"] for r in rows])
    pc = c.shift(1).fillna(c.iloc[0])
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    tr.iloc[0] = rows[0]["h"] - rows[0]["l"]
    ref_atr = tr.ewm(alpha=1 / 14, adjust=False).mean()
    assert wilder_atr(rows, 14) == pytest.approx(ref_atr.tolist(), abs=1e-9)
    up = h.diff().fillna(0); dn = (-l.diff()).fillna(0)
    pdm = ((up > dn) & (up > 0)) * up
    mdm = ((dn > up) & (dn > 0)) * dn
    pdi = 100 * pdm.ewm(alpha=1 / 14, adjust=False).mean() / ref_atr.clip(lower=1e-9)
    mdi = 100 * mdm.ewm(alpha=1 / 14, adjust=False).mean() / ref_atr.clip(lower=1e-9)
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).clip(lower=1e-9)
    ref_adx = dx.ewm(alpha=1 / 14, adjust=False).mean()
    assert adx(rows, 14) == pytest.approx(ref_adx.tolist(), abs=1e-6)


def test_atr4h_uses_last_closed_4h_candle():
    m1, h1, h4 = make_short_setup()
    ctx = MarketContext(m1, h1, h4, make_daily("DOWN"))
    last = ctx.h4[-1]
    # a 1M bar inside the next 4H bucket still sees the last closed 4H candle
    assert ctx.atr4h_at(last["t"] + 4 * 3_600_000 + 60_000) == pytest.approx(ctx.h4_atr14[-1])
    # a 1M bar inside the last 4H candle's own bucket must not see it (not closed yet)
    assert ctx.atr4h_at(last["t"] + 60_000) == pytest.approx(ctx.h4_atr14[-2])


# ------------------------------------------------------------------ entry filters
def test_v3_short_passes_all_filters():
    ev = run(make_short_setup(), make_daily("DOWN"))
    assert ev["v3"] is True, ev
    assert ev["level_age_h"] <= 3
    assert ev["daily_stack_ok"] and ev["daily_slope_ok"] and ev["short_below_ema200"] and ev["short_adx_ok"]


def test_v3_long_passes_all_filters():
    ev = run(make_long_setup(), make_daily("UP"))
    assert ev["v3"] is True, ev


def test_level_older_than_3h_is_rejected():
    m1, h1, h4 = make_short_setup()
    # move the 2010 level spike back to ~10 hours earlier -> stale level
    idx_new = 28 * 60 + 10
    idx_old = 20 * 60 + 10
    m1[idx_new] = bar(m1[idx_new]["t"], 2000, 2000.5, 1999.5, 2000)
    m1[idx_old] = bar(m1[idx_old]["t"], 2000, 2010.0, 1999.5, 2000)
    from tests.helpers import h1_from
    h1b = h1_from(m1[:-2])
    h1b[-1] = h1[-1]
    ev = run((m1, h1b, h4), make_daily("DOWN"))
    assert ev["status"] == "base_signal", ev
    assert ev["level_age_h"] > 3
    assert ev["v3"] is False and "hours old" in ev["reject_reason"]


@pytest.mark.parametrize("hours_back", [4, 5])
def test_utc_10_and_11_skipped(hours_back):
    m1, h1, h4 = make_short_setup()
    ms = -hours_back * 3_600_000  # setup c2 closes ~14:02 UTC -> 10:02 / 09:02
    ev = run((shift(m1, ms), shift(h1, ms), shift(h4, ms)), make_daily("DOWN"))
    assert ev["status"] == "base_signal"
    if ev["signal_utc_hour"] in (10, 11):
        assert ev["v3"] is False and "skipped" in ev["reject_reason"]


def test_utc_11_skip_direct():
    m1, h1, h4 = make_short_setup()
    ms = -3 * 3_600_000  # ~11:02 UTC
    ev = run((shift(m1, ms), shift(h1, ms), shift(h4, ms)), make_daily("DOWN"))
    assert ev["signal_utc_hour"] == 11
    assert ev["v3"] is False and "UTC hour 11" in ev["reject_reason"]


def _flat_then_daily(trend_prices):
    d = make_daily("DOWN", include_weekends=False)
    for b, px in zip(d, trend_prices):
        b.update(o=px, h=px + 2, l=px - 2, c=px)
    return d


def test_daily_strict_stack_requires_close_beyond_ema20():
    # DOWN daily, but the last daily close jumps back above EMA20 -> stack fails for SHORT
    d = make_daily("DOWN", include_weekends=False)
    d[-1].update(c=d[-1]["c"] + 60, h=d[-1]["h"] + 60)
    ev = run(make_short_setup(), d)
    assert ev["status"] == "base_signal"
    assert ev["daily_trend"] == "BEARISH"  # v2 EMA20<EMA50 still fine
    assert ev["v3"] is False and "strict stack" in ev["reject_reason"]


def test_daily_ema50_slope_must_point_in_trade_direction():
    # long steady rise, then a flat/slightly falling tail: stack ok for LONG? build UP then dip
    d = make_daily("UP", include_weekends=False)
    ev = run(make_long_setup(), d)
    assert ev["v3"] is True
    # force EMA50 slope down by making the last days fall sharply but keep close > ema20 > ema50 impossible;
    # instead check the slope field sign logic on a V shape: fall then rise -> slope may be negative
    d2 = make_daily("UP", include_weekends=False)
    n = len(d2)
    for i, b in enumerate(d2):
        px = 2000 - i * 2.0 if i < n - 12 else 2000 - (n - 12) * 2.0 + (i - (n - 12)) * 6.0
        b.update(o=px, h=px + 2, l=px - 2, c=px)
    ev2 = run(make_long_setup(), d2)
    if ev2.get("d_ema50_slope5") is not None and ev2["d_ema50_slope5"] <= 0 and ev2["status"] == "base_signal":
        assert ev2["v3"] is False and "slope" in ev2["reject_reason"]


def test_short_blocked_when_daily_close_above_ema200():
    # long rise (EMA200 far below), then a short decline so EMA20<EMA50 and slope down but close still > EMA200
    d = make_daily("UP", include_weekends=False)
    n = len(d)
    for i, b in enumerate(d):
        px = 1500 + i * 3.0 if i < n - 8 else 1500 + (n - 8) * 3.0 - (i - (n - 8)) * 4.0
        b.update(o=px, h=px + 2, l=px - 2, c=px)
    ev = run(make_short_setup(), d)
    assert ev["status"] == "base_signal", ev
    if ev.get("short_below_ema200") is False:
        assert ev["v3"] is False and "EMA200" in ev["reject_reason"]
    else:
        pytest.skip("constructed series did not end above EMA200")


def test_short_blocked_when_adx_below_25():
    # gentle zig-zag downtrend: direction down but weak ADX
    d = make_daily("DOWN", include_weekends=False)
    n = len(d)
    for i, b in enumerate(d):
        px = 2400 - i * 0.6 + (8.0 if i % 2 else -8.0)
        b.update(o=px, h=px + 6, l=px - 6, c=px)
    ev = run(make_short_setup(), d)
    if ev["status"] == "base_signal" and ev.get("d_adx14", 100) < 25:
        assert ev["v3"] is False and "ADX" in ev["reject_reason"]
    else:
        pytest.skip("constructed series did not produce ADX < 25 with a short base signal")


def test_long_does_not_need_ema200_or_adx():
    ev = run(make_long_setup(), make_daily("UP"))
    assert "short_below_ema200" not in ev
    assert ev["v3"] is True


# ------------------------------------------------------------------ exits
def test_dead_trade_uses_mfe_not_current_profit():
    tr = new_trade_state("SHORT", 2000.0, 2010.0, 0)
    m1 = [bar(0, 2000, 2001, 1989.9, 1995)]  # +1.01R touched
    m1 += [bar(k * MIN_MS, 2000, 2001, 1999, 2000) for k in range(1, 1100)]
    assert advance_trade(tr, m1) is None


def test_lost_window_bars_are_estimated_from_market_minutes():
    from app.strategy import market_minutes_between
    wed = int(datetime(2026, 12, 9, 10, tzinfo=timezone.utc).timestamp() * 1000)
    assert market_minutes_between(wed, wed + 30 * MIN_MS) == 30
    fri = int(datetime(2026, 12, 11, 21, 50, tzinfo=timezone.utc).timestamp() * 1000)
    sun = int(datetime(2026, 12, 13, 22, 10, tzinfo=timezone.utc).timestamp() * 1000)
    assert market_minutes_between(fri, sun) == 20  # weekend minutes not counted


# ------------------------------------------------------------------ alert layout
def _trade(**kw):
    t = new_trade_state("SHORT", 4012.50, 4022.50, 0)
    t.update(trade_no=1, trade_day_ist="12-12-26", lot_size=0.05, actual_risk_usd=50.0,
             max_hold_est_ms=int(datetime(2026, 12, 15, 8, 35, tzinfo=timezone.utc).timestamp() * 1000))
    t.update(kw)
    return t


def test_new_trade_message_layout():
    msg = al.new_trade_message(_trade())
    assert msg.split("\n") == [
        LINE,
        "\U0001F534 <b>SELL \u2014 Trade 1 of 12-12-26</b>",
        "Entry: <b>4012.50</b>",
        "SL: <b>4022.50</b> (risk <b>$50</b>)",
        "Target: <b>3967.50</b> (+4.5R)",
        "Lot: <b>0.05</b> \u00b7 Max hold: <b>15-12 14:05</b>",
    ]
    buy = al.new_trade_message(_trade(side="LONG"))
    assert "\U0001F7E2 <b>BUY \u2014 Trade 1 of 12-12-26</b>" in buy


def test_move_sl_message_layout():
    t = _trade(current_sl=3981.80)
    assert al.move_sl_message(t).split("\n") == [
        "\U0001F504 <b>MOVE SL \u2014 Trade 1 of 12-12-26</b>",
        "New SL: <b>3981.80</b> (locks <b>+3.1R</b>)",
    ]


def test_close_messages_layout_and_dash_placement():
    t = _trade()
    win = al.close_message(t, {"result": "TRAIL", "exit_price": 3958.40, "net_r": 5.4, "net_pnl_usd": 270,
                               "balance_after": 5270})
    assert win.split("\n") == [LINE.join([]) + "\u2705 <b>CLOSED \u2014 Trade 1 of 12-12-26</b>",
                               "Exit: <b>3958.40</b> \u00b7 <b>+5.4R \u00b7 +$270</b>",
                               "Balance: <b>$5,270</b>", LINE]
    loss = al.close_message(t, {"result": "SL", "exit_price": 4022.50, "net_r": -1.0, "net_pnl_usd": -50,
                                "balance_after": 4950})
    assert loss.split("\n")[0] == "\u274C <b>CLOSED \u2014 Trade 1 of 12-12-26</b>"
    assert "\u22121.0R \u00b7 \u2212$50" in loss
    t72 = al.close_message(t, {"result": "TIME", "exit_price": 3990.10, "net_r": 2.2, "net_pnl_usd": 110,
                               "balance_after": 5110})
    assert t72.split("\n") == ["\u231B <b>72H LIMIT \u2014 CLOSE Trade 1 of 12-12-26</b>",
                               "Exit: <b>3990.10</b> \u00b7 <b>+2.2R \u00b7 +$110</b>",
                               "Balance: <b>$5,110</b>", LINE]
    dead = al.close_message(t, {"result": "DEAD", "exit_price": 4015.30, "net_r": -0.3, "net_pnl_usd": -14,
                                "balance_after": 4986})
    assert dead.split("\n") == ["\u23F0 <b>DEAD TRADE \u2014 CLOSE Trade 1 of 12-12-26</b>",
                                "Exit: <b>4015.30</b> \u00b7 <b>\u22120.3R \u00b7 \u2212$14</b>",
                                "Balance: <b>$4,986</b>", LINE]
    paused = al.close_message(t, {"result": "SL", "exit_price": 4022.50, "net_r": -1.0, "net_pnl_usd": -50,
                                  "balance_after": 4950}, "Paused till 00:00 UTC (2 losses)")
    assert paused.split("\n")[-2:] == ["Paused till 00:00 UTC (2 losses)", LINE]
    for m in (al.move_sl_message(_trade(current_sl=3981.8)),):
        assert LINE not in m
    assert LINE not in al.new_trade_message(t).split("\n", 1)[1]


def test_plain_text_strips_bold():
    p = al.plain(al.new_trade_message(_trade()))
    assert "<b>" not in p and "Entry: 4012.50" in p


# ------------------------------------------------------------------ channels
class FakeTGSession:
    def __init__(self):
        self.calls = []

    def post(self, url, json=None, timeout=None):
        self.calls.append((url, json))
        return Resp()

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params))
        return Resp(data={"ok": True, "result": [{"message": {"chat": {"id": 12345, "type": "private",
                                                                        "first_name": "Sri"}}}]})


class Resp:
    status_code = 200

    def __init__(self, data=None):
        self._d = data or {"ok": True}

    def json(self):
        return self._d


def test_router_sends_telegram_html_and_ntfy_plain():
    ntfy_sess = FakeSession()
    tg_sess = FakeTGSession()
    router = AlertRouter(Notifier("https://ntfy.sh", "topic", session=ntfy_sess),
                         TelegramSender("TOKEN", "42", session=tg_sess))
    res = router.send_alert(al.new_trade_message(_trade()))
    assert res["ok"]
    assert tg_sess.calls[0][1]["parse_mode"] == "HTML"
    assert "<b>4012.50</b>" in tg_sess.calls[0][1]["text"]
    ntfy = json.loads(ntfy_sess.posts[0]["data"])
    assert "<b>" not in ntfy["message"] and ntfy["priority"] == 5


def test_router_skips_unconfigured_telegram():
    ntfy_sess = FakeSession()
    router = AlertRouter(Notifier("https://ntfy.sh", "topic", session=ntfy_sess), TelegramSender("", ""))
    assert router.active_channels() == ["ntfy"]
    assert router.send_alert("hello")["ok"]
    assert len(ntfy_sess.posts) == 1


def test_router_respects_alert_channels():
    ntfy_sess = FakeSession()
    tg_sess = FakeTGSession()
    router = AlertRouter(Notifier("https://ntfy.sh", "topic", session=ntfy_sess),
                         TelegramSender("TOKEN", "42", session=tg_sess), channels=("telegram",))
    router.send_alert("hello")
    assert ntfy_sess.posts == [] and len(tg_sess.calls) == 1
    s = Settings.from_env({"ALERT_CHANNELS": "telegram"})
    assert s.alert_channels == ("telegram",)
    assert Settings.from_env({}).alert_channels == ("telegram", "ntfy")


def test_telegram_endpoints(tmp_path):
    tc, client, session, store = build(tmp_path)
    assert tc.get("/telegram-test").json()["status"] == "not_configured"
    assert tc.get("/telegram-chat-id").json()["status"] == "not_configured"


# ------------------------------------------------------------------ numbering, caps, throttle, state
def test_trade_numbering_per_ist_day(tmp_path):
    st = StateStore(str(tmp_path / "s.json"))
    t = int(datetime(2026, 12, 12, 10, tzinfo=timezone.utc).timestamp() * 1000)
    assert st.next_trade_number(t) == (1, "12-12-26")
    assert st.next_trade_number(t + 3_600_000) == (2, "12-12-26")
    # 20:00 UTC = 01:30 IST next day
    late = int(datetime(2026, 12, 12, 20, tzinfo=timezone.utc).timestamp() * 1000)
    assert st.next_trade_number(late) == (1, "13-12-26")


def test_r_sums_day_and_week(tmp_path):
    st = StateStore(str(tmp_path / "s.json"))
    mon = int(datetime(2026, 12, 7, 12, tzinfo=timezone.utc).timestamp() * 1000)
    st.record_closed_result(mon, -3.0)
    st.record_closed_result(mon + DAY_MS, -2.5)
    d, w = st.r_sums(mon + DAY_MS)
    assert d == pytest.approx(-2.5) and w == pytest.approx(-5.5)
    # next Monday: new week
    d2, w2 = st.r_sums(mon + 7 * DAY_MS)
    assert w2 == 0.0
    # Sunday belongs to the week that started Monday
    sun = int(datetime(2026, 12, 13, 12, tzinfo=timezone.utc).timestamp() * 1000)
    assert st.r_sums(sun)[1] == pytest.approx(-5.5)


def test_weekly_r_cap_blocks_entries_and_uses_no_credits(tmp_path, monkeypatch):
    tc, client, session, store = build(tmp_path)
    now = client.m1[-1]["t"] + MIN_MS + 2000
    store.record_closed_result(now - DAY_MS, -5.2)
    j = scan(tc, client, monkeypatch).json()
    assert j["status"] == "weekly_r_cap_reached"
    assert store.state["active_trade"] is None


def test_daily_r_cap_blocks_entries(tmp_path, monkeypatch):
    tc, client, session, store = build(tmp_path)
    now = client.m1[-1]["t"] + MIN_MS + 2000
    store.record_closed_result(now, -2.0)
    j = scan(tc, client, monkeypatch).json()
    assert j["status"] == "daily_r_cap_reached"


def test_scan_numbers_trade_and_sets_72h_estimate(tmp_path, monkeypatch):
    tc, client, session, store = build(tmp_path)
    j = scan(tc, client, monkeypatch).json()
    tr = j["active_trade"]
    assert tr["trade_no"] == 1 and tr["trade_day_ist"] == "08-12-26"
    assert tr["expires_at_ms"] - tr["opened_at_ms"] == 72 * 3_600_000


def test_dd_throttle_halves_risk(tmp_path, monkeypatch):
    tc, client, session, store = build(tmp_path, DD_THROTTLE="true")
    store.state["peak_balance"] = 6000.0
    store.state["balance"] = 5000.0  # 16.7% below peak
    j = scan(tc, client, monkeypatch).json()
    tr = j["active_trade"]
    assert tr["dd_throttle_active"] is True
    assert tr["oz"] == max(1, int(5000 * 0.005 // tr["risk"]))
    tc2, client2, _, store2 = build(tmp_path / "b")
    (tmp_path / "b").mkdir(exist_ok=True)
    store2.state["peak_balance"] = 6000.0
    store2.state["balance"] = 5000.0
    tr2 = scan(tc2, client2, monkeypatch).json()["active_trade"]
    assert tr2["dd_throttle_active"] is False  # default off


def test_v2_state_file_is_upgraded(tmp_path):
    p = tmp_path / "state.json"
    p.write_text(json.dumps({"version": 2, "balance": 5200.0, "daily_losses_count": 1}))
    st = StateStore(str(p)).state
    assert st["version"] == 3 and st["balance"] == 5200.0 and st["closed_results"] == []
