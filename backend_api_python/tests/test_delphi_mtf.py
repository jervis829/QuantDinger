"""Tests for Delphi VIII, the three-timeframe design.

The whole strategy is three decisions: which clock has the bias, whether the
one-hour bar has finished a pullback, and how big the position is given the
distance to the stop. Each of the three is a pure function here, because a bug
in any of them produces a plausible equity curve rather than an error.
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
    "mtf_risk_frac": 0.005,
    "mtf_partial_at_r": 1.0,
    "mtf_partial_frac": 0.5,
    "mtf_stop_buffer_atr": 0.3,
    "mtf_max_gross": 1.0,
    "mtf_min_day_bars": 18,
}


def _state(mtf):
    return {
        "day": [],
        "d_closes": [],
        "d_ema_fast": 0.0,
        "d_ema_slow": 0.0,
        "h4_closes": [],
        "h4_highs": [],
        "h4_lows": [],
        "h4_swing_low": 0.0,
        "h4_swing_high": 0.0,
        "h4_ema_fast": 0.0,
        "h4_ema_slow": 0.0,
        "h4_high": 0.0,
        "h4_low": 0.0,
        "h4_close": 0.0,
        "h4_key": None,
        "diag": {"days_dropped": 0, "gross_capped": 0},
    }


def test_a_trend_needs_price_and_the_stack_to_agree(mtf):
    # price above the slow average and the fast above it: up. One of the three
    # disagreeing is not a weaker up, it is not an up.
    assert mtf._trend([110.0], 105.0, 100.0) == (True, False)
    assert mtf._trend([90.0], 95.0, 100.0) == (False, True)
    # price above the slow average but the fast below it: a turn, not a trend
    assert mtf._trend([110.0], 98.0, 100.0) == (False, False)
    # nothing seeded yet
    assert mtf._trend([], 0.0, 0.0) == (False, False)


def test_a_day_is_only_closed_with_enough_hours_in_it(mtf):
    state = _state(mtf)
    # 17 one-hour closes: a data gap, not a quiet day. Folding it in would drag
    # the daily EMA toward a close that never traded.
    for _ in range(17):
        state["day"].append(100.0)
    mtf._close_day(state, PARAMS)
    assert state["d_closes"] == []
    assert state["diag"]["days_dropped"] == 1

    for _ in range(18):
        state["day"].append(101.0)
    mtf._close_day(state, PARAMS)
    assert state["d_closes"] == [101.0]
    assert state["d_ema_fast"] == pytest.approx(101.0)   # seeded, not averaged with zero


def test_four_hour_buckets_close_on_the_boundary(mtf):
    state = _state(mtf)
    mtf._roll_4h(state, 0, 10.0, 9.0, 9.5, PARAMS)
    mtf._roll_4h(state, 3600000, 11.0, 9.5, 10.5, PARAMS)
    assert state["h4_closes"] == []                      # still inside the bucket
    assert state["h4_high"] == 11.0 and state["h4_low"] == 9.0

    mtf._roll_4h(state, 14400000, 12.0, 10.0, 11.5, PARAMS)
    assert state["h4_closes"] == [10.5]                  # the first three closed
    assert state["h4_high"] == 12.0                      # and the new bucket started


def test_position_size_comes_from_the_stop_distance(mtf):
    state = _state(mtf)
    # 10,000 equity, price 100, stop 2 away (2%): risking 0.5% needs 25 units
    assert mtf._size(10000.0, 100.0, 2.0, PARAMS, state) == pytest.approx(25.0)
    # twice the stop distance, half the position: same risk either way
    assert mtf._size(10000.0, 100.0, 4.0, PARAMS, state) == pytest.approx(12.5)


def test_the_gross_cap_binds_before_the_risk_rule_does(mtf):
    state = _state(mtf)
    # a 0.1% stop would ask for 5x the equity; the cap says 1x, and says so
    quantity = mtf._size(10000.0, 100.0, 0.1, PARAMS, state)
    assert quantity == pytest.approx(100.0)
    assert state["diag"]["gross_capped"] == 1


def test_a_missing_equity_or_stop_sizes_to_nothing(mtf):
    state = _state(mtf)
    assert mtf._size(0.0, 100.0, 2.0, PARAMS, state) == 0.0
    assert mtf._size(10000.0, 100.0, 0.0, PARAMS, state) == 0.0
    assert mtf._size(10000.0, 0.0, 2.0, PARAMS, state) == 0.0


# ---------------------------------------------------------------- the open trade
def _open_state(mtf, side="long", entry=100.0, stop=98.0):
    state = _state(mtf)
    state.update({
        "side": side,
        "entry_px": entry,
        "stop_px": stop,
        "r_dist": abs(entry - stop),
        "partial_done": False,
    })
    state["diag"].update({"partials": 0, "trail_raises": 0, "orders": 0})
    return state


def test_a_swing_is_only_confirmed_by_the_bar_after_it(mtf):
    state = _state(mtf)
    state["h4_lows"] = [100.0, 95.0]
    state["h4_highs"] = [105.0, 104.0]
    mtf._scan_swings(state)
    assert state["h4_swing_low"] == 0.0        # 95 might still be the low

    state["h4_lows"] = [100.0, 95.0, 97.0]     # 95 is lower than both neighbours
    state["h4_highs"] = [105.0, 104.0, 106.0]
    mtf._scan_swings(state)
    assert state["h4_swing_low"] == 95.0
    assert state["h4_swing_high"] == 0.0       # 104 was not a high


def test_r_progress_is_measured_from_the_risk_the_trade_took(mtf):
    state = _open_state(mtf, "long", 100.0, 98.0)
    assert mtf._r_progress(state, "long", 100.0) == pytest.approx(0.0)
    assert mtf._r_progress(state, "long", 102.0) == pytest.approx(1.0)

    short = _open_state(mtf, "short", 100.0, 102.0)
    assert mtf._r_progress(short, "short", 98.0) == pytest.approx(1.0)


def test_the_stop_only_ever_ratchets_toward_the_trade(mtf):
    state = _open_state(mtf, "long", 100.0, 98.0)
    state["h4_swing_low"] = 101.0
    mtf._trail_stop(state, "long", 1.0, PARAMS)
    assert state["stop_px"] == pytest.approx(100.7)     # 101 - 0.3 ATR

    state["h4_swing_low"] = 96.0                        # structure fell away
    mtf._trail_stop(state, "long", 1.0, PARAMS)
    assert state["stop_px"] == pytest.approx(100.7)     # the stop does not follow it down
    assert state["diag"]["trail_raises"] == 1


def test_half_is_banked_at_one_r_and_the_rest_goes_to_break_even(mtf, monkeypatch):
    state = _open_state(mtf, "long", 100.0, 98.0)
    placed = []
    monkeypatch.setattr(mtf, "order_target", lambda symbol, qty, **kw: placed.append((qty, kw)), raising=False)
    monkeypatch.setattr(mtf, "get_position", lambda symbol: type("P", (), {"amount": 40.0})(), raising=False)

    # not yet at 1R: nothing happens
    assert mtf._bank_half(state, PARAMS, "BTC", "long", 101.9) is False
    assert placed == []

    assert mtf._bank_half(state, PARAMS, "BTC", "long", 102.0) is True
    assert placed[0][0] == pytest.approx(20.0)          # half left on
    assert placed[0][1]["reason"] == "mtf_partial"
    assert state["stop_px"] == pytest.approx(100.0)     # break-even, not the old stop
    assert state["partial_done"] is True

    # and it never banks twice
    assert mtf._bank_half(state, PARAMS, "BTC", "long", 110.0) is False
    assert len(placed) == 1


def test_break_even_never_loosens_a_stop_that_is_already_tighter(mtf, monkeypatch):
    state = _open_state(mtf, "long", 100.0, 98.0)
    state["stop_px"] = 100.5
    monkeypatch.setattr(mtf, "order_target", lambda *a, **kw: None, raising=False)
    monkeypatch.setattr(mtf, "get_position", lambda symbol: type("P", (), {"amount": 10.0})(), raising=False)
    mtf._bank_half(state, PARAMS, "BTC", "long", 102.0)
    assert state["stop_px"] == pytest.approx(100.5)
