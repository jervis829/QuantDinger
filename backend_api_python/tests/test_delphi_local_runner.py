"""The local Delphi runner's data layer.

This file exists because the runner's worst failure was silent: a CSV whose
timestamps were written in seconds was read as milliseconds, which put every bar
in January 1970, so a requested 2021-2023 window simply sliced to zero rows and
the run died claiming the strategy had no data. Nothing raised; the numbers were
merely from the wrong century.

These tests pin the unit detection, the window slicing, the coverage rule (ask
the exchange once) and the buy-and-hold slicing.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pandas as pd
import pytest

RUNNER = (
    Path(__file__).resolve().parents[2] / "docs" / "strategies" / "delphi" / "run_local_backtest.py"
)


@pytest.fixture(scope="module")
def runner():
    spec = importlib.util.spec_from_file_location("delphi_local_runner", RUNNER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ohlcv(index) -> pd.DataFrame:
    return pd.DataFrame(
        {"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0}, index=index
    )


def _write(path: Path, index, unit: str = "ms") -> None:
    factor = {"s": 10 ** 9, "ms": 10 ** 6, "us": 10 ** 3, "ns": 1}[unit]
    stamps = index.as_unit("ns").asi8 // factor
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {"timestamp": stamps, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0}
    ).to_csv(path, index=False)


@pytest.mark.parametrize(
    "value, unit",
    [
        (1_567_958_400, "s"),
        (1_567_958_400_000, "ms"),
        (1_567_958_400_000_000, "us"),
        (1_567_958_400_000_000_000, "ns"),
    ],
)
def test_epoch_unit_is_derived_from_magnitude(runner, value, unit):
    assert runner._epoch_unit(value) == unit


@pytest.mark.parametrize("unit", ["s", "ms", "us", "ns"])
def test_every_epoch_unit_reads_back_as_the_same_frame(runner, tmp_path, unit):
    index = pd.date_range("2019-09-08 17:00", "2021-12-31 00:00", freq="h")
    path = tmp_path / "BTCUSDT_1h.csv"
    _write(path, index, unit)

    frame = runner.load_frame(tmp_path, "BTC", fetch=False, start="2019-09-08", end="2021-12-31", exchange="binance")

    assert len(frame) == len(index)
    assert frame.index[0] == index[0]
    assert frame.index[-1] == index[-1]


def test_iso_timestamps_still_load(runner, tmp_path):
    path = tmp_path / "BTCUSDT_1h.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "timestamp": ["2024-01-01T00:00:00", "2024-01-01T01:00:00"],
            "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0,
        }
    ).to_csv(path, index=False)

    frame = runner._parse_frame(pd.read_csv(path), pd)
    assert len(frame) == 2
    assert frame.index[0] == pd.Timestamp("2024-01-01")


def test_the_requested_window_is_sliced_not_just_downloaded(runner, tmp_path):
    """asking for a subrange must not re-run the whole cache"""
    index = pd.date_range("2019-09-08", "2026-07-01", freq="h")
    path = tmp_path / "BTCUSDT_1h.csv"
    _write(path, index)
    runner._meta_path(path).write_text(
        json.dumps({"requested_start": "2019-01-01", "requested_end": "2026-07-01"}),
        encoding="utf-8",
    )

    frame = runner.load_frame(tmp_path, "BTC", fetch=False, start="2021-11-10", end="2023-01-01", exchange="binance")

    assert frame.index[0] >= pd.Timestamp("2021-11-10")
    assert frame.index[-1] <= pd.Timestamp("2023-01-01 23:59:59")
    assert len(frame) < 12_000


def test_coverage_records_that_the_exchange_was_asked(runner, tmp_path):
    """a symbol listed later than the request must not re-download every run"""
    index = pd.date_range("2020-09-14", "2026-07-01", freq="h")
    path = tmp_path / "SOLUSDT_1h.csv"
    _write(path, index)
    runner._meta_path(path).write_text(
        json.dumps({"requested_start": "2019-01-01", "requested_end": "2026-07-01"}),
        encoding="utf-8",
    )
    calls = []
    runner._download = lambda *a, **k: calls.append(a) or pd.DataFrame()

    frame = runner.load_frame(tmp_path, "SOL", fetch=True, start="2019-01-01", end="2026-07-01", exchange="binance")

    assert calls == []
    assert len(frame) == len(index)


def test_a_window_the_cache_does_not_touch_asks_for_fetch(runner, tmp_path):
    index = pd.date_range("2024-01-01", "2024-06-01", freq="h")
    _write(tmp_path / "BTCUSDT_1h.csv", index)

    with pytest.raises(SystemExit, match="--fetch"):
        runner.load_frame(tmp_path, "BTC", fetch=False, start="2021-11-10", end="2023-01-01", exchange="binance")


def test_buy_and_hold_uses_the_bars_the_engine_traded(runner):
    index = pd.date_range("2024-01-01", periods=100, freq="h")
    frame = _ohlcv(index)
    frame["close"] = [100.0 + value for value in range(100)]
    curve = [{"time": index[50].isoformat(), "value": 1.0}, {"time": index[99].isoformat(), "value": 1.0}]

    # 150 -> 199, not 100 -> 199: the first 50 bars are warm-up
    assert runner._buy_and_hold(frame, curve) == pytest.approx(199 / 150 - 1)


def test_wide_accept_only_loosens_the_stop_band(runner):
    """The n-expansion variant must differ from wider_stop in the band alone.

    Sizing is risk-normalised downstream (notional = risk_pct * close / stop_dist),
    so a 20 ATR stop risks the same 1% as a 3 ATR one. Accepting wide setups
    therefore costs nothing but a wider stop -- which is what makes it a fair test
    of whether the sample, rather than the rule, is what is missing.
    """
    by_id = {v["id"]: v for v in runner.build_variants()}
    wide, accept = by_id["wider_stop"]["params"], by_id["wide_accept"]["params"]

    changed = {k for k in set(wide) | set(accept) if wide.get(k) != accept.get(k)}

    assert changed == {"sr_max_stop_atr", "sr_min_stop_atr"}
    assert accept["sr_max_stop_atr"] == 30.0
    assert accept["sr_min_stop_atr"] == 1.0


def test_every_variant_is_named_and_explained(runner):
    variants = runner.build_variants()
    ids = [v["id"] for v in variants]

    assert len(ids) == len(set(ids))
    assert all(v["title"] and v["why"] for v in variants)
    # baseline must stay the untouched reference: every other row is read against it
    assert next(v for v in variants if v["id"] == "baseline")["params"] == runner.BASE


def test_benchmark_carries_its_own_drawdown(runner):
    """The benchmark needs a dd and a Calmar, not just a return.

    A 0.3x book returning half of buy & hold looked worse than the benchmark in
    every cell, because the table compared a return-with-drawdown against a
    return with nothing next to it.
    """
    index = pd.date_range("2020-01-01", periods=400, freq="h")
    frame = _ohlcv(index)
    # 100 -> 200 -> 100: +100% peak, then a full round trip back down
    frame["close"] = [
        100.0 + 100.0 * (i / 200) if i <= 200 else 200.0 - 100.0 * ((i - 200) / 199)
        for i in range(400)
    ]
    curve = [{"time": index[0].isoformat(), "value": 1.0},
             {"time": index[-1].isoformat(), "value": 1.0}]

    bench = runner._benchmark(frame, curve)

    assert bench["return"] == pytest.approx(0.0, abs=1e-9)
    assert bench["max_dd"] == pytest.approx(-0.5, abs=1e-6)
    assert bench["calmar"] == 0.0  # a flat decade has no Calmar to speak of


def test_benchmark_is_empty_without_a_curve(runner):
    index = pd.date_range("2024-01-01", periods=10, freq="h")
    assert runner._benchmark(_ohlcv(index), []) == {"return": 0.0, "max_dd": 0.0, "calmar": 0.0}


def test_episodes_group_rebalances_into_one_bet(runner):
    """A rebalanced position is one decision, not one per partial close.

    The engine books every partial close as a closed trade and stamps all of
    them with the original entry time, so (side, entry_time) recovers the bet.
    Left ungrouped, a continuously-held book reports a per-trade t-statistic
    over fragments of the same position, and it reads about twice as high.
    """
    trades = [
        {"side": "long", "entry_time": "2024-01-01T00:00:00", "exit_time": "2024-01-05T00:00:00",
         "profit": 100.0, "close_reason": "core_long"},
        {"side": "long", "entry_time": "2024-01-01T00:00:00", "exit_time": "2024-01-09T00:00:00",
         "profit": -40.0, "close_reason": "core_long"},
        {"side": "long", "entry_time": "2024-01-01T00:00:00", "exit_time": "2024-01-20T00:00:00",
         "profit": 60.0, "close_reason": "core_flat"},
        {"side": "long", "entry_time": "2024-02-01T00:00:00", "exit_time": "2024-02-10T00:00:00",
         "profit": 20.0, "close_reason": "core_flat"},
    ]
    result = {"equityCurve": [], "initialCapital": 1000.0, "finalEquity": 1140.0, "trades": trades}

    metrics = runner._metrics(result, None)

    # three fragments -> one bet of +120, then a second bet of +20
    assert metrics["episodes"] == 2
    assert metrics["avg_episode"] == pytest.approx(70.0 / 1000.0)
    assert len(metrics["trade_returns"]) == 4
    assert len(metrics["episode_returns"]) == 2


def test_timing_drawdown_is_separated_from_beta(runner):
    """A 0.2x book that loses 50% did not lose it to the asset.

    At 0.2x exposure, holding through a 90% benchmark drawdown costs 18 points.
    Anything beyond that is what the entries and exits cost, and that is the
    number that decides whether a regime is avoiding crashes or repeatedly
    buying failed rallies.
    """
    index = pd.date_range("2020-01-01", periods=4, freq="h")
    frame = _ohlcv(index)
    frame["close"] = [100.0, 50.0, 100.0, 50.0]      # -50% drawdown, flat overall
    result = {
        "equityCurve": [
            {"time": index[0].isoformat(), "value": 1.0, "grossExposure": 0.2},
            {"time": index[-1].isoformat(), "value": 0.8, "grossExposure": 0.2},
        ],
        "initialCapital": 10000.0,
        "finalEquity": 8000.0,
        "trades": [],
    }

    metrics = runner._metrics(result, frame)

    assert metrics["exposure"] == pytest.approx(0.2)
    assert metrics["bh_dd"] == pytest.approx(-0.5)
    assert metrics["beta_dd"] == pytest.approx(-0.1)
    assert metrics["timing_dd"] == pytest.approx(-0.2 - -0.1)
