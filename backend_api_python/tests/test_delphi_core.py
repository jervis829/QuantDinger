"""Tests for the Delphi VII regime core and its local runner.

The core has no entry gate to test, so what needs pinning is the arithmetic
that decides exposure: annualised volatility from daily closes, the vol-target
sizing (including the floor and the gross cap), and the sign of the target.
A sizing bug here does not throw -- it just makes every backtest quietly
wrong -- which is exactly the class of bug that cost this project a week of
"0 bars" confusion.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

DELPHI = Path(__file__).resolve().parents[2] / "docs" / "strategies" / "delphi"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def core():
    return _load("delphi_v7_core_under_test", DELPHI / "delphi_v7_core.py")


@pytest.fixture(scope="module")
def runner():
    if str(DELPHI) not in sys.path:
        sys.path.insert(0, str(DELPHI))
    return _load("run_core_backtest_under_test", DELPHI / "run_core_backtest.py")


PARAMS = {
    "core_target_vol": 0.35,
    "core_max_gross": 1.00,
    "core_vol_floor": 0.15,
    "core_rebalance_band": 0.12,
}


def test_realised_vol_is_annualised(core):
    # A daily +1%/-1% alternation has a 1.03% sample stdev over a 20-return
    # window; annualised by sqrt(365) that is ~19.6%. Pinning it stops a silent
    # sqrt(365) -> sqrt(24) slip, which would make every position 3.9x too
    # large.
    closes = [100.0]
    for i in range(40):
        closes.append(closes[-1] * (1.01 if i % 2 == 0 else 0.99))

    vol = core._realised_vol(closes, 20)

    assert vol == pytest.approx(0.01 * (20 / 19) ** 0.5 * (365 ** 0.5), rel=1e-6)


def test_realised_vol_needs_a_full_window(core):
    assert core._realised_vol([100.0, 101.0, 102.0], 20) == 0.0


def test_target_frac_is_inverse_to_vol(core):
    assert core._target_frac(None, 0.50, PARAMS, True, False) == pytest.approx(0.70)

    # half the volatility, twice the position -- if the cap lets it through
    roomy = dict(PARAMS, core_max_gross=2.0)
    assert core._target_frac(None, 0.25, roomy, True, False) == pytest.approx(1.40)
    # and the cap does bind at the default
    assert core._target_frac(None, 0.25, PARAMS, True, False) == pytest.approx(1.00)


def test_target_frac_caps_at_max_gross_and_floor(core):
    # sigma below the floor must be treated as the floor, not as free leverage
    assert core._target_frac(None, 0.01, PARAMS, True, False) == pytest.approx(1.00)

    wide = dict(PARAMS, core_max_gross=2.0)
    assert core._target_frac(None, 0.01, wide, True, False) == pytest.approx(2.0)


def test_target_frac_signs_and_flat(core):
    assert core._target_frac(None, 0.50, PARAMS, False, True) == pytest.approx(-0.70)
    assert core._target_frac(None, 0.50, PARAMS, False, False) == 0.0


def test_every_core_variant_changes_something_intended(runner):
    by_id = {v["id"]: v["params"] for v in runner.build_variants()}
    expected = {
        "core": set(),
        "core_long_only": {"core_enable_short"},
        "core_no_trail": {"core_trail_atr_d"},
        "core_trail3": {"core_trail_atr_d"},
        "core_lever2": {"core_target_vol", "core_max_gross"},
        "core_long_2x": {"core_enable_short", "core_target_vol", "core_max_gross"},
    }

    assert set(by_id) == set(expected)
    for vid, keys in expected.items():
        changed = {k for k in by_id[vid] if by_id[vid][k] != runner.BASE[k]}
        assert changed == keys, f"{vid} changed {changed}, expected {keys}"


def test_variant_defaults_are_the_strategy_defaults(runner, core):
    """The runner's BASE must not drift from the file it runs.

    A wrong BASE does not fail anything: it just means the "default" row is not
    the strategy anybody reads when they open delphi_v7_core.py.
    """
    source = (DELPHI / "delphi_v7_core.py").read_text(encoding="utf-8")
    for key, value in runner.BASE.items():
        if key == "trade_start":
            continue
        assert f"{key} " in source, f"{key} is not declared in the strategy"
        assert f'"{key}", ' in source, f"{key} has no default in _read_params"
        line = next(l for l in source.splitlines() if l.startswith(f"# @param {key} "))
        declared_type, declared = line.split()[3], line.split()[4]
        if declared_type == "str":
            assert declared == value, f"{line} disagrees with BASE[{key}]={value}"
        else:
            assert float(declared) == pytest.approx(float(value)), (
                f"{line} disagrees with BASE[{key}]={value}"
            )


def test_code_for_swaps_the_instrument(runner):
    code = runner.code_for("Crypto:ETH/USDT@swap")

    assert 'INSTRUMENT = "Crypto:ETH/USDT@swap"' in code
    assert 'INSTRUMENT = "Crypto:BTC/USDT@swap"' not in code


def test_needs_order_enters_and_exits_exactly_once(core):
    """`order_target_percent(symbol, 0)` on a flat bar is not free.

    The first version returned True whenever the target was flat, held or not,
    so a run that changed its mind 23 times sent about 2500 orders -- one per
    flat bar -- and paid commission on each.
    """
    f = core._needs_order
    assert f(0.0, 0.0, 0.0, 0.25, 1.0, 999999, 24) is False   # flat, stay flat
    assert f(0.6, 0.0, 0.0, 0.25, 1.0, 999999, 24) is True    # flat, want exposure
    assert f(0.0, 0.6, 0.6, 0.25, 1.0, 999999, 24) is True    # holding, want flat


def test_needs_order_forces_a_fix_when_the_book_is_wrong(core):
    f = core._needs_order
    # sign flipped: long book, short target
    assert f(-0.5, 0.6, 0.6, 0.25, 1.0, 0, 24) is True
    # drift through the cap, regardless of the band or the schedule
    assert f(0.9, 1.6, 0.9, 0.25, 1.0, 0, 24) is True


def test_needs_order_waits_for_the_schedule(core):
    f = core._needs_order
    # drift is worth acting on, but too soon after the last order
    assert f(0.9, 0.5, 0.5, 0.25, 1.0, 3, 24) is False
    assert f(0.9, 0.5, 0.5, 0.25, 1.0, 25, 24) is True
    # within the band: not worth the commission, scheduled or not
    assert f(0.9, 0.8, 0.8, 0.25, 1.0, 999, 24) is False


def test_the_cap_holds_when_the_order_is_expressed_in_quantity(core):
    """Sizing must not go through a helper that multiplies by leverage.

    ``order_target_percent(0.33)`` buys 0.99x equity at 3x leverage, because the
    contract defines percent as buying power. The first run of this strategy
    averaged 1.62x under a 1.00 cap for exactly that reason. The margin that
    matters is the quantity, so the source must compute one -- and must not call
    the percent helper anywhere.
    """
    import ast

    source = (DELPHI / "delphi_v7_core.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    calls = {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }

    assert "order_target" in calls
    assert "order_target_percent" not in calls
    assert "order_target_value" not in calls
    assert "order_target(symbol, target * equity / close" in source


def test_ema_periods_become_the_conventional_alphas(core):
    """2/(n+1), from the parameter, not from a constant.

    If this drifts, every sweep row silently describes a different strategy
    than its label says, and the ranking becomes noise with names.
    """

    class Context:
        params = {"core_fast_ema": 10, "core_slow_ema": 30, "core_macd_slow": 26}

    params = core._read_params(Context())

    assert params["core_fast_alpha"] == pytest.approx(2 / 11)
    assert params["core_slow_alpha"] == pytest.approx(2 / 31)
    assert params["core_macd_slow_alpha"] == pytest.approx(2 / 27)


def test_default_periods_reproduce_the_original_constants(core):
    """EMA20/50 must be bit-identical to the hardcoded alphas they replaced."""

    class Context:
        params = {}

    params = core._read_params(Context())

    assert params["core_fast_alpha"] == pytest.approx(0.0952380952380952)   # 2/21
    assert params["core_slow_alpha"] == pytest.approx(0.0392156862745098)   # 2/51


def test_sweep_grid_changes_only_variants_it_names(runner):
    grid = runner.sweep_variants()
    ids = [item["id"] for item in grid]

    assert len(ids) == len(set(ids))
    # the first row must be the current default, or the sweep has no baseline
    assert grid[0]["id"] == "ema20_50"
    assert grid[0]["params"] == runner.SWEEP_BASE

    for item in grid[1:]:
        changed = {k for k in item["params"] if item["params"][k] != runner.SWEEP_BASE[k]}
        assert changed, f"{item['id']} changes nothing"
        assert changed <= set(runner.BASE), f"{item['id']} sets unknown keys {changed}"

    # the sweep is long-only on purpose: shorts lost on 7 of 8 symbols
    assert all(item["params"]["core_enable_short"] == 0 for item in grid)


def test_paired_difference_against_the_default(runner):
    """The leader must be distinguishable, not merely first."""
    flat = [{"symbol": "BTC", "calmar": 1.5}, {"symbol": "ETH", "calmar": 1.5}]

    mean, t_stat = runner._paired_vs_baseline(flat, {"BTC": 1.0, "ETH": 1.0})
    assert mean == pytest.approx(0.5)
    # identical gaps carry no evidence: zero spread, not infinite confidence
    assert t_stat == 0.0

    mixed = [
        {"symbol": "BTC", "calmar": 2.0},
        {"symbol": "ETH", "calmar": 1.1},
        {"symbol": "SOL", "calmar": 1.4},
    ]
    mean, t_stat = runner._paired_vs_baseline(mixed, {"BTC": 1.0, "ETH": 1.0, "SOL": 1.0})
    assert mean == pytest.approx(0.5)
    assert t_stat == pytest.approx(1.89, abs=0.01)


def test_paired_difference_ignores_symbols_the_baseline_lacks(runner):
    mean, t_stat = runner._paired_vs_baseline(
        [{"symbol": "BTC", "calmar": 2.0}, {"symbol": "NEW", "calmar": 9.0}],
        {"BTC": 1.0},
    )
    assert mean == 0.0 and t_stat == 0.0  # one symbol is not a comparison


HARD_P = {"core_hard_stop_atr_d": 1.0, "core_trail_atr_d": 6.0}


def test_the_fixed_stop_is_measured_from_the_entry(core):
    # entry 100, daily ATR 2, one ATR of room -> the stop sits at 98 and stays
    # at 98 however far the trade runs. A chandelier cannot do this: it only
    # moves up, which is why a risk budget cannot be expressed against it.
    assert core._hard_stop_breached("long", 97.9, 100.0, 2.0, HARD_P) is True
    assert core._hard_stop_breached("long", 98.1, 100.0, 2.0, HARD_P) is False
    # the same distance above the entry, for the mirrored side
    assert core._hard_stop_breached("short", 102.1, 100.0, 2.0, HARD_P) is True
    assert core._hard_stop_breached("short", 101.9, 100.0, 2.0, HARD_P) is False


def test_the_fixed_stop_is_off_by_default(core):
    off = {"core_hard_stop_atr_d": 0.0, "core_trail_atr_d": 6.0}

    # every recorded run must be reproducible: with the stop off, nothing fires
    assert core._hard_stop_breached("long", 1.0, 100.0, 2.0, off) is False
    # and without an entry price there is no distance to measure
    assert core._hard_stop_breached("long", 1.0, 0.0, 2.0, HARD_P) is False
    # a flat book has nothing to stop out
    assert core._hard_stop_breached("", 1.0, 100.0, 2.0, HARD_P) is False


def test_the_runner_accepts_the_fixed_stop_override(runner):
    # --params validates its keys against BASE; a missing key is a hard error,
    # which is how a typo in the flag is meant to fail
    assert "core_hard_stop_atr_d" in runner.BASE
    assert runner.BASE["core_hard_stop_atr_d"] == 0.0
