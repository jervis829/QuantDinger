"""Tests for Delphi VIII v2, the three-timeframe cascade.

The strategy is four layers, and each one is a pure function here, because a bug
in any of them produces a plausible equity curve rather than an error:

    daily permits -> 4H locates -> 1H times -> 4H structure stops

The two that used to be wrong and are therefore tested hardest are the leg
bookkeeping (the pullback segment must be measured from the leg extreme, and a
new extreme must restart it) and the stop (4H structure, and a wider buffer on
the short side).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

DELPHI = Path(__file__).resolve().parents[2] / "docs" / "strategies" / "delphi"


@pytest.fixture(scope="module")
def mtf():
    spec = importlib.util.spec_from_file_location("delphi_v8_mtf_under_test", DELPHI / "delphi_v8_mtf.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["delphi_v8_mtf_under_test"] = module
    spec.loader.exec_module(module)
    return module


PARAMS = {
    "alpha_fast": 2.0 / 21.0,
    "alpha_slow": 2.0 / 51.0,
    "mtf_fast": 20,
    "mtf_slow": 50,
    "mtf_min_day_bars": 18,
    "mtf_depth_min": 0.5,
    "mtf_depth_max": 2.0,
    "mtf_zone_bars": 12,
    "mtf_atr4h_period": 24,
    "mtf_buffer_atr": 0.3,
    "mtf_short_buffer_atr": 0.45,
    "mtf_min_stop_pct": 0.01,
    "mtf_max_stop_atr": 3.0,
    "mtf_enable_short": 1,
    "mtf_partial_at_r": 2.0,
    "mtf_partial_frac": 0.5,
    "mtf_risk_frac": 0.005,
    "mtf_max_gross": 1.0,
    "mtf_cooldown_bars": 6,
    "mtf_max_entries_per_leg": 2,
    "mtf_scale_1h": 0,
}


def _state(mtf, **extra):
    state = {
        "last_ts": None,
        "prev_close": 0.0,
        "day_key": None,
        "h4_key": None,
        "day": [],
        "d_closes": [],
        "d_ema_fast": 0.0,
        "d_ema_slow": 0.0,
        "h4_high": 0.0,
        "h4_low": 0.0,
        "h4_close": 0.0,
        "h4_closes": [],
        "h4_highs": [],
        "h4_lows": [],
        "h4_trs": [],
        "h4_last_close": 0.0,
        "h4_ema_fast": 0.0,
        "h4_ema_slow": 0.0,
        "h4_swing_low": 0.0,
        "h4_swing_high": 0.0,
        "leg_side": "",
        "leg_ext": 0.0,
        "leg_opp": 0.0,
        "leg_zone_bars": 0,
        "leg_entries": 0,
        "leg_locked": False,
        "h1_ext": 0.0,
        "h1_opp": 0.0,
        "h1_ext_ref": 0.0,
        "ema_1h_fast": 0.0,
        "side": "",
        "entry_px": 0.0,
        "stop_px": 0.0,
        "r_dist": 0.0,
        "partial_done": False,
        "cooldown": 0,
        "diag": {
            "days_dropped": 0, "gross_capped": 0, "partials": 0, "trail_raises": 0,
            "orders": 0, "stop_band_reject": 0, "no_equity": 0, "entries": 0,
        },
    }
    state.update(extra)
    return state


# ------------------------------------------------------------------- the clocks
def test_a_trend_needs_price_and_the_stack_to_agree(mtf):
    assert mtf._trend([110.0], 105.0, 100.0) == (True, False)
    assert mtf._trend([90.0], 95.0, 100.0) == (False, True)
    # price above the slow average but the fast below it: a turn, not a trend
    assert mtf._trend([110.0], 98.0, 100.0) == (False, False)
    assert mtf._trend([], 0.0, 0.0) == (False, False)


def test_a_day_is_only_closed_with_enough_hours_in_it(mtf):
    state = _state(mtf)
    for _ in range(17):
        state["day"].append(100.0)
    mtf._close_day(state, PARAMS)
    assert state["d_closes"] == []
    assert state["diag"]["days_dropped"] == 1

    for _ in range(18):
        state["day"].append(101.0)
    mtf._close_day(state, PARAMS)
    assert state["d_closes"] == [101.0]
    assert state["d_ema_fast"] == pytest.approx(101.0)


def test_four_hour_buckets_close_on_the_boundary(mtf):
    state = _state(mtf)
    mtf._roll_4h(state, 0, 10.0, 9.0, 9.5, PARAMS)
    mtf._roll_4h(state, 3600000, 11.0, 9.5, 10.5, PARAMS)
    assert state["h4_closes"] == []
    assert state["h4_high"] == 11.0 and state["h4_low"] == 9.0

    mtf._roll_4h(state, 14400000, 12.0, 10.0, 11.5, PARAMS)
    assert state["h4_closes"] == [10.5]
    assert state["h4_highs"] == [11.0]
    assert state["h4_high"] == 12.0


# ------------------------------------------------------------- the leg and depth
def _uptrend_state(mtf, **extra):
    return _state(mtf, h4_closes=[101.0], h4_ema_fast=100.0, h4_ema_slow=99.0, **extra)


def test_a_new_leg_extreme_restarts_the_pullback_segment(mtf):
    state = _uptrend_state(mtf, leg_side="long", leg_ext=100.0, leg_opp=96.0)
    # price makes a lower low but no new high: the segment deepens
    mtf._leg_update(state, 99.0, 95.0)
    assert state["leg_ext"] == pytest.approx(100.0)
    assert state["leg_opp"] == pytest.approx(95.0)
    # a new high restarts the segment, so the old low can never be the stop again
    mtf._leg_update(state, 104.0, 101.0)
    assert state["leg_ext"] == pytest.approx(104.0)
    assert state["leg_opp"] == pytest.approx(101.0)


def test_a_stack_flip_starts_the_opposite_leg_from_scratch(mtf):
    state = _state(mtf, leg_side="long", leg_ext=100.0, leg_opp=96.0,
                   leg_zone_bars=5, leg_entries=2, leg_locked=True)
    # fast below slow, price below slow: the long premise is gone, and the short
    # one starts here -- with none of the long leg's counters carried over
    state.update({"h4_ema_fast": 95.0, "h4_ema_slow": 100.0, "h4_closes": [94.0]})
    mtf._leg_update(state, 95.0, 93.0)
    assert state["leg_side"] == "short"
    assert state["leg_ext"] == pytest.approx(93.0)
    assert state["leg_opp"] == pytest.approx(95.0)
    assert state["leg_zone_bars"] == 0
    assert state["leg_entries"] == 0
    assert state["leg_locked"] is False


def test_a_flat_stack_wipes_the_leg(mtf):
    state = _state(mtf, leg_side="long", leg_ext=100.0, leg_opp=96.0,
                   leg_zone_bars=5, leg_entries=2, leg_locked=True)
    # fast and slow are level: neither side holds, so there is no leg to trade
    state.update({"h4_ema_fast": 100.0, "h4_ema_slow": 100.0, "h4_closes": [100.0]})
    mtf._leg_update(state, 100.0, 99.0)
    assert state["leg_side"] == ""
    assert state["leg_ext"] == 0.0 and state["leg_opp"] == 0.0
    assert state["leg_entries"] == 0
    assert state["leg_locked"] is False


def test_a_short_leg_mirrors_the_long_one(mtf):
    state = _state(mtf)
    state.update({"h4_ema_fast": 95.0, "h4_ema_slow": 100.0, "h4_closes": [94.0]})
    mtf._leg_update(state, 99.0, 93.0)
    assert state["leg_side"] == "short"
    assert state["leg_ext"] == pytest.approx(93.0)   # the low
    assert state["leg_opp"] == pytest.approx(99.0)   # the high since it
    mtf._leg_update(state, 101.0, 94.0)
    assert state["leg_ext"] == pytest.approx(93.0)
    assert state["leg_opp"] == pytest.approx(101.0)


def test_depth_is_measured_from_the_leg_extreme_in_four_hour_atrs(mtf):
    state = _state(mtf, leg_side="long", leg_ext=120.0, leg_opp=117.0)
    assert mtf._depth(state, "long", 120.0, 2.0) == pytest.approx(0.0)
    assert mtf._depth(state, "long", 118.0, 2.0) == pytest.approx(1.0)
    state.update({"leg_side": "short", "leg_ext": 100.0})
    assert mtf._depth(state, "short", 102.0, 2.0) == pytest.approx(1.0)
    # no ATR yet: no depth, rather than a divide by zero
    assert mtf._depth(state, "short", 102.0, 0.0) == 0.0


# -------------------------------------------------------------------- the stop
def test_the_short_side_gets_a_wider_buffer(mtf):
    long_stop = mtf._stop_price("long", 117.0, 2.0, PARAMS)
    short_stop = mtf._stop_price("short", 117.0, 2.0, PARAMS)
    assert long_stop == pytest.approx(117.0 - 0.3 * 2.0)
    assert short_stop == pytest.approx(117.0 + 0.45 * 2.0)
    # the asymmetry is the point: up-wicks are longer than down-wicks
    assert (short_stop - 117.0) > (117.0 - long_stop)


def test_a_swing_is_only_confirmed_by_the_bar_after_it(mtf):
    state = _state(mtf, h4_lows=[100.0, 95.0], h4_highs=[105.0, 104.0])
    mtf._scan_swings(state)
    assert state["h4_swing_low"] == 0.0

    state["h4_lows"] = [100.0, 95.0, 97.0]
    state["h4_highs"] = [105.0, 104.0, 106.0]
    mtf._scan_swings(state)
    assert state["h4_swing_low"] == 95.0
    assert state["h4_swing_high"] == 0.0


def test_a_stop_inside_the_cost_band_is_refused_not_widened(mtf):
    state = _state(mtf)
    # 0.5% away on a 100 price: below the 1% floor
    mtf._enter(None, state, PARAMS, "BTC", "long", 100.0, 99.5, 2.0, 10000.0)
    assert state["side"] == ""
    assert state["diag"]["stop_band_reject"] == 1
    assert state["leg_locked"] is True     # do not retry this zone every bar


def test_a_stop_wider_than_the_structure_can_justify_is_refused(mtf):
    state = _state(mtf)
    # 7.0 away on an ATR of 2.0 = 3.5 ATR, past the 3.0 cap
    mtf._enter(None, state, PARAMS, "BTC", "long", 100.0, 93.0, 2.0, 10000.0)
    assert state["side"] == ""
    assert state["diag"]["stop_band_reject"] == 1


# --------------------------------------------------------------------- sizing
def test_position_size_comes_from_the_stop_distance(mtf):
    state = _state(mtf)
    # 10,000 equity, price 100, stop 2 away (2%): risking 0.5% needs 25 units
    assert mtf._size(10000.0, 100.0, 2.0, PARAMS, state) == pytest.approx(25.0)
    # twice the stop distance, half the position: same risk either way
    assert mtf._size(10000.0, 100.0, 4.0, PARAMS, state) == pytest.approx(12.5)


def test_the_gross_cap_binds_before_the_risk_rule_does(mtf):
    state = _state(mtf)
    quantity = mtf._size(10000.0, 100.0, 0.1, PARAMS, state)
    assert quantity == pytest.approx(100.0)
    assert state["diag"]["gross_capped"] == 1


def test_a_missing_equity_or_stop_sizes_to_nothing(mtf):
    state = _state(mtf)
    assert mtf._size(0.0, 100.0, 2.0, PARAMS, state) == 0.0
    assert mtf._size(10000.0, 100.0, 0.0, PARAMS, state) == 0.0
    assert mtf._size(10000.0, 0.0, 2.0, PARAMS, state) == 0.0


# --------------------------------------------------------------- the open trade
def _open_state(mtf, side="long", entry=100.0, stop=97.0):
    return _state(mtf, side=side, entry_px=entry, stop_px=stop,
                  r_dist=abs(entry - stop), partial_done=False)


def test_r_progress_is_measured_from_the_risk_the_trade_took(mtf):
    state = _open_state(mtf, "long", 100.0, 97.0)
    assert mtf._r_progress(state, "long", 100.0) == pytest.approx(0.0)
    assert mtf._r_progress(state, "long", 106.0) == pytest.approx(2.0)
    short = _open_state(mtf, "short", 100.0, 103.0)
    assert mtf._r_progress(short, "short", 94.0) == pytest.approx(2.0)


def test_half_is_banked_at_two_r_not_one(mtf, monkeypatch):
    state = _open_state(mtf, "long", 100.0, 97.0)
    placed = []
    monkeypatch.setattr(mtf, "order_target", lambda s, q, **kw: placed.append((q, kw)), raising=False)
    monkeypatch.setattr(mtf, "get_position", lambda s: type("P", (), {"amount": 40.0})(), raising=False)

    # +1R was the old trigger; at a 40% win rate it caps the payoff below break-even
    assert mtf._bank_half(state, PARAMS, "BTC", "long", 103.0) is False
    assert placed == []

    assert mtf._bank_half(state, PARAMS, "BTC", "long", 106.0) is True
    assert placed[0][0] == pytest.approx(20.0)
    assert placed[0][1]["reason"] == "mtf_partial"
    assert state["stop_px"] == pytest.approx(100.0)
    assert state["partial_done"] is True
    assert mtf._bank_half(state, PARAMS, "BTC", "long", 120.0) is False
    assert len(placed) == 1


def test_turning_the_partial_off_leaves_the_trade_on_its_stop(mtf, monkeypatch):
    state = _open_state(mtf, "long", 100.0, 97.0)
    monkeypatch.setattr(mtf, "order_target", lambda *a, **kw: None, raising=False)
    monkeypatch.setattr(mtf, "get_position", lambda s: type("P", (), {"amount": 10.0})(), raising=False)
    off = dict(PARAMS, mtf_partial_at_r=0.0)
    assert mtf._bank_half(state, off, "BTC", "long", 130.0) is False
    assert state["partial_done"] is False


def test_the_stop_only_ever_ratchets_toward_the_trade(mtf):
    state = _open_state(mtf, "long", 100.0, 97.0)
    state["h4_swing_low"] = 101.0
    mtf._trail_stop(state, "long", 2.0, PARAMS)
    assert state["stop_px"] == pytest.approx(100.4)     # 101 - 0.3 * 2.0 ATR

    state["h4_swing_low"] = 96.0                        # structure fell away
    mtf._trail_stop(state, "long", 2.0, PARAMS)
    assert state["stop_px"] == pytest.approx(100.4)     # the stop does not follow it down
    assert state["diag"]["trail_raises"] == 1
