"""Tests for the pilot's order-size preflight.

The tool exists because at 1000U the exchange minimum is the same order of
magnitude as the position the strategy wants. A wrong answer here is not a
number being off -- it is an order that gets rejected, or a position nine times
larger than the backtest believed it was.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

DELPHI = Path(__file__).resolve().parents[2] / "docs" / "strategies" / "delphi"


@pytest.fixture(scope="module")
def preflight():
    spec = importlib.util.spec_from_file_location("pilot_preflight_under_test", DELPHI / "pilot_preflight.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["pilot_preflight_under_test"] = module
    spec.loader.exec_module(module)
    return module


def rule(price, min_amount=0.0, step=0.0, min_notional=0.0):
    return {"price": price, "min_amount": min_amount, "amount_step": step, "min_notional": min_notional}


def test_quantities_round_down_to_the_lot_step_never_up(preflight):
    assert preflight.floor_to_step(3.0899, 0.01) == pytest.approx(3.08)
    assert preflight.floor_to_step(0.0009, 0.001) == pytest.approx(0.0)
    assert preflight.floor_to_step(24.9, 1.0) == pytest.approx(24.0)
    # a zero step means "no lot rule", not "no trade"
    assert preflight.floor_to_step(7.77, 0.0) == pytest.approx(7.77)


def test_a_size_inside_the_rules_is_ok(preflight):
    # 333 sleeve at 18.5% wants 61.7U; 3.08 LINK at 20 is 61.6U
    row = preflight.check_symbol("LINK", rule(20.0, 0.01, 0.01, 5.0), 61.7, 333.0, 0.30)
    assert row["verdict"] == "OK"
    assert row["actual"] == pytest.approx(61.60, rel=1e-3)
    assert row["risk_sleeve_pct"] == pytest.approx(row["actual"] * 0.30 / 333.0)


def test_the_exchange_minimum_can_be_larger_than_the_target(preflight):
    # BTC: one lot is 110U against a 61.7U target -- COARSE, and the risk column
    # shows the minimum imposing 33U of risk on a 333U sleeve
    row = preflight.check_symbol("BTC", rule(110000.0, 0.001, 0.001, 100.0), 61.7, 333.0, 0.30)
    assert row["verdict"] == "COARSE"
    assert row["actual"] == pytest.approx(110.0)
    assert row["risk_sleeve"] == pytest.approx(33.0)
    assert row["risk_sleeve_pct"] == pytest.approx(33.0 / 333.0)


def test_a_minimum_larger_than_the_sleeve_is_a_no(preflight):
    row = preflight.check_symbol("BTC", rule(110000.0, 0.001, 0.001, 90000.0), 18.5, 100.0, 0.30)
    assert row["verdict"] == "NO"
    assert "smallest legal order" in row["reason"]


def test_the_minimum_quantity_can_bind_instead_of_the_notional(preflight):
    # min_notional is trivial here; the binding rule is 0.1 units, which at
    # 1000 a unit is 100U -- worse than the 110U/61.7U case above
    row = preflight.check_symbol("X", rule(1000.0, 0.1, 0.01, 1.0), 61.7, 333.0, 0.30)
    assert row["actual"] == pytest.approx(100.0)
    assert row["verdict"] == "COARSE"


def test_a_symbol_without_a_price_is_refused_rather_than_guessed(preflight):
    row = preflight.check_symbol("NOPE", {}, 61.7, 333.0, 0.30)
    assert row["verdict"] == "NO"
    assert "no price" in row["reason"]


# ------------------------------------------------- isolated margin and leverage
def test_liquidation_distance_follows_inverse_leverage(preflight):
    assert preflight.liquidation_distance(1.0) == pytest.approx(0.995)
    assert preflight.liquidation_distance(10.0) == pytest.approx(0.095)
    assert preflight.liquidation_distance(0.0) == 0.0


def test_the_leverage_where_liquidation_meets_the_stop(preflight):
    # a 4% stop survives up to ~22x; past that the exchange closes first
    assert preflight.max_safe_leverage(0.04) == pytest.approx(1.0 / 0.045)
    assert preflight.max_safe_leverage(0.0) == float("inf")


def test_five_percent_margin_is_not_five_percent_risk(preflight):
    # 5% margin at 2x is 0.4% of the account per stop; at 10x it is 2%
    assert preflight.risk_fraction(0.05, 2.0, 0.04) == pytest.approx(0.004)
    assert preflight.risk_fraction(0.05, 10.0, 0.04) == pytest.approx(0.02)


def test_five_percent_risk_at_five_percent_margin_liquidates_first(preflight):
    # reaching 5% risk on 5% margin needs 25x, where liquidation arrives at
    # 3.5% -- before the 4% stop. This is the trap the two readings hide.
    leverage = 0.05 / (0.05 * 0.04)
    assert leverage == pytest.approx(25.0)
    assert preflight.liquidation_distance(leverage) < 0.04
    assert leverage > preflight.max_safe_leverage(0.04)
