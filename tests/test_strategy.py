import math

import pandas as pd
import pytest

from app.strategy import (DAY_MS, HOUR_MS, MIN_MS, MarketContext, V2Params, advance_trade, drop_unclosed, ema,
                          evaluate_c2, new_trade_state, size_position, weekday_daily)
from tests.helpers import bar, make_daily, make_long_setup, make_short_setup, shift


def run(m1, h1, h4, last_alert=None, skip=None, daily="auto", params=None, entry=None):
    if daily == "auto":
        # match the setup direction: SHORT setups need BEARISH daily, LONG setups BULLISH
        daily = make_daily("DOWN")
    ctx = MarketContext(m1, h1, h4, daily)
    return evaluate_c2(ctx, len(m1) - 1, last_alert if last_alert is not None else {}, skip or set(), params, entry)


def test_ema_matches_pandas_ewm_adjust_false():
    vals = [2000 + (i * 37 % 101) * 0.7 - (i % 7) for i in range(300)]
    for span in (20, 50):
        mine = ema(vals, span)
        ref = pd.Series(vals).ewm(span=span, adjust=False).mean().tolist()
        assert mine == pytest.approx(ref, abs=1e-9)


def test_drop_unclosed():
    c = [bar(0, 1, 1, 1, 1), bar(MIN_MS, 1, 1, 1, 1)]
    assert len(drop_unclosed(c, 2 * MIN_MS - 1)) == 1
    assert len(drop_unclosed(c, 2 * MIN_MS)) == 2


# ---------------- price-scaled zone / SL
def test_v2_short_signal_scaled_zone_and_sl():
    ev = run(*make_short_setup())
    assert ev["status"] == "base_signal", ev
    assert ev["side"] == "SHORT" and ev["v2"] is True, ev
    assert ev["level"] == 2010.0
    assert ev["entry"] == 2003.5
    assert ev["initial_sl"] == pytest.approx(2010.0 * 1.0018)
    assert ev["risk"] == pytest.approx(2010.0 * 1.0018 - 2003.5)
    assert ev["trail_trigger_price"] == pytest.approx(2003.5 - 4.5 * ev["risk"])
    assert ev["daily_trend"] == "BEARISH"
    assert ev["trend_4h"] == "DOWN" and ev["prev1h_color"] == "RED"


def test_v2_long_signal_scaled_sl():
    ev = run(*make_long_setup(), daily=make_daily("UP"))
    assert ev["status"] == "base_signal", ev
    assert ev["side"] == "LONG" and ev["v2"] is True, ev
    assert ev["level"] == 1990.0
    assert ev["initial_sl"] == pytest.approx(1990.0 * (1 - 0.0018))
    assert ev["trail_trigger_price"] == pytest.approx(1996.5 + 4.5 * ev["risk"])
    assert ev["daily_trend"] == "BULLISH"


def test_scaled_zone_rejects_touch_outside_pct_zone():
    m1, h1, h4 = make_short_setup()
    # level 2010: zone top = 2010 * 1.0018 = 2013.62; old $5 zone would allow 2014.5
    m1[-2] = bar(m1[-2]["t"], 2014.0, 2014.5, 2012.0, 2012.5)
    m1[-1] = bar(m1[-1]["t"], 2012.4, 2012.6, 2011.0, 2011.5)
    assert run(m1, h1, h4)["status"] == "no_setup"


def test_scaled_zone_accepts_inside_pct_zone():
    m1, h1, h4 = make_short_setup()
    m1[-2] = bar(m1[-2]["t"], 2012.0, 2013.5, 2008.0, 2008.5)  # 2013.5 <= 2013.618
    m1[-1] = bar(m1[-1]["t"], 2008.4, 2008.6, 2006.0, 2006.5)
    ev = run(m1, h1, h4)
    assert ev["status"] == "base_signal" and ev["v2"], ev


def test_bucket1_filters_still_apply():
    assert run(*make_short_setup(prev1h_color="GREEN"))["v2"] is False
    assert run(*make_short_setup(wick_ok=False))["v2"] is False
    assert run(*make_short_setup(trend="UP"))["v2"] is False
    assert run(*make_long_setup(prev1h_color="RED"), daily=make_daily("UP"))["v2"] is False


# ---------------- max SL cap / min risk
def test_max_risk_cap_20_usd():
    m1, h1, h4 = make_short_setup()
    ev = run(m1, h1, h4)
    risk = ev["risk"]
    assert risk < 20
    p_block = V2Params(max_risk_usd=risk - 0.01)
    ev2 = run(m1, h1, h4, params=p_block)
    assert ev2["status"] == "base_signal" and ev2["v2"] is False
    assert "max" in ev2["reject_reason"]
    p_ok = V2Params(max_risk_usd=risk)  # exactly at the cap is allowed (skip only if > cap)
    assert run(m1, h1, h4, params=p_ok)["v2"] is True
    assert V2Params().max_risk_usd == 20.0


def test_min_risk_rule():
    m1, h1, h4 = make_short_setup()
    ev = run(m1, h1, h4, params=V2Params(min_risk_usd=50.0, max_risk_usd=0))
    assert ev["v2"] is False and "minimum" in ev["reject_reason"]


# ---------------- Daily EMA trend filter
def test_daily_filter_blocks_counter_trend():
    ev = run(*make_short_setup(), daily=make_daily("UP"))
    assert ev["status"] == "base_signal" and ev["v2"] is False
    assert "Daily trend BULLISH" in ev["reject_reason"]
    ev = run(*make_long_setup(), daily=make_daily("DOWN"))
    assert ev["v2"] is False and "Daily trend BEARISH" in ev["reject_reason"]


def test_daily_weekend_candles_filtered_and_no_lookahead():
    d_with = make_daily("DOWN", include_weekends=True)
    d_without = make_daily("DOWN", include_weekends=False)
    assert len(d_with) > len(d_without)
    assert len(weekday_daily(d_with)) == len(d_without)
    m1, h1, h4 = make_short_setup()
    a = MarketContext(m1, h1, h4, d_with).daily_trend_at(m1[-1]["t"] + MIN_MS)
    b = MarketContext(m1, h1, h4, d_without).daily_trend_at(m1[-1]["t"] + MIN_MS)
    assert a["d_ema20"] == b["d_ema20"] and a["daily_trend"] == "BEARISH"
    # a daily candle of the signal's own UTC day must not be used (lookahead guard)
    sig = m1[-1]["t"] + MIN_MS
    same_day = (sig // DAY_MS) * DAY_MS
    poisoned = d_without + [bar(same_day, 9000, 9000, 9000, 9000, DAY_MS)]
    c = MarketContext(m1, h1, h4, poisoned).daily_trend_at(sig)
    assert c["d_ema20"] == b["d_ema20"]


def test_daily_matches_pandas_reference():
    d = make_daily("UP", include_weekends=True)
    wd = weekday_daily(d)
    ctx = MarketContext([bar(T, 1, 1, 1, 1) for T in (0, MIN_MS)], d1=d)
    closes = pd.Series([c["c"] for c in wd])
    ref20 = closes.ewm(span=20, adjust=False).mean().iloc[-1]
    ref50 = closes.ewm(span=50, adjust=False).mean().iloc[-1]
    got = ctx.daily_trend_at(wd[-1]["t"] + DAY_MS + 5 * HOUR_MS)
    assert got["d_ema20"] == pytest.approx(ref20, abs=1e-3)
    assert got["d_ema50"] == pytest.approx(ref50, abs=1e-3)
    assert got["daily_trend"] == "BULLISH"


# ---------------- Asia skip
def test_asia_hours_skipped_by_default():
    m1, h1, h4 = make_short_setup()
    d = make_daily("DOWN")
    # setup c2 closes ~14:02 UTC Tuesday; shift back 10h -> ~04:02 UTC (Asia skip 00-06 UTC)
    ms = -10 * HOUR_MS
    ev = run(shift(m1, ms), shift(h1, ms), shift(h4, ms), daily=shift(d, 0))
    assert ev["status"] == "base_signal", ev
    assert ev["signal_utc_hour"] in range(0, 7)
    assert ev["v2"] is False and "Asia" in ev["reject_reason"]
    # configurable: empty skip list -> allowed
    ev2 = run(shift(m1, ms), shift(h1, ms), shift(h4, ms), daily=d, params=V2Params(skip_utc_hours=set()))
    assert ev2["v2"] is True, ev2


def test_outside_asia_allowed():
    ev = run(*make_short_setup())
    assert ev["signal_utc_hour"] not in range(0, 7) and ev["v2"]


# ---------------- schedule / cooldown
def test_cooldown_blocks_same_level_within_30_min():
    m1, h1, h4 = make_short_setup()
    ev = run(m1, h1, h4)
    key = ev["cooldown_key"]
    assert run(m1, h1, h4, {key: ev["signal_time_ms"] - 10 * MIN_MS})["status"] == "cooldown_blocked"
    assert run(m1, h1, h4, {key: ev["signal_time_ms"] - 30 * MIN_MS})["status"] == "base_signal"


def test_weekend_skip():
    m1, h1, h4 = make_short_setup()
    ms = 4 * 24 * HOUR_MS  # Tuesday -> Saturday
    assert run(shift(m1, ms), shift(h1, ms), shift(h4, ms))["status"] == "weekend_skip"


def test_holiday_skip():
    m1, h1, h4 = make_short_setup()
    day = pd.Timestamp(m1[-1]["t"] + MIN_MS, unit="ms").strftime("%Y-%m-%d")
    assert run(m1, h1, h4, skip={day})["status"] == "holiday_skip"


def test_non_consecutive_c1_c2():
    m1, h1, h4 = make_short_setup()
    m1[-1] = dict(m1[-1], t=m1[-1]["t"] + MIN_MS)
    assert run(m1, h1, h4)["status"] == "c1_c2_not_consecutive"


# ---------------- v3 exits: 4H-ATR chandelier trail, dead trade, 72h max hold
def _long():
    return new_trade_state("LONG", 2000.0, 1990.0, 0)  # risk 10


def _short():
    return new_trade_state("SHORT", 2000.0, 2010.0, 0)


ATR5 = lambda t: 5.0  # 4H ATR = 5 -> trail distance 10


def test_trail_not_active_before_4_5r_and_initial_sl():
    tr = _long()
    m1 = [bar(0, 2000, 2044, 1999, 2040)]  # +4.4R
    assert advance_trade(tr, m1, atr4h_fn=ATR5) is None
    assert tr["trail_active"] is False and tr["current_sl"] == 1990.0
    m1.append(bar(MIN_MS, 2025, 2026, 1989, 1990))
    ex = advance_trade(tr, m1, atr4h_fn=ATR5)
    assert ex["result"] == "SL" and ex["exit_price"] == 1990.0


def test_chandelier_activates_at_4_5r():
    tr = _long()
    m1 = [bar(0, 2000, 2045, 1999, 2043)]  # exactly +4.5R
    assert advance_trade(tr, m1, atr4h_fn=ATR5) is None
    assert tr["trail_active"] is True
    assert tr["current_sl"] == pytest.approx(2045 - 10.0)
    # activation bar itself cannot stop out on the new trail (SL checked first, next bar)
    m1.append(bar(MIN_MS, 2043, 2044, 2036, 2037))
    assert advance_trade(tr, m1, atr4h_fn=ATR5) is None
    m1.append(bar(2 * MIN_MS, 2037, 2038, 2034, 2035))
    ex = advance_trade(tr, m1, atr4h_fn=ATR5)
    assert ex["result"] == "TRAIL" and ex["exit_price"] == pytest.approx(2035.0)


def test_chandelier_ratchets_only_forward_and_follows_atr():
    tr = _long()
    m1 = [bar(0, 2000, 2050, 1999, 2048)]      # best 2050 -> SL 2040
    advance_trade(tr, m1, atr4h_fn=ATR5)
    assert tr["current_sl"] == pytest.approx(2040.0)
    m1.append(bar(MIN_MS, 2048, 2049, 2041, 2042))  # pullback, best unchanged
    advance_trade(tr, m1, atr4h_fn=ATR5)
    assert tr["current_sl"] == pytest.approx(2040.0)
    # ATR widens to 8 (distance 16): candidate 2060-16 = 2044 > 2040 -> SL tightens to 2044
    m1.append(bar(2 * MIN_MS, 2042, 2060, 2042, 2058))
    advance_trade(tr, m1, atr4h_fn=lambda t: 8.0)
    assert tr["current_sl"] == pytest.approx(2044.0)
    # ATR widens to 20: candidate 2062-40 = 2022 < 2044 -> SL never loosens
    m1.append(bar(3 * MIN_MS, 2058, 2062, 2050, 2060))
    advance_trade(tr, m1, atr4h_fn=lambda t: 20.0)
    assert tr["current_sl"] == pytest.approx(2044.0) and tr["best_price"] == 2062


def test_chandelier_short_side():
    tr = _short()
    m1 = [bar(0, 2000, 2001, 1950, 1955)]  # +5R -> SL = 1950 + 10 = 1960
    advance_trade(tr, m1, atr4h_fn=ATR5)
    assert tr["trail_active"] and tr["current_sl"] == pytest.approx(1960.0)
    m1.append(bar(MIN_MS, 1955, 1961, 1954, 1960))
    ex = advance_trade(tr, m1, atr4h_fn=ATR5)
    assert ex["result"] == "TRAIL" and ex["exit_price"] == pytest.approx(1960.0)


def test_fallback_to_1r_trail_when_atr_missing():
    tr = _long()
    advance_trade(tr, [bar(0, 2000, 2045, 1999, 2043)])
    assert tr["trail_active"] and tr["current_sl"] == pytest.approx(2035.0)


def test_stop_checked_before_best_update_same_bar():
    tr = _long()
    advance_trade(tr, [bar(0, 2000, 2045, 1999, 2043)], atr4h_fn=ATR5)  # SL -> 2035
    ex = advance_trade(tr, [bar(0, 2000, 2045, 1999, 2043), bar(MIN_MS, 2043, 2080, 2034, 2070)], atr4h_fn=ATR5)
    assert ex["result"] == "TRAIL" and ex["exit_price"] == pytest.approx(2035.0)


def test_gap_beyond_stop_fills_at_open():
    tr = _long()
    ex = advance_trade(tr, [bar(0, 1985, 1986, 1984, 1985)])
    assert ex["result"] == "SL" and ex["exit_price"] == 1985


def test_incremental_equals_full_replay():
    bars = [bar(k * MIN_MS, 2000 + k * 0.5, 2001 + k * 0.5, 1999.5 + k * 0.5, 2000.5 + k * 0.5) for k in range(120)]
    full = _long()
    ex_full = advance_trade(full, bars, atr4h_fn=ATR5)
    inc = _long()
    ex_inc = None
    for k in range(len(bars)):
        ex_inc = advance_trade(inc, bars[: k + 1], atr4h_fn=ATR5)
        if ex_inc:
            break
    assert ex_full == ex_inc
    for key in ("current_sl", "best_price", "trail_active", "bars_checked"):
        assert full[key] == inc[key]


def test_dead_trade_exit_after_1080_bars_if_never_plus_1r():
    tr = _long()
    m1 = [bar(k * MIN_MS, 2000, 2005, 1999, 2000) for k in range(1079)]  # best +0.5R
    assert advance_trade(tr, m1) is None
    m1.append(bar(1079 * MIN_MS, 2000, 2001, 1999, 2000.5))
    ex = advance_trade(tr, m1)
    assert ex["result"] == "DEAD" and ex["exit_price"] == 2000.5 and ex["bars_held"] == 1080


def test_no_dead_exit_if_plus_1r_was_reached():
    tr = _long()
    m1 = [bar(0, 2000, 2010, 1999, 2005)]  # +1.0R touched
    m1 += [bar(k * MIN_MS, 2000, 2001, 1999, 2000) for k in range(1, 1200)]
    assert advance_trade(tr, m1) is None
    assert tr["bars_checked"] == 1200


def test_time_exit_after_4320_bars():
    tr = _long()
    m1 = [bar(0, 2000, 2012, 1999, 2005)]  # reached +1R so the dead-trade stop does not apply
    m1 += [bar(k * MIN_MS, 2000, 2001, 1999, 2000) for k in range(1, 4319)]
    assert advance_trade(tr, m1) is None
    m1.append(bar(4319 * MIN_MS, 2000, 2001, 1999, 2000.5))
    ex = advance_trade(tr, m1)
    assert ex["result"] == "TIME" and ex["exit_price"] == 2000.5 and ex["bars_held"] == 4320


def test_bars_before_entry_ignored():
    tr = _long()
    m1 = [bar(-MIN_MS, 2000, 2001, 1980, 2000), bar(0, 2000, 2001, 1999, 2000)]
    assert advance_trade(tr, m1) is None


# ---------------- sizing
def test_dynamic_lot_sizing_floor_and_min():
    s = size_position(5000, 12.5)       # budget 50 -> 4 oz
    assert s["lot_size"] == 0.04 and s["oz"] == 4 and s["actual_risk_usd"] == 50.0
    s = size_position(5000, 12.0)       # 4.166 -> floor 4
    assert s["oz"] == 4
    s = size_position(5000, 7.3)        # 6.849 -> 6
    assert s["lot_size"] == 0.06 and s["actual_risk_usd"] == pytest.approx(43.8)
    s = size_position(5000, 80.0)       # < 1 oz -> min 0.01 lot
    assert s["lot_size"] == 0.01 and s["oz"] == 1
    s = size_position(31234.56, 10.0)   # 31.23 -> 31
    assert s["lot_size"] == 0.31
    s = size_position(5000, 10.0, risk_pct=0.005)
    assert s["lot_size"] == 0.02
    assert math.isclose(size_position(1000, 3)["oz"], 3)
