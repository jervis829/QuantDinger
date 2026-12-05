"""
Local runner for Delphi VII (regime core)
=========================================

Same harness as ``run_local_backtest.py``, different strategy file, so the two
reports are directly comparable: same engine, same fills, same commission and
slippage, same tables. Nothing in the comparison depends on which script
produced it.

    python3 docs/strategies/delphi/run_core_backtest.py --symbols BTC
    python3 docs/strategies/delphi/run_core_backtest.py \
        --start 2019-01-01 --end 2026-07-01 --symbols BTC,ETH,SOL

Everything not listed here is imported from ``run_local_backtest``: the data
loader with its epoch-unit detection and coverage checks, the metric
definitions, the beta table and the pooled t-statistic. Re-implementing any of
those would make ``core`` and ``wider_stop`` numbers incomparable, which is the
one thing this pair of scripts exists to avoid.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import run_local_backtest as harness  # noqa: E402  (path set above)

STRATEGY = HERE / "delphi_v7_core.py"
QUOTE = "USDT"

# The strategy's own defaults are the baseline: unlike the v5 ablation there is
# nothing to "fix" here, so every variant is a deliberate departure from a
# design that was chosen in advance, not from a shipped payload.
BASE = {
    "core_target_vol": 0.35,
    "core_max_gross": 1.00,
    "core_vol_floor": 0.15,
    "core_vol_lookback_d": 20,
    "core_regime": "ema",
    "core_fast_ema": 20,
    "core_slow_ema": 50,
    "core_slope_lookback_d": 4,
    "core_macd_fast": 12,
    "core_macd_slow": 26,
    "core_macd_signal": 9,
    "core_trail_atr_d": 6.0,
    "core_hard_stop_atr_d": 0.0,
    "core_cooldown_bars": 72,
    "core_rebalance_band": 0.25,
    "core_rebalance_gap_bars": 24,
    "core_enable_short": 1,
    "core_min_day_bars": 18,
    "trade_start": "2019-01-01",
}


def build_variants() -> list[dict]:
    def variant(vid: str, title: str, why: str, **overrides) -> dict:
        params = dict(BASE)
        params.update(overrides)
        return {"id": vid, "title": title, "why": why, "params": params}

    return [
        variant("core", "制度核心（默认）",
                "the design this file was written for: exposure follows the daily regime, "
                "sized to a 35% vol target, exited by regime flip or a 6 ATR daily trail"),
        variant("core_long_only", "只做多",
                "the same book with the mirrored down regime switched off: are the shorts "
                "paying for themselves, or are they the cost of symmetry?",
                core_enable_short=0),
        variant("core_no_trail", "只靠制度翻转离场",
                "trail distance set wider than any daily range the asset has: isolates how "
                "much of the drawdown control came from the trail rather than the regime",
                core_trail_atr_d=50.0),
        variant("core_trail3", "更紧的 trail（3 ATR）",
                "half the give-back, twice the whipsaw: the classic trend-following trade-off, "
                "measured rather than asserted",
                core_trail_atr_d=3.0),
        variant("core_long_2x", "只做多 + 风险预算翻倍",
                "the long-only book with twice the risk budget. Not a recommendation: it is how "
                "the risk-return line is drawn, so the choice becomes a budget rather than a "
                "guess -- and so the cost of that choice is on the page before it is made",
                core_enable_short=0, core_target_vol=0.70, core_max_gross=2.00),
        variant("core_lever2", "vol 目标 70% / 上限 2x",
                "the same signal with twice the risk budget. It exists to show the shape of "
                "the risk-return line, not as a recommendation -- funding is not modelled here",
                core_target_vol=0.70, core_max_gross=2.00),
    ]


# --------------------------------------------------------------- the sweep
# The regime is the only part of this strategy that is still an opinion: a
# trend is "close above the slow EMA, fast above slow, slow rising". EMA50 was
# never more than a reasonable first guess, so the estimator is a parameter and
# this grid is the set of estimators worth comparing.
#
# Read the protocol in README.md before using any of this. Twelve configs over
# six correlated assets has a winner by construction; the sweep exists to
# produce a *candidate*, and only an independent window or an independent set
# of symbols can confirm one.
SWEEP_BASE = dict(BASE, core_enable_short=0)

SWEEP_GRID = [
    ("ema20_50", "默认 EMA20/50", {}),
    ("ema10_30", "快慢都缩短", {"core_fast_ema": 10, "core_slow_ema": 30}),
    ("ema20_30", "只缩短慢线", {"core_slow_ema": 30}),
    ("ema20_60", "慢线加长到 60", {"core_slow_ema": 60}),
    ("ema30_60", "整体后移一档", {"core_fast_ema": 30, "core_slow_ema": 60}),
    ("ema30_90", "更慢的一档", {"core_fast_ema": 30, "core_slow_ema": 90}),
    ("ema50_100", "只为确认方向是否单调", {"core_fast_ema": 50, "core_slow_ema": 100}),
    ("ema50_200", "经典长周期", {"core_fast_ema": 50, "core_slow_ema": 200}),
    ("macd", "MACD 水上/水下（无斜率项）", {"core_regime": "macd"}),
    ("ema20_50_macd", "EMA 与 MACD 同时成立", {"core_regime": "ema_macd"}),
    ("slope2", "斜率窗口 4→2 天", {"core_slope_lookback_d": 2}),
    ("slope8", "斜率窗口 4→8 天", {"core_slope_lookback_d": 8}),
]


def sweep_variants() -> list[dict]:
    out = []
    for cid, title, overrides in SWEEP_GRID:
        params = dict(SWEEP_BASE)
        params.update(overrides)
        out.append({"id": cid, "title": title, "why": "regime sweep", "params": params})
    return out


BASELINE_CONFIG = "ema20_50"


def _paired_vs_baseline(group: list[dict], baseline: dict[str, float]) -> tuple[float, float]:
    """Mean Calmar difference against the default, and its paired t.

    A ranking says which row is first; it does not say whether first is
    different from second. Twelve configs over six correlated assets produce a
    leader from noise alone, so the column that decides anything is this one:
    if the gap between the leader and the default is inside the spread of the
    per-symbol gaps, the leader is the default with a different label.
    """
    diffs = []
    for row in group:
        base = baseline.get(row["symbol"])
        if base is None:
            continue
        diffs.append(float(row["calmar"]) - base)
    if len(diffs) < 2:
        return 0.0, 0.0
    mean = sum(diffs) / len(diffs)
    spread = harness._stdev(diffs)
    if spread <= 0:
        return mean, 0.0
    return mean, mean / (spread / (len(diffs) ** 0.5))


def _render_sweep(rows: list[dict]) -> str:
    """Rank configurations by mean Calmar, and show the spread behind the mean.

    A single mean hides the only thing that matters for a rule meant to work on
    every asset: whether it wins everywhere or once. So the table carries the
    worst symbol, the count that beat buy & hold, and the number of episodes --
    a config that only looks good because it traded twice is not a discovery.
    """
    by_variant: dict[str, list[dict]] = {}
    for row in rows:
        by_variant.setdefault(row["variant"], []).append(row)

    baseline = {
        row["symbol"]: float(row["calmar"])
        for row in by_variant.get(BASELINE_CONFIG, [])
    }
    lines = [
        "",
        "## Regime sweep (ranked by mean Calmar)",
        "",
        "| config | mean Calmar | Δ vs default | t vs default | worst Calmar | mean ret |"
        " mean dd | beats b&h | episodes |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    ranked = sorted(
        by_variant.items(),
        key=lambda kv: -(sum(r["calmar"] for r in kv[1]) / len(kv[1])),
    )
    for vid, group in ranked:
        n = len(group)
        mean_calmar = sum(r["calmar"] for r in group) / n
        worst = min(r["calmar"] for r in group)
        mean_ret = sum(r["return"] for r in group) / n
        mean_dd = sum(r["max_dd"] for r in group) / n
        beats = sum(1 for r in group if r["calmar"] > r.get("bh_calmar", 0.0))
        episodes = sum(int(r.get("episodes", 0)) for r in group)
        if vid == BASELINE_CONFIG:
            delta, paired_t = 0.0, 0.0
        else:
            delta, paired_t = _paired_vs_baseline(group, baseline)
        lines.append(
            f"| `{vid}` | {mean_calmar:.2f} | {delta:+.2f} | {paired_t:+.1f} | {worst:.2f} | "
            f"{mean_ret:+.0%} | {mean_dd:.0%} | {beats}/{n} | {episodes} |"
        )
    lines += [
        "",
        "Ranking is in-sample by construction: these are the symbols and the years",
        "the strategy was designed on. The order below is a hypothesis, not a result.",
        "",
        "`t vs default` is the number that decides. It is the paired t-statistic of",
        "the per-symbol Calmar difference against `ema20_50`; below ~2 the leader is",
        "the default with a different label, and switching to it is chasing noise.",
        "A real parameter shows up as a whole plateau of configs that all beat the",
        "default with |t| > 2 -- not as one row at the top.",
    ]
    return "\n".join(lines)


def code_for(instrument: str) -> str:
    source = STRATEGY.read_text(encoding="utf-8")
    marker = 'INSTRUMENT = "Crypto:BTC/USDT@swap"'
    if marker not in source:
        raise SystemExit(f"{STRATEGY} no longer declares {marker}")
    return source.replace(marker, f'INSTRUMENT = "{instrument}"')


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Delphi VII regime core, locally.")
    parser.add_argument("--symbols", default="BTC,ETH,SOL")
    parser.add_argument("--variants", default="core")
    parser.add_argument("--list-variants", action="store_true")
    parser.add_argument(
        "--sweep", action="store_true",
        help="run the pre-registered regime grid, long-only, and rank by mean Calmar",
    )
    parser.add_argument("--start", default="2019-01-01")
    parser.add_argument("--end", default="2026-07-01")
    parser.add_argument("--data-dir", default=str(HERE / "data"))
    parser.add_argument("--out-dir", default=str(HERE / "out"))
    parser.add_argument("--fetch", action="store_true")
    parser.add_argument("--exchange", default="binance")
    parser.add_argument(
        "--params", default="",
        help='JSON overrides applied to every chosen variant, e.g. --params \'{"core_regime":"macd"}\'',
    )
    parser.add_argument("--diagnose", action="store_true")
    parser.add_argument(
        "--no-curves", action="store_true",
        help="do not write per-symbol equity curves (portfolio_from_curves.py reads them)",
    )
    parser.add_argument("--confined", action="store_true")
    parser.add_argument("--initial-capital", type=float, default=10000.0)
    parser.add_argument("--commission", type=float, default=0.0005)
    parser.add_argument("--slippage", type=float, default=0.0002)
    parser.add_argument("--leverage", type=float, default=3.0)
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    variants = build_variants()

    if args.list_variants:
        for item in variants:
            print(f"{item['id']:<16} {item['title']}")
        return 0

    if args.sweep:
        variants = sweep_variants()
    known = {item["id"] for item in variants}
    wanted = [name.strip() for name in args.variants.split(",") if name.strip()] if not args.sweep else []
    unknown = [name for name in wanted if name not in known]
    if unknown:
        raise SystemExit(
            f"unknown variant(s): {unknown}\nknown: {sorted(known)}\n"
            "run with --list-variants to see what each one changes"
        )
    chosen = variants if args.sweep else [item for item in variants if item["id"] in wanted]
    overrides: dict = {}
    if args.params:
        try:
            overrides = json.loads(args.params)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"--params is not valid JSON: {exc}") from exc
        if not isinstance(overrides, dict):
            raise SystemExit("--params must be a JSON object")
        unknown = sorted(set(overrides) - set(BASE))
        if unknown:
            raise SystemExit(f"--params: unknown key(s) {unknown}\nknown: {sorted(BASE)}")
        # Applied after variant construction so the sweep's own overrides are
        # what is being changed, not silently replaced.
        for item in chosen:
            item["params"].update(overrides)
        print(f"[params] overriding {sorted(overrides)}")

    if args.diagnose:
        for item in chosen:
            item["params"]["diag"] = 1

    bases = [name.strip().upper() for name in args.symbols.split(",") if name.strip()]
    data_dir = Path(args.data_dir)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    harness.preflight()
    harness._prepare_runtime(args.confined)

    frames = {}
    for base in bases:
        frame = harness.load_frame(
            data_dir, base, fetch=args.fetch, start=args.start, end=args.end,
            exchange=args.exchange,
        )
        frames[base] = frame
        print(f"[data  ] {base}: {len(frame)} bars {frame.index[0]} .. {frame.index[-1]}")

    rows = []
    pooled: dict[str, dict] = {}
    wrote_curves = False
    for variant in chosen:
        for base in bases:
            instrument = f"Crypto:{base}/{QUOTE}@swap"
            code = code_for(instrument)
            started = time.time()
            result = harness.run_one(code, instrument, frames[base], variant["params"], args)
            metrics = harness._metrics(result, frames[base])
            if not args.no_curves:
                # One file per (variant, symbol). Portfolio construction is the
                # one lever left that is not parameter fitting, and it needs the
                # curves, not the summary rows.
                curve_dir = out_dir / "core_curves"
                curve_dir.mkdir(parents=True, exist_ok=True)
                wrote_curves = True
                with (curve_dir / f"{variant['id']}_{base}.csv").open(
                    "w", newline="", encoding="utf-8"
                ) as fh:
                    writer = csv.writer(fh)
                    writer.writerow(["time", "value"])
                    for point in result.get("equityCurve") or []:
                        if isinstance(point, dict):
                            writer.writerow([point.get("time"), point.get("value")])

            bucket = pooled.setdefault(variant["id"], {"trades": [], "episodes": []})
            bucket["trades"].extend(metrics.pop("trade_returns", []))
            bucket["episodes"].extend(metrics.pop("episode_returns", []))
            rows.append({"variant": variant["id"], "symbol": base, **metrics})
            print(
                f"[run   ] {variant['id']:<14} {base:<4} "
                f"ret={metrics['return']:>8.2%} dd={metrics['max_dd']:>8.2%} "
                f"trades={int(metrics['closed_trades']):>4} fills={int(metrics['executions']):>4} "
                f"exp={metrics['exposure']:>5.2f}x in={metrics['in_market']:>4.0%} "
                f"({time.time() - started:.1f}s)"
            )
            # The invariant that would have caught the first run immediately:
            # a book cannot average more than its own gross cap. Everything
            # downstream of this number is meaningless if it is violated, so
            # say so instead of leaving it to be noticed in a -87% drawdown.
            cap = float(variant["params"].get("core_max_gross", 1.0))
            if metrics["exposure"] > cap * 1.05:
                print(
                    f"[warn  ] {variant['id']} {base}: average exposure "
                    f"{metrics['exposure']:.2f}x exceeds the {cap:.2f}x cap.\n"
                    "         The sizing is not doing what the parameters say; "
                    "do not read the return column."
                )
            diag_lines = [
                line.split("[diag]", 1)[1]
                for line in (result.get("logs") or [])
                if isinstance(line, str) and "[diag]" in line
            ]
            if diag_lines:
                print(harness._explain_diag(diag_lines[-1]))

    if wrote_curves:
        # The curve files are named by variant and symbol only, so a run with
        # --params silently replaces the ones an earlier configuration wrote.
        # Building a portfolio out of a mixture of two configurations is the
        # kind of mistake that produces a plausible number and no error, so say
        # which configuration is on disk.
        applied = ", ".join(f"{k}={v}" for k, v in sorted((overrides or {}).items())) or "defaults"
        print(f"[curves] out/core_curves now holds this run's configuration ({applied})")

    csv_path = out_dir / ("delphi_core_sweep.csv" if args.sweep else "delphi_core_results.csv")
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    report = _render_sweep(rows) if args.sweep else harness._render(rows, bases, pooled)
    md_path = out_dir / ("delphi_core_sweep.md" if args.sweep else "delphi_core_summary.md")
    md_path.write_text(report, encoding="utf-8")
    print(f"\nwrote {csv_path}\nwrote {md_path}\n")
    print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
