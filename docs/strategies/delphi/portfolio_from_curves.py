"""
Turn per-symbol equity curves into one portfolio
=================================================

Why this exists
---------------
Every experiment up to here answered a parameter question, and every one of them
came back the same: choosing the regime estimator moves mean Calmar by +0.02 to
+0.23 with a paired t of 0.2 to 0.7, and changing the trail width moves it by
0.00. Those are not levers. What is left is not a parameter at all -- it is the
only free lunch in the subject: holding several of these books at once.

The strategy runs one symbol per sleeve. Sending 1/K of the capital to each
sleeve and never rebalancing between them is a portfolio, and its equity curve
is the mean of the sleeves' normalised curves. That is what this reads.

    python docs/strategies/delphi/run_core_backtest.py --symbols BTC,ETH,...   # writes out/core_curves/
    python docs/strategies/delphi/portfolio_from_curves.py                    # combines them

What it deliberately does not do
--------------------------------
*   No weighting search. Equal weight is the only choice that does not fit
    anything to the sample; an optimiser over eight correlated sleeves would
    produce weights that describe 2020-2026 and nothing else.
*   No rebalancing between sleeves. Rebalancing is a second decision with its
    own parameter; take it only once there is evidence it matters.
*   
The windows are intersected: a sleeve that starts later is simply absent before
its first bar, and combining is restricted to the bars where every sleeve
exists, so no sleeve is credited with returns it did not have.
"""

from __future__ import annotations

import argparse
import csv
from pathlib import Path

HERE = Path(__file__).resolve().parent


def read_curve(path: Path) -> dict[str, float]:
    """timestamp -> equity, from the CSV the runner writes."""
    out: dict[str, float] = {}
    with path.open("r", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            time = (row.get("time") or "").strip()
            if not time:
                continue
            try:
                out[time] = float(row.get("value") or 0.0)
            except ValueError:
                continue
    return out


def combine(curves: dict[str, dict[str, float]]) -> dict[str, float]:
    """Mean of the normalised sleeves over the bars all of them share.

    Normalising each sleeve to 1.0 at its own first bar is what "1/K of the
    capital each" means; averaging them is what "no rebalancing between
    sleeves" means. Both are choices, and both are stated rather than implied.
    """
    if not curves:
        return {}
    times = None
    for series in curves.values():
        keys = set(series)
        times = keys if times is None else (times & keys)
    if not times:
        return {}
    ordered = sorted(times)
    normalised = {}
    for name, series in curves.items():
        base = series[ordered[0]]
        if base <= 0:
            return {}
        normalised[name] = [series[t] / base for t in ordered]
    count = len(normalised)
    return {
        t: sum(values[i] for values in normalised.values()) / count
        for i, t in enumerate(ordered)
    }


def max_drawdown(values: list[float]) -> float:
    peak = 0.0
    worst = 0.0
    for value in values:
        peak = max(peak, value)
        if peak > 0:
            worst = min(worst, value / peak - 1.0)
    return worst


def annualised(values: list[float], hours: float) -> float:
    if len(values) < 2 or values[0] <= 0 or hours <= 0:
        return 0.0
    years = hours / 8760.0
    return (values[-1] / values[0]) ** (1.0 / years) - 1.0 if years > 0 else 0.0


def span_hours(times: list[str]) -> float:
    from datetime import datetime

    def parse(value: str) -> datetime:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))

    try:
        return (parse(times[-1]) - parse(times[0])).total_seconds() / 3600.0
    except (ValueError, IndexError):
        return 0.0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Equal-weight portfolio from per-symbol curves.")
    parser.add_argument("--curve-dir", default=str(HERE / "out" / "core_curves"))
    parser.add_argument("--variant", default="core_long_only")
    parser.add_argument("--symbols", default="", help="comma separated; default is every curve found")
    args = parser.parse_args(argv)

    directory = Path(args.curve_dir)
    wanted = [name.strip().upper() for name in args.symbols.split(",") if name.strip()]
    files = []
    for path in sorted(directory.glob(f"{args.variant}_*.csv")):
        symbol = path.stem[len(args.variant) + 1:]
        if wanted and symbol.upper() not in wanted:
            continue
        files.append((symbol, path))
    if not files:
        raise SystemExit(
            f"no curves for variant {args.variant!r} in {directory}\n"
            "run the backtest first (curves are written by default) or check --variant / --symbols"
        )

    curves = {name: read_curve(path) for name, path in files}
    curves = {name: series for name, series in curves.items() if len(series) > 1}
    if len(curves) < 2:
        raise SystemExit("a portfolio needs at least two sleeves with data")

    combined = combine(curves)
    if not combined:
        raise SystemExit("the sleeves share no bars -- they cannot be combined without inventing overlap")

    times = list(combined)
    values = [combined[t] for t in times]
    hours = span_hours(times)
    total = values[-1] / values[0] - 1.0
    dd = max_drawdown(values)
    ann = annualised(values, hours)
    calmar = (ann / abs(dd)) if dd < 0 else 0.0

    print(f"variant  {args.variant}")
    print(f"sleeves  {len(curves)}: {', '.join(sorted(curves))}")
    print(f"window   {times[0]} .. {times[-1]}  ({hours / 8760.0:.2f} years, {len(times)} bars)")
    print()
    print("| | return | annualised | max dd | Calmar |")
    print("|---|---|---|---|---|")
    print(f"| portfolio (equal weight, no rebalance) | {total:+.2%} | {ann:+.2%} | {dd:.2%} | {calmar:.2f} |")

    per_sleeve = []
    for name, series in sorted(curves.items()):
        series_times = [t for t in times if t in series]
        sleeve_values = [series[t] for t in series_times]
        sleeve_hours = span_hours(series_times)
        sleeve_total = sleeve_values[-1] / sleeve_values[0] - 1.0
        sleeve_dd = max_drawdown(sleeve_values)
        sleeve_ann = annualised(sleeve_values, sleeve_hours)
        per_sleeve.append(
            (name, sleeve_total, sleeve_ann, sleeve_dd,
             (sleeve_ann / abs(sleeve_dd)) if sleeve_dd < 0 else 0.0)
        )
    for name, sleeve_total, sleeve_ann, sleeve_dd, sleeve_calmar in per_sleeve:
        print(f"| {name} alone | {sleeve_total:+.2%} | {sleeve_ann:+.2%} | {sleeve_dd:.2%} | {sleeve_calmar:.2f} |")

    mean_calmar = sum(row[4] for row in per_sleeve) / len(per_sleeve)
    best_calmar = max(row[4] for row in per_sleeve)
    print()
    print(f"mean sleeve Calmar {mean_calmar:.2f}   best sleeve {best_calmar:.2f}   portfolio {calmar:.2f}")
    if mean_calmar > 0:
        print(f"diversification gain over the average sleeve: {calmar / mean_calmar:.2f}x")
    print()
    print("Read the portfolio Calmar against the best sleeve, not against the average:")
    print("picking the best asset in advance is not something anyone can do, and the")
    print("portfolio is the honest alternative to pretending otherwise.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
