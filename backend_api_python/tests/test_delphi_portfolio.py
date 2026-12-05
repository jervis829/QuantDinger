"""Tests for combining per-symbol equity curves into a portfolio.

The combining rule is two sentences long -- normalise each sleeve to 1 at the
first shared bar, then average -- and both sentences are choices that would be
silent if they were wrong. A sleeve that starts later must not be credited with
returns it never had, and "equal weight" must mean equal weight after
normalisation, not equal starting capital in dollars.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

DELPHI = Path(__file__).resolve().parents[2] / "docs" / "strategies" / "delphi"


@pytest.fixture(scope="module")
def portfolio():
    spec = importlib.util.spec_from_file_location(
        "portfolio_from_curves_under_test", DELPHI / "portfolio_from_curves.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["portfolio_from_curves_under_test"] = module
    spec.loader.exec_module(module)
    return module


def test_combine_averages_normalised_sleeves(portfolio):
    curves = {
        "A": {"t1": 100.0, "t2": 200.0},     # doubles
        "B": {"t1": 500.0, "t2": 450.0},     # -10%
    }

    combined = portfolio.combine(curves)

    # equal weight after normalisation: (2.0 + 0.9) / 2, not weighted by the
    # arbitrary starting balances the sleeves happened to have
    assert combined["t1"] == pytest.approx(1.0)
    assert combined["t2"] == pytest.approx(1.45)


def test_combine_only_uses_bars_every_sleeve_has(portfolio):
    curves = {
        "A": {"t1": 1.0, "t2": 2.0, "t3": 3.0},
        "B": {"t2": 1.0, "t3": 2.0},
    }

    combined = portfolio.combine(curves)

    # t1 is dropped: crediting A's first-bar jump to the whole portfolio would
    # be inventing a return for a portfolio that was not yet invested
    assert sorted(combined) == ["t2", "t3"]
    assert combined["t2"] == pytest.approx(1.0)
    # A: 2.0 -> 3.0 is +50% from t2; B: 1.0 -> 2.0 is +100%; equal weights -> 1.75
    assert combined["t3"] == pytest.approx(1.75)


def test_combine_returns_nothing_without_overlap(portfolio):
    assert portfolio.combine({"A": {"t1": 1.0}, "B": {"t2": 1.0}}) == {}


def test_max_drawdown_is_measured_from_the_peak(portfolio):
    assert portfolio.max_drawdown([1.0, 2.0, 1.0]) == pytest.approx(-0.5)
    assert portfolio.max_drawdown([1.0, 1.5, 3.0]) == pytest.approx(0.0)
    # a sleeve that only ever falls draws down from its first bar, not from a peak
    assert portfolio.max_drawdown([1.0, 0.25]) == pytest.approx(-0.75)


def test_correlation_is_one_for_a_series_with_itself(portfolio):
    series = [0.01, -0.02, 0.03, 0.0, -0.01]
    assert portfolio.correlation(series, series) == pytest.approx(1.0)
    assert portfolio.correlation(series, [-x for x in series]) == pytest.approx(-1.0)


def test_correlation_is_zero_when_a_sleeve_never_moved(portfolio):
    # a sleeve in cash the whole time has no variance; correlation with it is
    # undefined, and 0.0 is the reading that says "it neither helped nor hurt"
    assert portfolio.correlation([0.0, 0.0, 0.0], [0.01, -0.02, 0.03]) == 0.0


def test_flat_bars_are_zero_returns_not_gaps(portfolio):
    # a sleeve that sits at its entry value while the other trades must line up
    # bar for bar, otherwise the average silently compares different clocks
    assert portfolio.per_bar_returns([1.0, 1.0, 2.0]) == pytest.approx([0.0, 0.0, 1.0])


def test_trough_index_finds_the_deepest_fall(portfolio):
    values = [1.0, 1.2, 0.9, 1.1, 0.66, 1.3]
    peak_at, trough_at = portfolio.trough_index(values)
    assert (peak_at, trough_at) == (1, 4)


def test_scaling_rebuilds_the_curve_bar_by_bar(portfolio):
    values = [1.0, 1.1, 0.99, 1.4]

    # 1x must reproduce the input exactly: the returns are what is being scaled,
    # so the identity is the check that the compounding is right
    assert portfolio.scaled(values, 1.0) == pytest.approx(values)
    # 2x loses twice the -10% bar, so it is worse than twice the final gain
    assert portfolio.scaled(values, 2.0) == pytest.approx([1.0, 1.2, 0.96, 1.755151515])


def test_scaling_reports_where_a_bigger_book_runs_out(portfolio):
    values = [1.0, 0.6, 1.5]      # one -40% bar

    assert portfolio.wipeout_bar(values, 1.0) is None
    assert portfolio.wipeout_bar(values, 2.0) is None   # -80%, survives
    assert portfolio.wipeout_bar(values, 2.5) == 1      # -100%, does not


def test_headroom_measures_what_more_sleeves_could_still_buy(portfolio):
    # the measured book: rho 0.40, drawdown ratio 0.70 -> floor 0.63, ~10% left
    floor, headroom = portfolio.sleeve_headroom(0.40, 0.70)
    assert floor == pytest.approx(0.6325, abs=1e-3)
    assert headroom == pytest.approx(0.096, abs=2e-3)

    # uncorrelated sleeves: nothing has been banked, the floor is zero
    floor, headroom = portfolio.sleeve_headroom(0.0, 0.86)
    assert floor == 0.0
    assert headroom == pytest.approx(1.0)


def test_drawdown_episodes_are_periods_not_one_number(portfolio):
    episodes = portfolio.drawdown_episodes([1.0, 0.9, 1.0, 1.2, 0.6, 1.2])

    assert len(episodes) == 2
    assert episodes[0] == (0, 1, 2, pytest.approx(-0.1))
    # the second peak is 1.2 at bar 3, the trough 0.6 at bar 4, recovered at 5
    assert episodes[1][0] == 3 and episodes[1][1] == 4 and episodes[1][2] == 5
    assert episodes[1][3] == pytest.approx(-0.5)


def test_a_drawdown_that_never_recovered_is_marked_open(portfolio):
    episodes = portfolio.drawdown_episodes([1.0, 0.8, 0.9])
    assert episodes == [(0, 1, None, pytest.approx(-0.2))]


def test_underwater_share_separates_cash_from_pain(portfolio):
    # 1.0, 0.9, 1.0, 1.2: one bar of four is below a previous high
    assert portfolio.underwater_share([1.0, 0.9, 1.0, 1.2])[0] == pytest.approx(0.25)
    assert portfolio.underwater_share([1.0, 1.1, 1.2]) == pytest.approx((0.0, 0.0))

    # a book that sits flat after a fall must not read as "always under water":
    # 5 of 7 bars are below the high, but only 1 of the 2 bars that moved is
    share_all, share_moved = portfolio.underwater_share([1.0, 0.9, 0.9, 0.9, 0.9, 0.9, 1.0])
    assert share_all == pytest.approx(5 / 7)
    assert share_moved == pytest.approx(0.5)


def test_episode_days_runs_from_peak_to_recovery(portfolio):
    times = [f"2021-01-{day:02d}T00:00:00Z" for day in (1, 5, 9, 20)]
    closed = portfolio.drawdown_episodes([1.0, 0.8, 0.9, 1.05])[0]
    assert portfolio.episode_days(times, closed) == pytest.approx(19.0)

    opened = portfolio.drawdown_episodes([1.0, 0.8, 0.9])[0]
    assert opened[2] is None
    assert portfolio.episode_days(times[:3], opened) == pytest.approx(8.0)


def test_worst_rolling_window_is_what_a_bad_year_feels_like(portfolio):
    assert portfolio.worst_rolling([1.0, 1.0, 0.5], 1) == pytest.approx(-0.5)
    assert portfolio.worst_rolling([1.0, 1.2, 1.4], 2) == 0.0


def _write_curves(directory, series):
    directory.mkdir(parents=True, exist_ok=True)
    for symbol, values in series.items():
        with (directory / f"core_long_only_{symbol}.csv").open("w", encoding="utf-8") as fh:
            fh.write("time,value\n")
            for hour, value in enumerate(values):
                day = 1 + hour // 24
                fh.write(f"2021-01-{day:02d}T{hour % 24:02d}:00:00Z,{value * 1000}\n")


def test_the_optional_tables_actually_reach_stdout(portfolio, tmp_path, capsys):
    # the flags were once parsed while their reporting block had been deleted,
    # so the command ran, printed nothing extra and looked fine. Check the text.
    _write_curves(tmp_path, {"AAA": [1.0, 1.1, 0.8, 1.2], "BBB": [1.0, 0.9, 0.7, 0.95]})

    portfolio.main(["--curve-dir", str(tmp_path), "--scales", "2", "--pain"])
    out = capsys.readouterr().out

    assert "| 2x |" in out
    assert "Read the drawdown column, not the Calmar column" in out
    assert "episodes deeper than" in out
    assert "bars below the high-water mark" in out


def test_the_ceiling_is_the_sleeve_divided_by_the_correlation(portfolio):
    # the two measured books: 0.48/sqrt(0.40) = 0.76 against 0.72 achieved,
    # and 0.26/sqrt(0.41) = 0.41 against 0.42 achieved
    assert portfolio.implied_ceiling(0.48, 0.40) == pytest.approx(0.759, abs=1e-3)
    assert portfolio.implied_ceiling(0.26, 0.41) == pytest.approx(0.406, abs=1e-3)

    # reading it backwards is the useful direction: to reach 1.0 the sleeves
    # have to clear sqrt(rho), not the portfolio have to hold more tickers
    assert portfolio.implied_ceiling(0.40 ** 0.5, 0.40) == pytest.approx(1.0)
