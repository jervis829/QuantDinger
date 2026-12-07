"""The Strategy API V2 port of Delphi II must actually trade.

``docs/strategies/delphi/delphi_v5_qd.py`` exists because the original strategy
was written against a different SDK and could not run here at all. Two failure
modes matter:

1.  **Silent flat backtest.** Strategy API V2 only loads handler functions when
    ``QD_STRATEGY_RUNTIME_WORKER=1``, and it refuses to execute user code without
    Landlock unless ``SAFE_EXEC_ALLOW_NO_LANDLOCK=1``. Miss either and the run
    completes with a flat curve and no error -- a convincing-looking chart of
    nothing. ``tests/conftest.py`` sets the first; the second is set below when
    the platform has no Landlock (macOS, and the sandbox this was written in).
2.  **Drift from the source.** Every knob that the audit changes has to exist in
    the port, otherwise an ablation row silently means something else.

These tests therefore assert execution counts, not just shapes.
"""

from __future__ import annotations

import os
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

# Must be set before the contract module reads them (it reads on compile).
os.environ["QD_STRATEGY_RUNTIME_WORKER"] = "1"
os.environ.setdefault("SAFE_EXEC_ALLOW_NO_LANDLOCK", "1")

from app.services.strategy_v2.contract import inspect_strategy_v2  # noqa: E402
from app.services.strategy_v2.runtime import StrategyV2BacktestRunner  # noqa: E402

STRATEGY = Path(__file__).resolve().parents[2] / "docs" / "strategies" / "delphi" / "delphi_v5_qd.py"
INSTRUMENT = "Crypto:BTC/USDT@swap"
BARS = 2200


@pytest.fixture(scope="module")
def source() -> str:
    return STRATEGY.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def frame() -> pd.DataFrame:
    """1H series with three macro regimes and 90H cycles that retrace to the EMA."""
    rng = np.random.default_rng(11)
    index = pd.date_range("2023-10-15", periods=BARS, freq="1h")
    drift = np.full(BARS, 0.00025)
    cycle = 0.045 * np.sin(np.arange(BARS) / 40.0)
    close = 30000.0 * np.exp(np.cumsum(drift + rng.normal(0, 1, BARS) * 0.004) + cycle)
    high = close * (1 + np.abs(rng.normal(0, 0.0035, BARS)))
    low = close * (1 - np.abs(rng.normal(0, 0.0035, BARS)))
    open_ = np.concatenate([[close[0]], close[:-1]])
    return pd.DataFrame(
        {
            "open": open_,
            "high": np.maximum.reduce([high, open_, close]),
            "low": np.minimum.reduce([low, open_, close]),
            "close": close,
            "volume": np.full(BARS, 1e3),
        },
        index=index,
    )


def _params(**overrides) -> dict:
    params = {
        "trade_start": "2023-01-01",
        # The S/R touch filter is 1.2 x ATR_1H against a *daily* EMA, which is
        # rare by construction. On a synthetic series it never fires, so the
        # tests widen it; every other rule stays at its shipped default.
        "sr_touch_atr": 5.0,
        "min_pullback_atr": 0.5,
    }
    params.update(overrides)
    return params


def _run(source: str, frame: pd.DataFrame, params=None, leverage: float = 3.0) -> dict:
    return StrategyV2BacktestRunner(
        code=source,
        frames={INSTRUMENT: frame},
        initial_capital=10_000,
        commission=0.0005,
        slippage=0.0002,
        leverage_enabled=True,
        leverage=leverage,
        params=params or {},
    ).run()


def test_the_manifest_is_discoverable(source):
    manifest = inspect_strategy_v2(source).manifest
    assert manifest.api_version == 2
    assert manifest.direction_mode == "one_way"
    assert manifest.driving_frequency == "1h"
    assert [item.key for item in manifest.universe.instruments] == [INSTRUMENT]
    assert manifest.warmup_bars >= 1300
    assert manifest.max_leverage >= 1.0


def test_the_sr_engine_takes_trades(source, frame):
    result = _run(source, frame, _params())
    assert result["totalExecutions"] > 0, "the port produced a silent flat backtest"
    assert abs(float(result["finalEquity"]) - 10_000) > 1.0


def test_the_breakout_engine_can_be_selected(source, frame):
    result = _run(
        source,
        frame,
        _params(enable_sr_fractal_entry=False, enable_breakout_entry=True),
    )
    assert result["totalExecutions"] > 0


def test_the_random_control_is_deterministic(source, frame):
    params = _params(entry_mode="random", random_seed=7)
    first = _run(source, frame, params)
    second = _run(source, frame, params)
    assert first["totalExecutions"] == second["totalExecutions"]
    assert float(first["finalEquity"]) == float(second["finalEquity"])

    other = _run(source, frame, _params(entry_mode="random", random_seed=8))
    assert (other["totalExecutions"], float(other["finalEquity"])) != (
        first["totalExecutions"],
        float(first["finalEquity"]),
    )


def test_every_audit_switch_exists_in_the_port(source):
    text = inspect_strategy_v2(source).manifest  # discovery must still succeed
    assert text.api_version == 2
    for name in (
        "utc_day_roll",
        "min_day_bars",
        "stop_mode",
        "cooldown_bars",
        "impulse_dedupe",
        "require_fresh_impulse",
        "one_pb_per_impulse",
        "impulse_rearm_bars",
        "max_notional_frac",
        "sizing_model",
        "entry_mode",
        "random_entry_prob",
        "random_seed",
        "target_vol_annual",
        "max_portfolio_heat",
        "concurrent_symbols",
    ):
        assert f"# @param {name} " in source, name


def test_v6_sizing_runs_and_stays_inside_the_heat_budget(source, frame):
    result = _run(source, frame, _params(sizing_model="vol_target", max_portfolio_heat=0.06))
    # vol targeting must still trade, and must not blow the account up
    assert result["totalExecutions"] > 0
    assert float(result["finalEquity"]) > 0


def test_cooldown_and_gate_variants_differ_from_the_baseline(source, frame):
    base = _run(source, frame, _params())
    clamped = _run(source, frame, _params(stop_mode="clamp"))
    no_cool = _run(source, frame, _params(cooldown_bars=0))
    # at least one of the switched-back build must change the trade count:
    # if neither does, the switches are inert and the ablation rows are noise
    assert (base["totalExecutions"], float(base["finalEquity"])) != (
        clamped["totalExecutions"],
        float(clamped["finalEquity"]),
    ) or (base["totalExecutions"], float(base["finalEquity"])) != (
        no_cool["totalExecutions"],
        float(no_cool["finalEquity"]),
    )

def test_diagnostic_counters_explain_a_quiet_run(source, frame):
    """`diag` must count rejections, not just trades.

    The whole point of the counters is that "4 trades in 2.7 years" is
    indistinguishable from a broken strategy. If the funnel does not add up --
    bars seen, gates hit, entries taken -- the numbers are decoration.
    """
    result = _run(source, frame, _params(diag=1))

    lines = [line for line in result.get("logs") or [] if "[diag]" in line]
    assert lines, "diag=1 produced no counters"

    payload = lines[-1].split("[diag]", 1)[1]
    counters = {}
    for token in payload.split():
        key, _, value = token.partition("=")
        counters[key] = int(value)

    assert counters["bars"] > 500
    assert counters["warmup"] > 0                       # the fixture starts cold
    assert counters["fractals"] > 0
    assert counters["entries"] >= 1                     # the fixture does trade
    # Something must be rejecting candidates, or the funnel cannot be read. This
    # fixture is a steady uptrend, so the *trend* gate is legitimately silent;
    # the impulse and distance gates are what it exercises.
    rejections = sum(
        counters[key] for key in (
            "gate_no_trend", "gate_dist_near", "gate_dist_far",
            "gate_impulse", "gate_sr_distance", "gate_pullback",
        )
    )
    assert rejections > 0
    assert counters["gate_impulse"] > 0
    # The impulse refusal must say *why*: structure (no fresh 48H break) or
    # bookkeeping (impulse already spent). One undifferentiated count answers
    # "which gate" but not "which fix".
    assert counters["gate_impulse"] == (
        counters["gate_impulse_not_ready"] + counters["gate_impulse_used"]
    )
