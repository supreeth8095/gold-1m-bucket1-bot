"""Unit & integration tests for the locked Range (sideways-market) strategy (v3.2.0)."""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app import alerts as al
from app.alerts import AlertRouter, TelegramSender
from app.config import Settings
from app.main import create_app
from app.notifier import Notifier
from app.range_strategy import (
    MAX_HOLD_MIN,
    RangeRunner,
    advance_range_trade,
    compute_efficiency,
    compute_monthly_eff12m,
    evaluate_h1_entry,
)
from app.state import StateStore
from app.strategy import DAY_MS, HOUR_MS, MIN_MS
from tests.helpers import bar, make_short_setup
from tests.test_alarm import FakeTG
from tests.test_api import FakeClient, FakeSession

# Real 2026 trades extracted from m1_research/pa_range/champion_range_trades.csv + d1/h1 caches
PARITY_FIXTURES = json.loads("[{\"entry_time\": \"2026-10-07 23:00:00+00:00\", \"entry\": 4106.095, \"risk_pts\": 3.730000000000473, \"h1_bar\": {\"t\": 1791410400000, \"o\": 4114.475, \"h\": 4115.965, \"l\": 4102.865, \"c\": 4106.255, \"ct\": 1791413999999}, \"d1_bars\": [{\"t\": 1788825600000, \"o\": 4422.615, \"h\": 4442.705, \"l\": 4345.015, \"c\": 4349.635, \"ct\": 1788911999999}, {\"t\": 1788912000000, \"o\": 4349.825, \"h\": 4433.785, \"l\": 4340.965, \"c\": 4393.995, \"ct\": 1788998399999}, {\"t\": 1788998400000, \"o\": 4393.955, \"h\": 4435.108, \"l\": 4310.999, \"c\": 4315.004, \"ct\": 1789084799999}, {\"t\": 1789084800000, \"o\": 4315.014, \"h\": 4402.268, \"l\": 4291.951, \"c\": 4347.508, \"ct\": 1789171199999}, {\"t\": 1789257600000, \"o\": 4333.305, \"h\": 4342.168, \"l\": 4321.585, \"c\": 4332.555, \"ct\": 1789343999999}, {\"t\": 1789344000000, \"o\": 4332.555, \"h\": 4355.277, \"l\": 4253.438, \"c\": 4287.979, \"ct\": 1789430399999}, {\"t\": 1789430400000, \"o\": 4288.075, \"h\": 4317.245, \"l\": 4261.105, \"c\": 4283.275, \"ct\": 1789516799999}, {\"t\": 1789516800000, \"o\": 4283.395, \"h\": 4366.525, \"l\": 4234.665, \"c\": 4271.405, \"ct\": 1789603199999}, {\"t\": 1789603200000, \"o\": 4271.285, \"h\": 4380.815, \"l\": 4266.005, \"c\": 4346.125, \"ct\": 1789689599999}, {\"t\": 1789689600000, \"o\": 4346.005, \"h\": 4399.365, \"l\": 4334.105, \"c\": 4376.595, \"ct\": 1789775999999}, {\"t\": 1789862400000, \"o\": 4374.525, \"h\": 4381.695, \"l\": 4368.375, \"c\": 4372.315, \"ct\": 1789948799999}, {\"t\": 1789948800000, \"o\": 4372.255, \"h\": 4383.165, \"l\": 4322.335, \"c\": 4368.317, \"ct\": 1790035199999}, {\"t\": 1790035200000, \"o\": 4368.392, \"h\": 4375.67, \"l\": 4291.245, \"c\": 4363.645, \"ct\": 1790121599999}, {\"t\": 1790121600000, \"o\": 4363.435, \"h\": 4369.185, \"l\": 4274.215, \"c\": 4288.295, \"ct\": 1790207999999}, {\"t\": 1790208000000, \"o\": 4288.185, \"h\": 4302.865, \"l\": 4243.925, \"c\": 4264.545, \"ct\": 1790294399999}, {\"t\": 1790294400000, \"o\": 4264.685, \"h\": 4315.545, \"l\": 4254.405, \"c\": 4282.805, \"ct\": 1790380799999}, {\"t\": 1790467200000, \"o\": 4275.875, \"h\": 4280.175, \"l\": 4255.945, \"c\": 4259.855, \"ct\": 1790553599999}, {\"t\": 1790553600000, \"o\": 4259.985, \"h\": 4260.615, \"l\": 4110.585, \"c\": 4127.065, \"ct\": 1790639999999}, {\"t\": 1790640000000, \"o\": 4126.935, \"h\": 4187.495, \"l\": 4113.155, \"c\": 4184.585, \"ct\": 1790726399999}, {\"t\": 1790726400000, \"o\": 4184.555, \"h\": 4219.185, \"l\": 4147.175, \"c\": 4155.675, \"ct\": 1790812799999}, {\"t\": 1790812800000, \"o\": 4155.755, \"h\": 4192.625, \"l\": 4138.905, \"c\": 4181.735, \"ct\": 1790899199999}, {\"t\": 1790899200000, \"o\": 4181.585, \"h\": 4225.886, \"l\": 4125.075, \"c\": 4135.815, \"ct\": 1790985599999}, {\"t\": 1791072000000, \"o\": 4139.955, \"h\": 4148.095, \"l\": 4132.585, \"c\": 4142.165, \"ct\": 1791158399999}, {\"t\": 1791158400000, \"o\": 4142.055, \"h\": 4170.135, \"l\": 4122.965, \"c\": 4134.025, \"ct\": 1791244799999}, {\"t\": 1791244800000, \"o\": 4134.275, \"h\": 4184.135, \"l\": 4103.805, \"c\": 4165.695, \"ct\": 1791331199999}], \"expected_sl\": 4102.365, \"expected_tp\": 4357.893}, {\"entry_time\": \"2026-11-12 15:00:00+00:00\", \"entry\": 3869.615, \"risk_pts\": 4.024999999999636, \"h1_bar\": {\"t\": 1794492000000, \"o\": 3889.87, \"h\": 3909.095, \"l\": 3866.09, \"c\": 3869.725, \"ct\": 1794495599999}, \"d1_bars\": [{\"t\": 1791936000000, \"o\": 4154.975, \"h\": 4170.165, \"l\": 4073.325, \"c\": 4111.625, \"ct\": 1792022399999}, {\"t\": 1792022400000, \"o\": 4111.725, \"h\": 4177.428, \"l\": 4111.095, \"c\": 4155.865, \"ct\": 1792108799999}, {\"t\": 1792108800000, \"o\": 4155.748, \"h\": 4198.821, \"l\": 4147.045, \"c\": 4165.275, \"ct\": 1792195199999}, {\"t\": 1792281600000, \"o\": 4162.335, \"h\": 4185.745, \"l\": 4155.255, \"c\": 4184.735, \"ct\": 1792367999999}, {\"t\": 1792368000000, \"o\": 4184.579, \"h\": 4190.315, \"l\": 4131.215, \"c\": 4132.085, \"ct\": 1792454399999}, {\"t\": 1792454400000, \"o\": 4132.048, \"h\": 4155.268, \"l\": 4111.485, \"c\": 4113.815, \"ct\": 1792540799999}, {\"t\": 1792540800000, \"o\": 4113.815, \"h\": 4145.641, \"l\": 4104.615, \"c\": 4125.215, \"ct\": 1792627199999}, {\"t\": 1792627200000, \"o\": 4125.121, \"h\": 4125.975, \"l\": 4020.915, \"c\": 4023.449, \"ct\": 1792713599999}, {\"t\": 1792713600000, \"o\": 4023.449, \"h\": 4034.285, \"l\": 3975.328, \"c\": 3995.211, \"ct\": 1792799999999}, {\"t\": 1792886400000, \"o\": 3998.471, \"h\": 4003.881, \"l\": 3988.931, \"c\": 3997.331, \"ct\": 1792972799999}, {\"t\": 1792972800000, \"o\": 3997.191, \"h\": 4029.715, \"l\": 3977.801, \"c\": 4005.275, \"ct\": 1793059199999}, {\"t\": 1793059200000, \"o\": 4005.705, \"h\": 4065.511, \"l\": 3988.985, \"c\": 4062.591, \"ct\": 1793145599999}, {\"t\": 1793145600000, \"o\": 4062.555, \"h\": 4081.964, \"l\": 4024.264, \"c\": 4054.195, \"ct\": 1793231999999}, {\"t\": 1793232000000, \"o\": 4054.425, \"h\": 4068.604, \"l\": 4005.145, \"c\": 4007.664, \"ct\": 1793318399999}, {\"t\": 1793318400000, \"o\": 4007.764, \"h\": 4018.555, \"l\": 3869.984, \"c\": 3874.585, \"ct\": 1793404799999}, {\"t\": 1793491200000, \"o\": 3869.055, \"h\": 3902.054, \"l\": 3869.055, \"c\": 3898.064, \"ct\": 1793577599999}, {\"t\": 1793577600000, \"o\": 3898.064, \"h\": 3970.065, \"l\": 3890.905, \"c\": 3947.776, \"ct\": 1793663999999}, {\"t\": 1793664000000, \"o\": 3947.784, \"h\": 3970.884, \"l\": 3895.285, \"c\": 3938.105, \"ct\": 1793750399999}, {\"t\": 1793750400000, \"o\": 3938.275, \"h\": 4071.487, \"l\": 3919.63, \"c\": 4065.335, \"ct\": 1793836799999}, {\"t\": 1793836800000, \"o\": 4065.335, \"h\": 4146.785, \"l\": 4061.045, \"c\": 4085.474, \"ct\": 1793923199999}, {\"t\": 1793923200000, \"o\": 4085.47, \"h\": 4106.66, \"l\": 4027.175, \"c\": 4069.545, \"ct\": 1794009599999}, {\"t\": 1794096000000, \"o\": 4064.935, \"h\": 4073.105, \"l\": 4054.115, \"c\": 4055.417, \"ct\": 1794182399999}, {\"t\": 1794182400000, \"o\": 4055.375, \"h\": 4148.578, \"l\": 4054.67, \"c\": 4138.697, \"ct\": 1794268799999}, {\"t\": 1794268800000, \"o\": 4138.595, \"h\": 4141.147, \"l\": 4013.365, \"c\": 4038.715, \"ct\": 1794355199999}, {\"t\": 1794355200000, \"o\": 4038.715, \"h\": 4066.787, \"l\": 3977.995, \"c\": 3978.511, \"ct\": 1794441599999}], \"expected_sl\": 3865.59, \"expected_tp\": 4204.4826}]")


def utc_ms(y, m, d, h=0, mi=0):
    return int(datetime(y, m, d, h, mi, tzinfo=timezone.utc).timestamp() * 1000)


def make_daily_series(before_ms: int, n: int = 300, sideways: bool = True,
                      box_lo: float = 4000.0, box_hi: float = 4040.0) -> list[dict]:
    """Build n weekday daily bars ending strictly before before_ms's UTC day."""
    day0 = (before_ms // DAY_MS) * DAY_MS
    days = []
    d = day0
    while len(days) < n:
        d -= DAY_MS
        if datetime.fromtimestamp(d / 1000, tz=timezone.utc).weekday() < 5:
            days.append(d)
    days.sort()
    out = []
    mid = (box_lo + box_hi) / 2.0
    for i, t in enumerate(days):
        if sideways:
            # Oscillate back and forth inside [box_lo, box_hi] -> low 12m & 10d efficiency (~0.02)
            c = mid + (6.0 if i % 2 == 0 else -6.0)
            o = mid - (4.0 if i % 2 == 0 else -4.0)
            h = box_hi if i >= len(days) - 10 else mid + 15.0
            l = box_lo if i >= len(days) - 10 else mid - 15.0
            out.append(bar(t, o, h, l, c, DAY_MS))
        else:
            # Smooth monotonic trend -> efficiency = 1.0
            px = 2500.0 + i * 4.0
            out.append(bar(t, px - 2.0, px + 5.0, px - 5.0, px, DAY_MS))
    return out


def make_sweep_h1(h1_open_ms: int, box_lo: float = 4000.0, low: float = 3999.0, close: float = 4002.0) -> dict:
    return bar(h1_open_ms, close + 1.0, close + 3.0, low, close, HOUR_MS)


def build_range_app(tmp_path, d1, h1, m1=None, h4=None, **env_overrides):
    m1_s, h1_s, h4_s = make_short_setup()
    m1_use = m1 if m1 is not None else m1_s
    h4_use = h4 if h4 is not None else h4_s
    env = {
        "STATE_FILE": str(tmp_path / "state.json"),
        "NTFY_TOPIC": "unit-test-topic",
        "TELEGRAM_BOT_TOKEN": "TOKEN",
        "TELEGRAM_CHAT_ID": "42",
        "ALERT_CHANNELS": "telegram",
    }
    env.update(env_overrides)
    settings = Settings.from_env(env)
    client = FakeClient(m1_use, h1, h4_use, d1)
    tg = FakeTG()
    ntfy = Notifier(settings.ntfy_base_url, settings.ntfy_topic, settings.dry_run, session=FakeSession())
    notifier = AlertRouter(ntfy, TelegramSender("TOKEN", "42", session=tg), settings.alert_channels, settings.dry_run)
    store = StateStore(settings.state_file, settings.account_balance)
    app = create_app(settings, client=client, notifier=notifier, store=store)
    return TestClient(app), app, client, tg, store


# ------------------------------------------------------------------ 1. Regime gate
def test_monthly_eff12m_gate_sideways_vs_trending():
    now = utc_ms(2027, 1, 5, 12, 0)
    d1_sw = make_daily_series(now, n=300, sideways=True)
    d1_tr = make_daily_series(now, n=300, sideways=False)
    eff_sw = compute_monthly_eff12m(d1_sw, now)
    eff_tr = compute_monthly_eff12m(d1_tr, now)
    assert eff_sw is not None and eff_sw < 0.15
    assert eff_tr is not None and eff_tr > 0.90
    # Deterministic across mid-month restarts: same eff12m on Jan 1 and Jan 20
    assert compute_monthly_eff12m(d1_sw, utc_ms(2027, 1, 1, 1, 0)) == pytest.approx(eff_sw)
    assert compute_monthly_eff12m(d1_sw, utc_ms(2027, 1, 20, 15, 0)) == pytest.approx(eff_sw)


def test_startup_and_monthly_flip_regime_alerts_deduped(tmp_path):
    now_jan = utc_ms(2027, 1, 2, 10, 0)
    d1_sw = make_daily_series(now_jan, n=300, sideways=True)
    h1 = [bar(now_jan - 2 * HOUR_MS, 4020, 4025, 4015, 4020, HOUR_MS)]
    _, app, _, tg, store = build_range_app(tmp_path, d1_sw, h1)
    runner: RangeRunner = app.state.range_runner

    # First tick after deploy -> sends ONE startup regime message (ON)
    res1 = runner.tick(now_jan, fetched={"d1": d1_sw, "h1": h1, "m1": []})
    assert res1["active"] is True
    assert len(tg.of("sendMessage")) == 1
    msg1 = tg.of("sendMessage")[0]["text"]
    assert "Range strategy ON this month" in msg1 and "Sideways market" in msg1

    # Second tick same month -> NO duplicate alert
    runner.tick(now_jan + HOUR_MS, fetched={"d1": d1_sw, "h1": h1, "m1": []})
    assert len(tg.of("sendMessage")) == 1

    # Reload from disk (simulating restart) -> still NO duplicate alert
    store2 = StateStore(store.path, 5000.0)
    runner2 = RangeRunner(app.state.settings, store2, app.state.scanner.client, app.state.notifier, app.state.alarm)
    runner2.tick(now_jan + 2 * HOUR_MS, fetched={"d1": d1_sw, "h1": h1, "m1": []})
    assert len(tg.of("sendMessage")) == 1

    # Next month (Feb 2027) flips to trending -> sends ONE flip OFF message
    now_feb = utc_ms(2027, 2, 1, 8, 0)
    d1_tr = make_daily_series(now_feb, n=300, sideways=False)
    res_feb = runner2.tick(now_feb, fetched={"d1": d1_tr, "h1": h1, "m1": []})
    assert res_feb["active"] is False
    assert len(tg.of("sendMessage")) == 2
    msg2 = tg.of("sendMessage")[1]["text"]
    assert "Range strategy OFF this month" in msg2 and "Trending market" in msg2

    # March stays trending -> NO spam when regime doesn't flip
    now_mar = utc_ms(2027, 3, 1, 8, 0)
    d1_tr3 = make_daily_series(now_mar, n=300, sideways=False)
    runner2.tick(now_mar, fetched={"d1": d1_tr3, "h1": h1, "m1": []})
    assert len(tg.of("sendMessage")) == 2


# ------------------------------------------------------------------ 2. Entry, SL, TP, backtest parity
def test_entry_filters_and_bounds():
    now = utc_ms(2027, 1, 5, 12, 0)
    d1 = make_daily_series(now, n=60, sideways=True, box_lo=4000.0, box_hi=4040.0)
    h1_t = utc_ms(2027, 1, 5, 10, 0)

    # Valid sweep & reclaim: low=3999.0 (<4000), close=4002.0 (>4000, <4018), SL=3998.5, risk=3.5
    ev = evaluate_h1_entry(make_sweep_h1(h1_t, 4000.0, low=3999.0, close=4002.0), d1)
    assert ev["signal"] is True
    assert ev["sl"] == pytest.approx(3998.5)
    assert ev["risk"] == pytest.approx(3.5)
    assert ev["tp"] == pytest.approx(4000.0 + 1.2 * 40.0)

    # SL too tight (< $2): low=3999.8, close=4000.5 -> SL=3999.3, risk=1.2
    ev_tight = evaluate_h1_entry(make_sweep_h1(h1_t, 4000.0, low=3999.8, close=4000.5), d1)
    assert ev_tight["signal"] is False and ev_tight["reason"] == "sl_too_tight"

    # SL too wide (> $6): low=3994.0, close=4001.0 -> SL=3993.5, risk=7.5
    ev_wide = evaluate_h1_entry(make_sweep_h1(h1_t, 4000.0, low=3994.0, close=4001.0), d1)
    assert ev_wide["signal"] is False and ev_wide["reason"] == "sl_too_wide"

    # Close above lower 45% of box (box 4000..4040 -> 45% = 4018)
    ev_hi = evaluate_h1_entry(make_sweep_h1(h1_t, 4000.0, low=3999.0, close=4020.0), d1)
    assert ev_hi["signal"] is False and ev_hi["reason"] == "close_above_45pct_box"

    # Trending 10-day efficiency >= 0.30 -> skipped
    d1_tr = make_daily_series(now, n=60, sideways=False)
    ev_tr = evaluate_h1_entry(make_sweep_h1(h1_t, 2700.0, low=2699.0, close=2702.0), d1_tr)
    assert ev_tr["signal"] is False and ev_tr["reason"] == "eff10d_above_max"


def test_backtest_parity_against_champion_range_trades_csv():
    assert len(PARITY_FIXTURES) >= 2
    for fx in PARITY_FIXTURES:
        ev = evaluate_h1_entry(fx["h1_bar"], fx["d1_bars"], entry_override=fx["entry"])
        assert ev["signal"] is True, fx["entry_time"]
        assert ev["risk"] == pytest.approx(fx["risk_pts"], abs=1e-4)
        assert ev["sl"] == pytest.approx(fx["expected_sl"], abs=1e-4)
        assert ev["tp"] == pytest.approx(fx["expected_tp"], abs=1e-4)


# ------------------------------------------------------------------ 3. Trade exits, limits, dedupe, Telegram layout
def test_trade_sl_tp_and_48h_time_stop():
    t0 = utc_ms(2027, 1, 5, 11, 0)
    base = {"entry": 4002.0, "sl": 3998.5, "tp": 4048.0, "risk": 3.5,
            "opened_at_ms": t0, "last_checked_end_ms": t0, "bars_held_min": 0}

    # Worst-case ordering: same bar touches both SL and TP -> SL wins
    tr1 = dict(base)
    ex1 = advance_range_trade(tr1, [bar(t0, 4002.0, 4060.0, 3990.0, 4050.0, MIN_MS)], bar_minutes=1)
    assert ex1 is not None and ex1["result"] == "SL" and ex1["exit_price"] == pytest.approx(3998.5)

    # TP hit
    tr2 = dict(base)
    ex2 = advance_range_trade(tr2, [bar(t0, 4002.0, 4050.0, 4001.0, 4049.0, MIN_MS)], bar_minutes=1)
    assert ex2 is not None and ex2["result"] == "TP" and ex2["exit_price"] == pytest.approx(4048.0)

    # 48h time stop (48 x 1H bars = 2,880 min)
    tr3 = dict(base)
    flat_h1 = [bar(t0 + i * HOUR_MS, 4010.0, 4015.0, 4005.0, 4012.0, HOUR_MS) for i in range(48)]
    ex3 = advance_range_trade(tr3, flat_h1, bar_minutes=60)
    assert ex3 is not None and ex3["result"] == "TIME" and ex3["exit_price"] == pytest.approx(4012.0)
    assert tr3["bars_held_min"] == MAX_HOLD_MIN


def test_end_to_end_range_entry_close_telegram_layout_and_dedupe(tmp_path):
    h1_t = utc_ms(2027, 1, 5, 10, 0)
    now = h1_t + HOUR_MS + 5000
    d1 = make_daily_series(now, n=300, sideways=True, box_lo=4000.0, box_hi=4040.0)
    h1 = [make_sweep_h1(h1_t, 4000.0, low=3999.0, close=4002.0)]
    _, app, _, tg, store = build_range_app(tmp_path, d1, h1, RANGE_NOTIFY_REGIME="false")
    runner: RangeRunner = app.state.range_runner

    res = runner.tick(now, fetched={"d1": d1, "h1": h1, "m1": []})
    assert res["active"] is True
    tr = res["active_trade"]
    assert tr is not None and tr["side"] == "LONG" and tr["entry"] == pytest.approx(4002.0)
    # 0.5% of $5,000 = $25 risk; risk_pts = 3.5 -> floor(25/3.5 / 1) = 7 oz = 0.07 lot
    assert tr["lot_size"] == pytest.approx(0.07)
    msgs = tg.of("sendMessage")
    assert len(msgs) == 1
    entry_txt = msgs[0]["text"]
    assert entry_txt.startswith(al.LINE + "\n")
    assert not entry_txt.endswith(al.LINE)
    assert "Range Trade 1 of 05-01-27" in entry_txt
    assert "<b>4002.00</b>" in entry_txt and "<b>3998.50</b>" in entry_txt and "<b>4048.00</b>" in entry_txt
    assert msgs[0].get("reply_markup") is not None  # Got it alarm button attached

    # Re-ticking same 1H bar does NOT duplicate entry
    runner.tick(now + 60_000, fetched={"d1": d1, "h1": h1, "m1": []})
    assert len(tg.of("sendMessage")) == 1

    # Hit TP on a 1m bar -> closes trade, updates range balance only (v3 balance untouched at $5,000)
    m1_tp = [bar(h1_t + HOUR_MS, 4002.0, 4050.0, 4001.0, 4049.0, MIN_MS)]
    res2 = runner.tick(h1_t + HOUR_MS + 2 * MIN_MS, fetched={"d1": d1, "h1": h1, "m1": m1_tp})
    assert res2["active_trade"] is None
    assert store.state["balance"] == 5000.0  # v3 paper balance untouched
    assert store.state["range"]["balance"] > 5000.0
    assert len(tg.of("sendMessage")) == 2
    close_txt = tg.of("sendMessage")[1]["text"]
    assert not close_txt.startswith(al.LINE)
    assert close_txt.endswith("\n" + al.LINE)
    assert "CLOSED — Range Trade 1 of 05-01-27" in close_txt


def test_max_two_trades_per_utc_day_and_cooldown(tmp_path):
    d_base = utc_ms(2027, 1, 5, 8, 0)
    d1 = make_daily_series(d_base, n=300, sideways=True, box_lo=4000.0, box_hi=4040.0)
    h1_1 = make_sweep_h1(d_base, 4000.0, low=3999.0, close=4002.0)
    _, app, _, tg, store = build_range_app(tmp_path, d1, [h1_1], RANGE_NOTIFY_REGIME="false")
    runner: RangeRunner = app.state.range_runner

    # Trade 1 opens at 09:00 UTC, closes at 09:05 UTC by SL
    runner.tick(d_base + HOUR_MS + 1000, fetched={"d1": d1, "h1": [h1_1], "m1": []})
    assert store.state["range"]["active_trade"] is not None
    m1_sl1 = [bar(d_base + HOUR_MS + 4 * MIN_MS, 4002.0, 4002.0, 3997.0, 3998.0, MIN_MS)]
    runner.tick(d_base + HOUR_MS + 6 * MIN_MS, fetched={"d1": d1, "h1": [h1_1], "m1": m1_sl1})
    assert store.state["range"]["active_trade"] is None

    # 10:00 UTC bar (55 min after exit at 09:05) -> blocked by 60m cooldown
    h1_cool = make_sweep_h1(d_base + HOUR_MS, 4000.0, low=3999.0, close=4002.0)
    runner.tick(d_base + 2 * HOUR_MS + 1000, fetched={"d1": d1, "h1": [h1_1, h1_cool], "m1": []})
    assert store.state["range"]["active_trade"] is None

    # 11:00 UTC bar (>= 60m after exit) -> Trade 2 opens, then closes at 11:05
    h1_2 = make_sweep_h1(d_base + 2 * HOUR_MS, 4000.0, low=3999.0, close=4002.0)
    runner.tick(d_base + 3 * HOUR_MS + 1000, fetched={"d1": d1, "h1": [h1_1, h1_cool, h1_2], "m1": []})
    assert store.state["range"]["active_trade"] is not None
    m1_sl2 = [bar(d_base + 3 * HOUR_MS + 4 * MIN_MS, 4002.0, 4002.0, 3997.0, 3998.0, MIN_MS)]
    runner.tick(d_base + 3 * HOUR_MS + 6 * MIN_MS, fetched={"d1": d1, "h1": [h1_1, h1_cool, h1_2], "m1": m1_sl2})
    assert store.state["range"]["active_trade"] is None

    # 14:00 UTC bar (same UTC day, past cooldown) -> blocked by max 2/day
    h1_3 = make_sweep_h1(d_base + 5 * HOUR_MS, 4000.0, low=3999.0, close=4002.0)
    runner.tick(d_base + 6 * HOUR_MS + 1000, fetched={"d1": d1, "h1": [h1_1, h1_cool, h1_2, h1_3], "m1": []})
    assert store.state["range"]["active_trade"] is None


# ------------------------------------------------------------------ 4. Isolation & /health
def test_range_exception_never_breaks_v3_scan(tmp_path, monkeypatch):
    m1, h1, h4 = make_short_setup()
    now = m1[-1]["t"] + MIN_MS + 2000
    d1 = make_daily_series(now, n=300, sideways=False)
    tc, app, _, tg, store = build_range_app(tmp_path, d1, h1, m1=m1, h4=h4, RANGE_NOTIFY_REGIME="false")
    monkeypatch.setattr("app.scanner.now_ms", lambda: now)

    def boom(*args, **kwargs):
        raise RuntimeError("simulated range failure")

    monkeypatch.setattr(app.state.range_runner, "_tick_locked", boom)
    r = tc.get("/scan")
    assert r.status_code == 200
    j = r.json()
    assert j["status"] == "ok"
    assert j["range"]["status"] == "error"
    assert "simulated range failure" in j["range"]["error"]

    h = tc.get("/health").json()
    assert h["version"] == "3.2.0"
    assert h["range"]["enabled"] is True
    assert "simulated range failure" in (h["range"]["last_error"] or "")
