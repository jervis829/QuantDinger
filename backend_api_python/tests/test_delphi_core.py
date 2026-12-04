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
        assert float(line.split()[4]) == pytest.approx(float(value)), (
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
