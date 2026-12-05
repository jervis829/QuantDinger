"""The long/short Turtle example must actually trade both sides.

``docs/strategies/turtle_btc_long_short_v2.py`` is the variant users are pointed
at when a long-only run underperforms in bull markets. The failure modes worth
pinning are the quiet ones: a short leg that never opens, a short whose stop is
on the wrong side of the entry, a regime gate that lets the wrong direction
through, or a sign error that turns a falling market into a loss for a short.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from app.services.strategy_v2.contract import inspect_strategy_v2
from app.services.strategy_v2.runtime import StrategyV2BacktestRunner

STRATEGY = (
    Path(__file__).resolve().parents[2]
    / "docs" / "strategies" / "turtle_btc_long_short_v2.py"
)
INSTRUMENT = "Crypto:BTC/USDT@swap"


@pytest.fixture(scope="module")
def source() -> str:
    return STRATEGY.read_text()


def _frame(prices) -> pd.DataFrame:
    prices = np.asarray(prices, dtype=float)
    index = pd.date_range("2020-01-01", periods=len(prices), freq="1D")
    return pd.DataFrame(
        {
            "open": np.concatenate([[prices[0]], prices[:-1]]),
            "high": prices * 1.004,
            "low": prices * 0.996,
            "close": prices,
            "volume": np.full(len(prices), 1e4),
        },
        index=index,
    )


@pytest.fixture(scope="module")
def downtrend() -> pd.DataFrame:
    """Flat while it warms up, then a long, clean decline."""
    prices = np.concatenate([
        np.full(340, 300.0),
        np.linspace(300.0, 90.0, 460),
    ])
    return _frame(prices)


@pytest.fixture(scope="module")
def uptrend() -> pd.DataFrame:
    prices = np.concatenate([
        np.full(340, 100.0),
        np.linspace(100.0, 320.0, 460),
    ])
    return _frame(prices)


@pytest.fixture(scope="module")
def rally_then_crash() -> pd.DataFrame:
    prices = np.concatenate([
        np.full(340, 100.0),
        np.linspace(100.0, 300.0, 260),
        np.linspace(300.0, 120.0, 260),
    ])
    return _frame(prices)


def _run(source, frame, params=None) -> dict:
    return StrategyV2BacktestRunner(
        code=source,
        frames={INSTRUMENT: frame},
        initial_capital=10_000,
        commission=0.0005,
        slippage=0.0002,
        params=params or {},
    ).run()


def _entries(result, side):
    return [line for line in result["logs"] if "turtle %s entry" % side in line]


def test_it_is_declared_as_a_single_net_position(source):
    manifest = inspect_strategy_v2(source).manifest
    assert manifest.direction_mode == "one_way"
    assert manifest.api_version == 2
    assert manifest.warmup_bars >= 300


def test_the_eight_declared_parameters_are_the_ones_evolution_samples(source):
    from app.services.strategy_evolution.parameter_space import build_parameter_space

    space = build_parameter_space({"code": source})
    assert space["totalParameters"] == 8
    assert {item["name"] for item in space["parameters"]} == {
        "entry_period", "exit_period", "atr_stop_mult", "risk_per_unit",
        "regime_period", "allow_short", "regime_exit", "pyramid_step",
    }


def test_a_declining_market_produces_shorts(source, downtrend):
    result = _run(source, downtrend, {"regime_period": 200})
    assert _entries(result, "short"), "no short was ever opened in a falling market"
    assert not _entries(result, "long"), "a long was opened below the regime average"


def test_a_short_makes_money_when_price_falls(source, downtrend):
    result = _run(source, downtrend, {"regime_period": 200, "allow_short": True})
    assert result["finalEquity"] > 10_000, "the short leg lost money in a downtrend"


def test_the_short_stop_sits_above_the_entry(source, downtrend):
    result = _run(source, downtrend, {"regime_period": 200})
    for line in _entries(result, "short"):
        close = float(line.split("close=")[1].split(" ")[0])
        stop = float(line.split("stop=")[1].split(" ")[0])
        assert stop > close, "a short stop must be above its entry"


def test_a_rising_market_produces_no_shorts(source, uptrend):
    result = _run(source, uptrend, {"regime_period": 200})
    assert _entries(result, "long"), "no long was opened in a rising market"
    assert not _entries(result, "short"), "a short was opened above the regime average"


def test_disabling_shorts_keeps_the_strategy_long_only(source, downtrend):
    result = _run(source, downtrend, {"regime_period": 200, "allow_short": False})
    assert not _entries(result, "short")
    assert result["totalExecutions"] == 0


def test_regime_exit_closes_a_long_when_the_average_flips(source, rally_then_crash):
    result = _run(source, rally_then_crash, {"regime_period": 200, "regime_exit": True})
    assert _entries(result, "long")
    assert any("regime_flip" in line for line in result["logs"])


def test_without_regime_exit_the_position_is_left_to_the_turtle_exit(source, rally_then_crash):
    exiting = _run(source, rally_then_crash, {"regime_period": 200, "regime_exit": True})
    holding = _run(source, rally_then_crash, {"regime_period": 200, "regime_exit": False})
    assert not any("regime_flip" in line for line in holding["logs"])
    assert len(holding["logs"]) <= len(exiting["logs"])


def test_the_symmetric_variant_needs_no_regime_average(source, downtrend, uptrend):
    result = _run(source, downtrend, {"regime_period": 0})
    assert _entries(result, "short")
    assert _run(source, uptrend, {"regime_period": 0})["totalExecutions"] > 0


def test_an_inverted_channel_spread_does_nothing(source, downtrend):
    result = _run(source, downtrend, {"entry_period": 10, "exit_period": 60})
    assert result["totalExecutions"] == 0
    assert result["finalEquity"] == 10_000
