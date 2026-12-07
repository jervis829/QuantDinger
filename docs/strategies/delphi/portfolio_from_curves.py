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

The windows are intersected: a sleeve that starts later is simply absent before
its first bar, and combining is restricted to the bars where every sleeve
exists, so no sleeve is credited with returns it did not have.

It also prints why the drawdown did or did not fall
---------------------------------------------------
A portfolio of K sleeves is supposed to cut risk by roughly sqrt(K). Whether it
does depends on one number -- how correlated the sleeves are -- and on one
shape: whether their worst drawdowns happen at the same time. Both are printed,
because "the drawdown barely moved" and "the drawdown halved" are the same
sentence until you know whether the sleeves were one bet or sixteen.

Correlations here are computed over every shared bar, flat bars included: a
sleeve sitting in cash has a zero return and a zero covariance, and that is
exactly the diversification being measured. Correlating only the bars where
both sleeves were long would flatter the portfolio by hiding its cash.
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


def per_bar_returns(values: list[float]) -> list[float]:
    """Simple returns between adjacent bars; flat bars are zeros, not gaps."""
    out = [0.0]
    for i in range(1, len(values)):
        previous = values[i - 1]
        out.append((values[i] / previous - 1.0) if previous > 0 else 0.0)
    return out


def correlation(a: list[float], b: list[float]) -> float:
    """Pearson correlation; 0.0 when either side has no variance."""
    n = min(len(a), len(b))
    if n < 2:
        return 0.0
    mean_a = sum(a[:n]) / n
    mean_b = sum(b[:n]) / n
    cov = sum((a[i] - mean_a) * (b[i] - mean_b) for i in range(n))
    var_a = sum((x - mean_a) ** 2 for x in a[:n])
    var_b = sum((x - mean_b) ** 2 for x in b[:n])
    if var_a <= 0 or var_b <= 0:
        return 0.0
    return cov / (var_a * var_b) ** 0.5


def pairwise_correlations(curves: dict[str, dict[str, float]], times: list[str]) -> list[tuple[str, str, float]]:
    """Every sleeve pair's correlation over the shared bars."""
    series = {name: per_bar_returns([s[t] for t in times]) for name, s in curves.items()}
    out = []
    names = sorted(series)
    for i, left in enumerate(names):
        for right in names[i + 1:]:
            out.append((left, right, correlation(series[left], series[right])))
    return out


def trough_index(values: list[float]) -> tuple[int, int]:
    """(peak bar, trough bar) of the deepest peak-to-trough fall."""
    peak_value = values[0] if values else 0.0
    peak_at = 0
    worst = 0.0
    worst_at = 0
    worst_peak_at = 0
    for i, value in enumerate(values):
        if value > peak_value:
            peak_value, peak_at = value, i
        if peak_value > 0:
            drawdown = value / peak_value - 1.0
            if drawdown < worst:
                worst, worst_at, worst_peak_at = drawdown, i, peak_at
    return worst_peak_at, worst_at


def scaled(values: list[float], scale: float) -> list[float]:
    """The same book held at `scale` times the size, from the per-bar returns.

    Multiplying the return series is not the same as multiplying the equity:
    the second one invents compounding that never happened. This recomputes the
    curve bar by bar, so the drawdown of a 3x book is the drawdown a 3x book
    would have had.
    """
    out = [1.0]
    for i in range(1, len(values)):
        previous = values[i - 1]
        r = (values[i] / previous - 1.0) if previous > 0 else 0.0
        out.append(out[-1] * (1.0 + scale * r))
    return out


def wipeout_bar(values: list[float], scale: float) -> int | None:
    """First bar whose loss, at this scale, takes the account to zero or below."""
    for i in range(1, len(values)):
        previous = values[i - 1]
        r = (values[i] / previous - 1.0) if previous > 0 else 0.0
        if 1.0 + scale * r <= 0.0:
            return i
    return None


def implied_ceiling(mean_calmar: float, rho: float) -> float:
    """What the book's Calmar should be, from its sleeves and their correlation.

    Calmar_p = ann_p / dd_p, and equal weights leave ann_p at the sleeve average
    while pushing dd_p to sqrt(rho) of it. So the whole design collapses to one
    line: portfolio Calmar = mean sleeve Calmar / sqrt(rho). Printing it next to
    the measured number shows where the improvement has to come from -- a better
    sleeve, not a better diet of sleeves.
    """
    floor = (max(rho, 0.0)) ** 0.5
    return (mean_calmar / floor) if floor > 0 else 0.0


def sleeve_headroom(rho: float, ratio: float) -> tuple[float, float]:
    """(floor, headroom) for the drawdown of an equal-weight book.

    As the sleeve count grows, the book's drawdown converges to sqrt(rho) times
    the average sleeve's, so the distance between where the book is and that
    floor is everything more sleeves can still buy. Reporting the gap is more
    honest than reporting "correlation is low, add more".
    """
    floor = (max(rho, 0.0)) ** 0.5
    headroom = max(0.0, 1.0 - floor / ratio) if ratio > 0 else 0.0
    return floor, headroom


def drawdown_episodes(values: list[float]) -> list[tuple[int, int, int | None, float]]:
    """One entry per peak-to-recovery run: (peak, trough, recovery or None, depth).

    A drawdown is a period, not a number. How many periods, how deep, and how
    long they last decide whether a person actually holds the book, so the
    episodes are listed rather than reduced to a single worst case.
    """
    episodes = []
    peak_value = values[0] if values else 0.0
    peak_at = 0
    trough_at = 0
    worst = 0.0
    in_drawdown = False
    for i, value in enumerate(values):
        if value >= peak_value:
            if in_drawdown:
                episodes.append((peak_at, trough_at, i, worst))
            peak_value, peak_at = value, i
            trough_at, worst, in_drawdown = i, 0.0, False
        else:
            in_drawdown = True
            depth = value / peak_value - 1.0
            if depth < worst:
                worst, trough_at = depth, i
    if in_drawdown:
        episodes.append((peak_at, trough_at, None, worst))
    return episodes


def underwater_share(values: list[float]) -> tuple[float, float]:
    """(share of all bars below a previous high, share of the bars that moved).

    The first number is inflated by cash: a flat bar can never be a new high, so
    a book that is in the market a fifth of the time reads as "99% under water"
    while it is mostly just idle. The second number divides out the flat bars
    and is the one that describes the experience.
    """
    if not values:
        return 0.0, 0.0
    peak = values[0]
    below = 0
    moved = 0
    moved_below = 0
    for i, value in enumerate(values):
        peak = max(peak, value)
        if value < peak:
            below += 1
        if i and value != values[i - 1]:
            moved += 1
            if value < peak:
                moved_below += 1
    return below / len(values), (moved_below / moved) if moved else 0.0


def episode_days(times: list[str], episode) -> float:
    """Peak to recovery in days; an open episode ends at the last bar."""
    peak_at, _, recovered_at, _ = episode
    end = recovered_at if recovered_at is not None else len(times) - 1
    return (parse_time(times[end]) - parse_time(times[peak_at])).total_seconds() / 86400.0


def worst_rolling(values: list[float], bars: int) -> float:
    """Worst return over any `bars`-long window, which is what a bad quarter feels like."""
    if bars <= 0 or len(values) <= bars:
        return 0.0
    worst = 0.0
    for i in range(bars, len(values)):
        base = values[i - bars]
        if base > 0:
            worst = min(worst, values[i] / base - 1.0)
    return worst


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


def parse_time(value: str):
    from datetime import datetime

    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def span_hours(times: list[str]) -> float:
    try:
        return (parse_time(times[-1]) - parse_time(times[0])).total_seconds() / 3600.0
    except (ValueError, IndexError):
        return 0.0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Equal-weight portfolio from per-symbol curves.")
    parser.add_argument("--curve-dir", default=str(HERE / "out" / "core_curves"))
    parser.add_argument("--variant", default="core_long_only")
    parser.add_argument("--symbols", default="", help="comma separated; default is every curve found")
    parser.add_argument(
        "--pain",
        action="store_true",
        help="report the drawdown episodes and the worst rolling windows, not just the deepest one",
    )
    parser.add_argument(
        "--scales",
        default="",
        help="comma separated position sizes to report, e.g. 0.5,1,2,3; empty skips the table",
    )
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
    sleeve_trough_at = {}
    for name, series in sorted(curves.items()):
        sleeve_times = [t for t in times if t in series]
        sleeve_values = [series[t] for t in sleeve_times]
        sleeve_hours = span_hours(sleeve_times)
        sleeve_total = sleeve_values[-1] / sleeve_values[0] - 1.0
        sleeve_dd = max_drawdown(sleeve_values)
        sleeve_ann = annualised(sleeve_values, sleeve_hours)
        sleeve_trough_at[name] = sleeve_times[trough_index(sleeve_values)[1]]
        per_sleeve.append(
            (name, sleeve_total, sleeve_ann, sleeve_dd,
             (sleeve_ann / abs(sleeve_dd)) if sleeve_dd < 0 else 0.0)
        )
    for name, sleeve_total, sleeve_ann, sleeve_dd, sleeve_calmar in per_sleeve:
        print(f"| {name} alone | {sleeve_total:+.2%} | {sleeve_ann:+.2%} | {sleeve_dd:.2%} | {sleeve_calmar:.2f} |")

    mean_calmar = sum(row[4] for row in per_sleeve) / len(per_sleeve)
    best_calmar = max(row[4] for row in per_sleeve)
    beaten = sum(1 for row in per_sleeve if row[4] < calmar)
    print()
    print(f"mean sleeve Calmar {mean_calmar:.2f}   best sleeve {best_calmar:.2f}   portfolio {calmar:.2f}")
    if mean_calmar > 0:
        print(f"diversification gain over the average sleeve: {calmar / mean_calmar:.2f}x")
    print(f"the portfolio beats {beaten} of {len(per_sleeve)} sleeves on Calmar "
          "without knowing which would win")

    # --- why the drawdown did or did not fall -----------------------------
    pairs = pairwise_correlations(curves, times)
    if pairs:
        rho_mean = sum(row[2] for row in pairs) / len(pairs)
        rho_lo = min(pairs, key=lambda row: row[2])
        rho_hi = max(pairs, key=lambda row: row[2])
        print()
        print(f"pairwise correlation of sleeve returns  mean {rho_mean:+.2f}")
        print(f"  least  {rho_lo[0]}/{rho_lo[1]} {rho_lo[2]:+.2f}   "
              f"most {rho_hi[0]}/{rho_hi[1]} {rho_hi[2]:+.2f}")

    mean_sleeve_dd = sum(row[3] for row in per_sleeve) / len(per_sleeve)
    portfolio_trough = times[trough_index(values)[1]]
    print(f"drawdowns  mean sleeve {mean_sleeve_dd:.2%}   portfolio {dd:.2%}   "
          f"(ratio {dd / mean_sleeve_dd:.2f}x)" if mean_sleeve_dd < 0 else "")

    from datetime import timedelta

    window = timedelta(days=90)
    near = [name for name, at in sleeve_trough_at.items()
            if abs(parse_time(at) - parse_time(portfolio_trough)) <= window]
    print()
    print(f"portfolio trough {portfolio_trough}")
    print(f"  {len(near)} of {len(per_sleeve)} sleeves bottom out within 90 days of it")
    clustered = len(near) * 4 >= len(per_sleeve) * 3
    if clustered and rho_mean >= 0.5:
        print("  -> one bet: the sleeves move together and bottom out together.")
    elif clustered:
        print("  -> the sleeves bottom out together but are not correlated day to")
        print("     day: one shared crash, plus sleeve-specific noise.")
    elif rho_mean >= 0.5:
        print("  -> the sleeves move together but bottom out at different times.")
    else:
        print("  -> low correlation and troughs that do not line up: this is what")
        print("     diversification is supposed to look like.")

    # The useful number is not whether more sleeves help in principle, but how
    # much of the possible benefit is already banked. Equal weights converge to
    # sqrt(rho) of the average sleeve's drawdown as the sleeve count grows, so
    # the gap between here and that floor is all that adding sleeves can buy.
    if pairs and mean_sleeve_dd < 0:
        ratio = dd / mean_sleeve_dd
        floor, headroom = sleeve_headroom(rho_mean, ratio)
        print(f"     floor for any number of sleeves: sqrt(rho) = {floor:.2f}x"
              f"   (this book: {ratio:.2f}x)")
        print(f"     headroom left from adding sleeves: {headroom:.0%}")
        ceiling_calmar = implied_ceiling(mean_calmar, rho_mean)
        print(f"     what the two numbers imply: mean sleeve {mean_calmar:.2f}"
              f" / sqrt(rho) {floor:.2f} = {ceiling_calmar:.2f}, measured {calmar:.2f}")
        print(f"     so a portfolio Calmar of 1.00 needs a sleeve at"
              f" {floor:.2f} or better; the sleeves average {mean_calmar:.2f}")
        if headroom >= 0.2:
            print("  -> more sleeves are still worth adding.")
        else:
            print("  -> adding sleeves is finished. The remaining problem is not")
            print("     diversification, and no number of tickers will fix it.")

    if args.pain:
        episodes = drawdown_episodes(values)
        print()
        print("What the drawdown cost in time, which is the part that decides")
        print("whether you keep holding it:")
        print()
        for threshold in (0.10, 0.20, 0.30):
            deeper = [ep for ep in episodes if ep[3] <= -threshold]
            if not deeper:
                continue
            depths = sorted(ep[3] for ep in deeper)
            print(f"  episodes deeper than {-threshold:>4.0%}: {len(deeper):>2}"
                  f"   median depth {depths[len(depths) // 2]:.2%}")
        if episodes:
            deepest = min(episodes, key=lambda ep: ep[3])
            covered = (f"back above that peak after {episode_days(times, deepest):.0f} days"
                       if deepest[2] is not None else "never got back above it")
            print(f"  deepest: {deepest[3]:.2%} from {times[deepest[0]][:10]}"
                  f" to {times[deepest[1]][:10]}, {covered}")
            deep = [ep for ep in episodes if ep[3] <= -0.10]
            if deep:
                lengths = sorted(episode_days(times, ep) for ep in deep)
                print(f"  episodes deeper than -10% lasted {lengths[0]:.0f} to "
                      f"{lengths[-1]:.0f} days, median {lengths[len(lengths) // 2]:.0f}")
            longest = max(episodes, key=lambda ep: episode_days(times, ep))
            print(f"  longest time under water: {episode_days(times, longest):.0f} days,"
                  f" from {times[longest[0]][:10]} at {longest[3]:.2%}")
        share_all, share_moved = underwater_share(values)
        print(f"  bars below the high-water mark: {share_all:.0%} of all bars,"
              f" {share_moved:.0%} of the ones that moved")
        for days in (30, 90, 180):
            worst = worst_rolling(values, int(days * 24))
            if worst < 0:
                print(f"  worst {days:>3}-day window: {worst:.2%}")

    if args.scales.strip():
        requested = []
        for token in args.scales.split(","):
            token = token.strip()
            if not token:
                continue
            try:
                requested.append(float(token))
            except ValueError:
                raise SystemExit(f"--scales: {token!r} is not a number")
        if requested:
            print()
            print("Size, not edge: the same book held larger. Calmar is a ratio, so it")
            print("barely moves -- what moves is how much of it you can survive.")
            print()
            print("| scale | return | annualised | max dd | Calmar | verdict |")
            print("|---|---|---|---|---|---|")
            for scale in requested:
                curve = scaled(values, scale)
                wipe = wipeout_bar(values, scale)
                scaled_dd = max_drawdown(curve)
                scaled_ann = annualised(curve, hours)
                scaled_calmar = (scaled_ann / abs(scaled_dd)) if scaled_dd < 0 else 0.0
                if wipe is not None:
                    verdict = f"wiped out at {times[wipe]}"
                elif scaled_dd <= -0.8:
                    verdict = "survivable on paper only"
                elif scaled_dd <= -0.5:
                    verdict = "most people stop here"
                else:
                    verdict = "ok"
                print(f"| {scale:g}x | {curve[-1] - 1.0:+.2%} | {scaled_ann:+.2%} | "
                      f"{scaled_dd:.2%} | {scaled_calmar:.2f} | {verdict} |")
            print()
            print("Read the drawdown column, not the Calmar column, across these rows.")
            print("Calmar drifts up with size by construction: the drawdown is capped at")
            print("-100% while the return is not, on a path that went up a lot. A row")
            print("that looks better risk-adjusted is just a bigger bet, and -68% is a")
            print("number you live through, not a number you average.")
            print()
            print("Funding, margin and the engine's own gross cap are not modelled, so a")
            print("row above 1x is what the returns imply, not what this backtest ran.")

    print()
    print("Read the portfolio Calmar against the best sleeve, not against the average:")
    print("picking the best asset in advance is not something anyone can do, and the")
    print("portfolio is the honest alternative to pretending otherwise.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
