"""
Local runner for Delphi VIII (three timeframes)
===============================================

Same harness as ``run_local_backtest.py``: same engine, same fills, same
commission, same metric definitions. The only thing that changes is which
strategy file is executed, so a Delphi VIII number and a Delphi VII number are
produced by the same machinery.

    python docs/strategies/delphi/run_mtf_backtest.py --symbols BTC,ETH
    python docs/strategies/delphi/run_mtf_backtest.py --list-variants

The default variant is STRATEGY_MTF_SPEC.md v2 exactly as written. Everything
else is one of the four experiments in section 14.2, and each exists to settle a
question that the specification cannot answer by argument:

    spec        daily permits, 4H locates, 1H times, 4H structure stops
    short_off   the same without the short side
    scale_1h    depth and stop measured on the 1H clock instead (experiment A+B)
    partial_1r  bank half at 1R instead of 2R (experiment C)
    stop_only   no partial and no trail: stop or premise, nothing else (C, arm 3)
    so_long     stop_only without the short side -- the two arms the first real
                run said were worth combining

A variant is a measurement, not a candidate. Only `spec` is the strategy.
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

STRATEGY = HERE / "delphi_v8_mtf.py"
QUOTE = "USDT"

BASE = {
    "mtf_fast": 20,
    "mtf_slow": 50,
    "mtf_depth_min": 0.5,
    "mtf_depth_max": 2.0,
    "mtf_zone_bars": 12,
    "mtf_atr4h_period": 24,
    "mtf_buffer_atr": 0.3,
    "mtf_short_buffer_atr": 0.45,
    "mtf_min_stop_pct": 0.01,
    "mtf_max_stop_atr": 3.0,
    "mtf_enable_short": 1,
    "mtf_partial_at_r": 2.0,
    "mtf_partial_frac": 0.5,
    "mtf_risk_frac": 0.005,
    "mtf_max_gross": 1.0,
    "mtf_cooldown_bars": 6,
    "mtf_max_entries_per_leg": 2,
    "mtf_scale_1h": 0,
    "mtf_min_day_bars": 18,
    "trade_start": "2019-01-01",
}


def build_variants():
    def variant(vid, title, why, **overrides):
        params = dict(BASE)
        params.update(overrides)
        return {"id": vid, "title": title, "why": why, "params": params}

    return [
        variant("spec", "v2 as written",
                "daily permits, 4H locates, 1H times, 4H structure stops"),
        variant("short_off", "long only", "does the short side pay for its wicks?",
                mtf_enable_short=0),
        variant("scale_1h", "1H scale", "depth and stop on the 1H clock (experiment A+B)",
                mtf_scale_1h=1),
        variant("partial_1r", "bank at 1R", "instead of 2R (experiment C)",
                mtf_partial_at_r=1.0),
        variant("stop_only", "no partial", "no partial and no trail (experiment C, arm 3)",
                mtf_partial_at_r=0),
        variant("so_long", "no partial, long only",
                "the combination the diagnostics pointed at: let the premise run, "
                "and do not pay for the short side's wicks",
                mtf_partial_at_r=0, mtf_enable_short=0),
    ]


def code_for(instrument: str) -> str:
    source = STRATEGY.read_text(encoding="utf-8")
    marker = 'INSTRUMENT = "Crypto:BTC/USDT@swap"'
    if marker not in source:
        raise SystemExit(f"{STRATEGY} no longer declares {marker}")
    return source.replace(marker, f'INSTRUMENT = "{instrument}"')


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Delphi VIII multi-timeframe, locally.")
    parser.add_argument("--symbols", default="BTC,ETH,SOL")
    parser.add_argument("--variants", default="spec")
    parser.add_argument("--list-variants", action="store_true")
    parser.add_argument("--params", default="", help='JSON overrides, e.g. \'{"mtf_risk_frac":0.01}\'')
    parser.add_argument("--start", default="2020-01-01")
    parser.add_argument("--end", default="2026-07-01")
    parser.add_argument("--data-dir", default=str(HERE / "data"))
    parser.add_argument("--out-dir", default=str(HERE / "out"))
    parser.add_argument("--fetch", action="store_true", help="download missing candles from the exchange")
    parser.add_argument("--exchange", default="binance")
    parser.add_argument("--initial-capital", type=float, default=10000.0)
    parser.add_argument("--commission", type=float, default=0.0005)
    parser.add_argument("--slippage", type=float, default=0.0002)
    parser.add_argument("--leverage", type=float, default=3.0)
    parser.add_argument("--confined", action="store_true", help="do not set SAFE_EXEC_ALLOW_NO_LANDLOCK")
    parser.add_argument("--no-curves", action="store_true", help="skip writing per-symbol equity curves")
    parser.add_argument("--diagnose", action="store_true", help="log the gate counters (implies diag=1)")
    return parser.parse_args(argv)


def _render(rows) -> str:
    lines = [
        "# Delphi VIII multi-timeframe",
        "",
        "Execution model: signal at bar close, fill at the next bar's open.",
        "`episodes` groups a round trip as one bet; `t episode` is the number to believe.",
        "",
        "| variant | symbol | return | max dd | calmar | trades | episodes | win rate | "
        "avg episode | t episode | exposure | in market | exits |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        lines.append(
            f"| `{row['variant']}` | {row['symbol']} | {row['return']:+.2%} | {row['max_dd']:.2%} | "
            f"{row['calmar']:+.2f} | {int(row['closed_trades'])} | {int(row['episodes'])} | "
            f"{row['win_rate'] * 100:.1f}% | {row['avg_episode'] * 100:+.2f}% | {row['t_episode']:+.1f} | "
            f"{row['exposure']:.2f}x | {row['in_market']:.0%} | {row['exits']} |"
        )
    lines += [
        "",
        "`spec` is the strategy. Every other row answers one question from section",
        "14.2 of the spec; none of them is a candidate to ship.",
    ]
    return "\n".join(lines)


def main(argv=None) -> int:
    args = parse_args(argv)
    variants = build_variants()

    if args.list_variants:
        for item in variants:
            print(f"{item['id']:<16} {item['title']}")
        return 0

    known = {item["id"] for item in variants}
    wanted = {name.strip() for name in args.variants.split(",") if name.strip()}
    if wanted - known:
        raise SystemExit(f"unknown variant(s): {sorted(wanted - known)}\nknown: {sorted(known)}")
    chosen = [item for item in variants if item["id"] in wanted]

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
            data_dir, base, fetch=args.fetch, start=args.start, end=args.end, exchange=args.exchange,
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
                curve_dir = out_dir / "mtf_curves"
                curve_dir.mkdir(parents=True, exist_ok=True)
                wrote_curves = True
                with (curve_dir / f"{variant['id']}_{base}.csv").open("w", newline="", encoding="utf-8") as fh:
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
                f"trades={int(metrics['closed_trades']):>4} ep={int(metrics['episodes']):>4} "
                f"exp={metrics['exposure']:>5.2f}x in={metrics['in_market']:>4.0%} "
                f"({time.time() - started:.1f}s)"
            )

    if wrote_curves:
        applied = ", ".join(f"{k}={v}" for k, v in sorted(overrides.items())) or "defaults"
        print(f"[curves] out/mtf_curves now holds this run's configuration ({applied})")

    print()
    print(_render(rows))

    print()
    print("| variant | episodes | mean episode | t episode | mean calmar |")
    print("|---|---|---|---|---|")
    for vid, bucket in pooled.items():
        episodes = bucket["episodes"]
        mean = (sum(episodes) / len(episodes) * 100.0) if episodes else 0.0
        t = harness._t_stat(episodes)
        calmars = [r["calmar"] for r in rows if r["variant"] == vid]
        mean_calmar = sum(calmars) / len(calmars) if calmars else 0.0
        print(f"| `{vid}` | {len(episodes)} | {mean:+.2f}% | {t:+.1f} | {mean_calmar:+.2f} |")

    csv_path = out_dir / "delphi_mtf_results.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    md_path = out_dir / "delphi_mtf_summary.md"
    md_path.write_text(_render(rows) + "\n", encoding="utf-8")
    print()
    print(f"wrote {csv_path}")
    print(f"wrote {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
