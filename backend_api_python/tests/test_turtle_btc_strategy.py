"""The shipped BTC Turtle example must actually trade and stay declarable.

``docs/strategies/turtle_btc_v2.py`` is handed to users as a starting point and
is used by Strategy Evolution, which reads its ``# @param`` declarations. A
silent no-op backtest is the failure mode that matters: an earlier draft used
``indicator("talib:...")`` and produced a flat curve with no error whenever
TA-Lib was missing. These tests run the file through the real engine on
synthetic data, so a regression shows up as zero trades rather than as a
convincing-looking chart.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from app.services.strategy_v2.contract import inspect_strategy_v2
from app.services.strategy_v2.runtime import StrategyV2BacktestRunner

STRATEGY = Path(__file__).resolve().parents[2] / "docs" / "strategies" / "turtle_btc_v2.py"
INSTRUMENT = "Crypto:BTC/USDT@swap"


@pytest.fixture(scope="module")
def source() -> str:
    return STRATEGY.read_text()


@pytest.fixture(scope="module")
def frame() -> pd.DataFrame:
    """A trending, volatility-clustered series with drawdowns to trade against."""
    rng = np.random.default_rng(7)
    count = 900
    drift = np.concatenate([
        np.full(300, 0.0025), np.full(150, -0.0035), np.full(300, 0.0030),
        np.full(150, -0.0025),
    ])
    vol = np.concatenate([
        np.full(300, 0.030), np.full(150, 0.045), np.full(300, 0.025),
        np.full(150, 0.050),
    ])
    close = 300.0 * np.exp(np.cumsum(drift + rng.normal(0, 1, count) * vol))
    high = np.maximum(close * (1 + np.abs(rng.normal(0, vol * 0.4))), close)
    low = np.minimum(close * (1 - np.abs(rng.normal(0, vol * 0.4))), close)
    open_ = np.concatenate([[close[0]], close[:-1]])
    return pd.DataFrame(
        {
            "open": open_,
            "high": np.maximum.reduce([high, open_, close]),
            "low": np.minimum.reduce([low, open_, close]),
            "close": close,
            "volume": np.full(count, 1e4),
        },
        index=pd.date_range("2021-01-01", periods=count, freq="1D"),
    )


def _run(source: str, frame: pd.DataFrame, params=None) -> dict:
    return StrategyV2BacktestRunner(
        code=source,
        frames={INSTRUMENT: frame},
        initial_capital=10_000,
        commission=0.0005,
        slippage=0.0002,
        params=params or {},
    ).run()


def test_the_manifest_is_discoverable_and_optimisable(source):
    manifest = inspect_strategy_v2(source).manifest
    assert manifest.api_version == 2
    assert manifest.direction_mode == "long_only"
    assert manifest.driving_frequency == "1d"
    assert [item.key for item in manifest.universe.instruments] == [INSTRUMENT]
    assert manifest.max_leverage >= 1.0
    assert manifest.warmup_bars >= 300
    # Evolution reads these to build the search space.
    assert set(manifest.metadata_fields) == {"direction_mode"}


def test_the_declared_parameters_parse_with_ranges(source):
    from app.services.strategy_evolution.parameter_space import build_parameter_space

    space = build_parameter_space({"code": source})
    names = {item["name"] for item in space["parameters"]}
    assert names == {
        "entry_period", "exit_period", "atr_period", "atr_stop_mult",
        "risk_per_unit", "max_position_pct", "pyramid_step",
        "trend_filter_period",
    }
    # Evolution samples at most eight; a ninth declaration would be dropped.
    assert space["totalParameters"] == 8


def test_it_trades_on_a_trending_series(source, frame):
    result = _run(source, frame, {"entry_period": 20, "exit_period": 10})
    assert result["totalExecutions"] > 0, "strategy produced a flat backtest"
    assert result["totalTrades"] > 0
    entries = [line for line in result["logs"] if "turtle entry" in line]
    assert entries, "no entry was recorded"
    assert any("turtle_exit" or "exit" in line for line in result["logs"])


def test_it_stops_out_rather_than_riding_a_reversal(source, frame):
    result = _run(source, frame, {"entry_period": 20, "exit_period": 10})
    reasons = " ".join(result["logs"])
    assert "channel exit" in reasons or "stop exit" in reasons


def test_pyramiding_adds_units_without_exceeding_max_units(source, frame):
    result = _run(
        source,
        frame,
        {
            "entry_period": 20,
            "exit_period": 10,
            "pyramid_step": 0.25,
            "atr_stop_mult": 3.0,
            "risk_per_unit": 0.005,
        },
    )
    adds = [line for line in result["logs"] if "turtle add unit" in line]
    assert adds, "pyramiding never fired on a sustained trend"
    units = [int(line.split("turtle add unit ")[1].split(" ")[0]) for line in adds]
    assert min(units) == 2, "the first addition must be the second unit"
    assert max(units) <= 4, "the Turtle unit cap was exceeded"


def test_an_inverted_channel_spread_does_nothing_instead_of_crashing(source, frame):
    result = _run(source, frame, {"entry_period": 10, "exit_period": 60})
    assert result["totalExecutions"] == 0
    assert result["finalEquity"] == 10_000


def test_a_short_history_is_skipped_not_traded(source, frame):
    result = _run(source, frame.iloc[:40], {"entry_period": 20, "exit_period": 10})
    assert result["totalExecutions"] == 0
