#!/usr/bin/env python3
"""Ablation + random-entry control for Delphi II, driven through QuantPlatform's API.

Why this exists
---------------
Delphi II v5.0's parameters were tuned by walking four versions forward on a
single 2023-10-15 .. 2026-07-01 sample.  That kind of tuning cannot tell you
which component of the strategy carries the edge: an entry filter that does
nothing and an entry filter that is essential both look like "the number went
up when I added it".  The only way to tell them apart is to remove one thing at
a time and measure, plus compare against a *random* entry that keeps every
other rule identical.

This script builds that matrix from the two rebuilt modules:

    docs/strategies/delphi/delphi_v5_1_fixed.py     behaviour-identical except
                                                    for the eight fixes, each
                                                    behind a switch
    docs/strategies/delphi/delphi_v6_vol_target.py  volatility targeting

Each variant is uploaded as its own strategy id, approved, and backtested per
symbol.  Results are written as CSV + Markdown so the decision ("keep, drop,
re-tune") is made from a table, not from memory.

Usage
-----
    export QP_ADMIN_API_KEY=...                 # same key the seeder uses
    export QUANT_API_BASE_URL=http://127.0.0.1:8000

    # 1) see what would run, no API calls
    python3 docs/strategies/delphi/run_ablation.py --dry-run

    # 2) run everything (15 variants x 3 symbols)
    python3 docs/strategies/delphi/run_ablation.py

    # 3) iterate on one axis only
    python3 docs/strategies/delphi/run_ablation.py \\
        --variants fixed,cooldown_off,impulse_v50,random_entry \\
        --symbols BTC/USDT:USDT

Notes
-----
*   The backtest window is whatever the platform is configured to use; the
    launch payload has no date fields, so this script does not pretend to set
    one.  Run the out-of-sample pass by re-pointing the platform at the older
    window and re-running with ``--out-dir out/oos``.
*   Completed runs are reused (same strategy_id + symbol), so a re-run only
    pays for what is missing.  Pass ``--force`` to re-launch everything.
*   Nothing is invented about the API: endpoints and payload fields are exactly
    those used by ``scripts/seed_delphi_strategies.py``.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from pathlib import Path

try:  # httpx ships with the QuantPlatform image
    import httpx
except ModuleNotFoundError:  # pragma: no cover - local convenience
    print("This script needs httpx (pip install httpx).", file=sys.stderr)
    raise

HERE = Path(__file__).resolve().parent
V51_CODE = HERE / "delphi_v5_1_fixed.py"
V6_CODE = HERE / "delphi_v6_vol_target.py"

DEFAULT_SYMBOLS = ["ETH/USDT:USDT", "SOL/USDT:USDT", "BTC/USDT:USDT"]

# The parameter payload v5.0 actually shipped with (copied from the seeder).
# Everything here is also v5.1's default, so "fixed" == "v5.0 + the eight fixes".
BASE_V50_PAYLOAD = {
    "bars_per_day": 24,
    "min_dist_atr_d": "0.20",
    "soft_dist_atr_d": "2.8",
    "max_dist_atr_d": "5.5",
    "short_max_dist_atr_d": "3.4",
    "extended_size_mult": "0.55",
    "short_size_mult": "0.50",
    "channel_lookback": 48,
    "channel_atr_mult": "0.10",
    "require_close_breakout": True,
    "require_ema50_slope": True,
    "enable_breakout_entry": False,
    "enable_sr_fractal_entry": True,
    "fractal_tf_bars": 3,
    "sr_touch_atr": "1.2",
    "min_pullback_atr": "2.5",
    "sr_stop_n_atr": "2.5",
    "sr_min_stop_atr": "3.5",
    "sr_max_stop_atr": "6.0",
    "one_pb_per_impulse": True,
    "fractal_arm_bars": 36,
    "init_stop_atr": "5.0",
    "trail_activate_atr": "3.5",
    "long_trail_atr": "8.0",
    "short_trail_atr": "5.4",
    "short_trail_activate_atr": "4.0",
    "short_close_anchor": True,
    "short_close_confirm_trail": True,
    "short_tp1_enable": False,
    "short_tp1_atr": "4.5",
    "short_tp1_fraction": "0.30",
    "lock_entry_atr": True,
    "enable_reversal_exit": True,
    "enable_stagnation_exit": False,
    "use_atr_risk_sizing": True,
    "risk_pct": "0.045",
}

# v6 dropped the corridor parameters; sending them would be silently ignored by
# pydantic, so they are stripped instead of shipped as decoration.
V6_DROP = {
    "bars_per_day",
    "soft_dist_atr_d",
    "short_max_dist_atr_d",
    "extended_size_mult",
    "short_size_mult",
    "channel_atr_mult",
    "require_close_breakout",
    "enable_breakout_entry",
    "enable_sr_fractal_entry",
    "short_tp1_enable",
    "short_tp1_atr",
    "short_tp1_fraction",
    "enable_stagnation_exit",
    "use_atr_risk_sizing",
    "risk_pct",
}

BASE_V6_PAYLOAD = {k: v for k, v in BASE_V50_PAYLOAD.items() if k not in V6_DROP}


def _variant(vid: str, code: Path, title: str, why: str, params: dict) -> dict:
    return {"id": vid, "code": code, "title": title, "why": why, "params": params}


def build_variants() -> list[dict]:
    """The audit matrix: one axis changed per row, everything else held fixed."""
    v = []

    def v51(vid, title, why, **overrides):
        params = dict(BASE_V50_PAYLOAD)
        params.update(overrides)
        v.append(_variant(vid, V51_CODE, title, why, params))

    def v6(vid, title, why, **overrides):
        params = dict(BASE_V6_PAYLOAD)
        params.update(overrides)
        v.append(_variant(vid, V6_CODE, title, why, params))

    # --- reference --------------------------------------------------------
    v51(
        "abl_fixed",
        "v5.1 全部修复（基准）",
        "reference: v5.0 logic + F1..F8. Every other row differs from this one "
        "by exactly one switch.",
    )

    # --- F1..F8, each switched back to v5.0 behaviour ----------------------
    v51(
        "abl_dayroll_off",
        "v5.1 关闭UTC日界（=v5.0 每24根滚动）",
        "measures F1: how much of the result depends on the daily EMA/ATR_D "
        "being rolled on the UTC boundary instead of every 24 bars.",
        utc_day_roll=False,
    )
    v51(
        "abl_stop_clamp",
        "v5.1 结构止损改回夹取（=v5.0）",
        "measures F2: v5.0 silently moved stops inside the structure when the "
        "nearest support was far away.",
        sr_stop_mode="clamp",
    )
    v51(
        "abl_cooldown_off",
        "v5.1 关闭止损冷却（=v5.0）",
        "measures F4: stop -> re-enter -> stop chains in chop.",
        cooldown_bars=0,
    )
    v51(
        "abl_impulse_v50",
        "v5.1 关闭脉冲去重（=v5.0 失效逻辑）",
        "measures F5: v5.0's one-pullback-per-impulse guard reset on every new "
        "48H high, i.e. almost every trending bar.",
        impulse_dedupe=False,
    )
    v51(
        "abl_risk_live",
        "v5.1 放开名义上限至3.0（让risk_pct真正生效）",
        "measures F6: at max_notional_frac=0.90 the 90% cap bound on nearly "
        "every trade and risk_pct was inert. 3.0 lets the 4.5% budget bind -- "
        "this is a *diagnostic*, not a recommended production setting.",
        max_notional_frac="3.0",
    )

    # --- component removal (the actual edge attribution) -------------------
    v51(
        "abl_breakout_only",
        "仅1H箱体突破引擎（关闭S/R分型）",
        "is the S/R + Chanlun engine better than the v4.x breakout engine?",
        enable_sr_fractal_entry=False,
        enable_breakout_entry=True,
    )
    v51(
        "abl_both_engines",
        "双引擎共振",
        "does adding the breakout engine on top of the S/R engine help, or just "
        "add noise?",
        enable_breakout_entry=True,
    )
    v51(
        "abl_no_sr_touch",
        "关闭支撑阻力邻近距离过滤",
        "the fractal must sit within 1.2 ATR_1H of EMA20/EMA50/neckline. With a "
        "huge tolerance the filter stops filtering: if results barely move, the "
        "filter is decoration.",
        sr_touch_atr="100",
    )
    v51(
        "abl_no_pullback",
        "关闭回撤深度过滤",
        "min_pullback_atr=2.5 (vs the 96H extreme). Same question as above.",
        min_pullback_atr="0",
    )
    v51(
        "abl_no_slope",
        "关闭日线EMA50斜率过滤",
        "how much of the trend filter comes from the slope test alone?",
        require_ema50_slope=False,
    )
    v51(
        "abl_no_reversal_exit",
        "关闭日线反转离场",
        "does the daily-reversal exit add or subtract vs stops alone?",
        enable_reversal_exit=False,
    )

    # --- the null hypothesis ---------------------------------------------
    v51(
        "abl_random_entry",
        "随机入场对照（同趋势门/同止损/同仓位）",
        "THE decisive row. Same trend gate, same stops, same sizing, but entry "
        "timing is random. If the real signal is not clearly better than this, "
        "the entry logic carries no information and the result is trend beta "
        "plus sizing.",
        # entry_mode is the *only* difference from abl_fixed: same trend gate,
        # same stops, same sizing, same universe
        entry_mode="random",
    )

    # --- the refactor -----------------------------------------------------
    v6(
        "abl_v6_voltarget",
        "v6 波动率目标 + 组合热风险",
        "5 corridor parameters replaced by target_vol / realised_vol. Should "
        "produce similar returns with far less symbol-to-symbol dispersion.",
    )
    v6(
        "abl_v6_heat_3",
        "v6 组合热预算收紧至3%",
        "does halving the heat budget keep most of the return? If yes, the "
        "return was not coming from leverage.",
        max_portfolio_heat="0.03",
    )
    return v


# ----------------------------------------------------------------- API layer
def _get(c, path, **kw):
    r = c.get(path, **kw)
    r.raise_for_status()
    return r.json()


def _pick(d: dict, names, default=None):
    for n in names:
        if isinstance(d, dict) and d.get(n) not in (None, ""):
            return d[n]
    return default


def _extract_metrics(report: dict) -> dict:
    sm = report.get("summary_metrics") or {}
    tm = report.get("trade_metrics") or {}
    return {
        "final_equity": _pick(report, ["final_equity"]) or _pick(sm, ["final_equity"]),
        "net_pnl": _pick(report, ["net_pnl"]) or _pick(sm, ["net_pnl"]),
        "total_return": _pick(sm, ["total_return", "return_pct", "net_return"]),
        "annualized_return": _pick(sm, ["annualized_return", "annual_return"]),
        "max_drawdown": _pick(sm, ["max_drawdown", "max_dd"]),
        "sharpe": _pick(sm, ["sharpe_ratio", "sharpe"]),
        "calmar": _pick(sm, ["calmar_ratio", "calmar"]),
        "trades": _pick(tm, ["total_trades", "trade_count", "trades"])
        or _pick(sm, ["total_trades", "total_executions"]),
        "win_rate": _pick(tm, ["win_rate", "winrate"]),
        "profit_factor": _pick(tm, ["profit_factor"]),
        "avg_r": _pick(tm, ["avg_r", "average_r", "avg_return"]),
        "total_fees": _pick(report, ["total_fees"]) or _pick(sm, ["total_fees"]),
        "total_funding": _pick(report, ["total_funding"]) or _pick(sm, ["total_funding"]),
    }


def run(args) -> int:
    variants = build_variants()
    if args.variants:
        wanted = {x.strip() for x in args.variants.split(",") if x.strip()}
        known = {v["id"] for v in variants}
        unknown = wanted - known
        if unknown:
            print(f"unknown variant(s): {sorted(unknown)}\nknown: {sorted(known)}", file=sys.stderr)
            return 2
        variants = [v for v in variants if v["id"] in wanted]
    symbols = [s.strip() for s in (args.symbols or ",".join(DEFAULT_SYMBOLS)).split(",") if s.strip()]
    if args.limit:
        variants, symbols = variants[: args.limit], symbols[: args.limit]

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    plan = [(v, s) for v in variants for s in symbols]
    print(f"{len(variants)} variants x {len(symbols)} symbols = {len(plan)} backtests")
    for v in variants:
        print(f"  {v['id']:<22} {v['title']}")
    if args.dry_run:
        preview = {
            "variants": [
                {
                    "id": v["id"],
                    "strategy_id": f"strat_delphi_{v['id']}",
                    "code": v["code"].name,
                    "params": v["params"],
                    "why": v["why"],
                }
                for v in variants
            ],
            "symbols": symbols,
        }
        path = out_dir / "ablation_plan.json"
        path.write_text(json.dumps(preview, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\ndry run: wrote {path} (no API calls made)")
        return 0

    base = args.base_url or os.environ.get("QUANT_API_BASE_URL", "http://127.0.0.1:8000")
    key = args.api_key or os.environ.get("QP_ADMIN_API_KEY", "admin-dev-token")
    headers = {"X-API-Key": key}

    rows = []
    raw = {}
    with httpx.Client(base_url=base, headers=headers, timeout=600.0) as c:
        _wait_health(c, base)
        existing = {s["strategy_id"] for s in _get(c, "/api/v1/strategies")}
        existing_runs = {}
        for item in _get(c, "/api/v1/runs?env=backtest"):
            if item.get("status") == "COMPLETED":
                syms = (item.get("config_snapshot") or {}).get("symbols") or []
                if syms:
                    existing_runs[(item["strategy_id"], syms[0])] = item["run_id"]

        for variant in variants:
            sid = f"strat_delphi_{variant['id']}"
            code = variant["code"].read_text(encoding="utf-8")
            if sid not in existing:
                r = c.post(
                    "/api/v1/strategies/upload",
                    json={
                        "strategy_id": sid,
                        "name": variant["title"],
                        "description": variant["why"],
                        "code": code,
                        "params": variant["params"],
                    },
                )
                r.raise_for_status()
                vid = r.json()["version_id"]
                c.post(
                    f"/api/v1/strategies/versions/{vid}/approve",
                    json={"note": f"ablation variant: {variant['why'][:120]}"},
                ).raise_for_status()
                print(f"[upload] {sid}")
            else:
                vid = f"{sid}:v1"

            for sym in symbols:
                if not args.force and (sid, sym) in existing_runs:
                    rid = existing_runs[(sid, sym)]
                    print(f"[reuse ] {sid} {sym} -> {rid}")
                else:
                    r = c.post(
                        "/api/v1/runs/launch",
                        json={
                            "strategy_id": sid,
                            "version_id": vid,
                            "env": "backtest",
                            "exchange": "binance",
                            "symbol": sym,
                            "initial_usdt": str(args.initial_usdt),
                            "async_mode": False,
                        },
                    )
                    r.raise_for_status()
                    rid = r.json()["run_id"]
                    print(f"[launch] {sid} {sym} -> {rid}")

                report = _fetch_report(c, rid)
                raw[f"{variant['id']}|{sym}"] = report
                metrics = _extract_metrics(report)
                rows.append(
                    {
                        "variant": variant["id"],
                        "title": variant["title"],
                        "why": variant["why"].replace("\n", " "),
                        "symbol": sym,
                        "run_id": rid,
                        **metrics,
                    }
                )

    csv_path = out_dir / "ablation_results.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    (out_dir / "ablation_raw_reports.json").write_text(
        json.dumps(raw, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    md = _render_markdown(rows, symbols)
    (out_dir / "ablation_summary.md").write_text(md, encoding="utf-8")
    print(f"\nwrote {csv_path}")
    print(f"wrote {out_dir / 'ablation_summary.md'}")
    print(md)
    return 0


def _wait_health(c, base):
    for attempt in range(30):
        try:
            if c.get("/api/v1/health").status_code == 200:
                return
        except Exception:  # noqa: BLE001 - startup race
            pass
        if attempt == 29:
            raise RuntimeError(f"QuantPlatform API at {base} did not become healthy within 60s")
        time.sleep(2.0)


def _fetch_report(c, run_id, attempts: int = 10):
    last = {}
    for i in range(attempts):
        last = _get(c, f"/api/v1/runs/backtest/{run_id}/report")
        if last.get("summary_metrics"):
            return last
        time.sleep(3.0)
    return last


def _fmt(value) -> str:
    if value is None:
        return "-"
    if isinstance(value, (int, float)):
        return f"{value:,.4f}".rstrip("0").rstrip(".")
    return str(value)


def _render_markdown(rows, symbols) -> str:
    by_variant: dict[str, dict[str, dict]] = {}
    for row in rows:
        by_variant.setdefault(row["variant"], {})[row["symbol"]] = row

    lines = [
        "# Delphi II ablation",
        "",
        "One row = one axis changed relative to `abl_fixed`. Read `trades` first:",
        "below ~50 trades the return column is noise. Compare `abl_random_entry`",
        "against `abl_fixed` before believing any of the other rows.",
        "",
        "| variant | " + " | ".join(f"{s.split('/')[0]} ret / dd / n" for s in symbols) + " |",
        "|---|" + "---|" * len(symbols),
    ]
    for vid, per_symbol in by_variant.items():
        cells = []
        for sym in symbols:
            r = per_symbol.get(sym)
            if not r:
                cells.append("-")
                continue
            cells.append(
                f"{_fmt(r.get('total_return'))} / {_fmt(r.get('max_drawdown'))} / {_fmt(r.get('trades'))}"
            )
        lines.append(f"| `{vid}` | " + " | ".join(cells) + " |")

    lines += [
        "",
        "## Full metrics",
        "",
        "| variant | symbol | return | max dd | sharpe | trades | win rate | fees | funding |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        lines.append(
            "| `{v}` | {s} | {r} | {dd} | {sh} | {n} | {wr} | {fee} | {fund} |".format(
                v=row["variant"],
                s=row["symbol"],
                r=_fmt(row.get("total_return")),
                dd=_fmt(row.get("max_drawdown")),
                sh=_fmt(row.get("sharpe")),
                n=_fmt(row.get("trades")),
                wr=_fmt(row.get("win_rate")),
                fee=_fmt(row.get("total_fees")),
                fund=_fmt(row.get("total_funding")),
            )
        )

    lines += [
        "",
        "## How to read this",
        "",
        "1. `abl_random_entry` vs `abl_fixed`: if the real entry is not clearly",
        "   ahead, the S/R + fractal engine is not adding information.",
        "2. Any `abl_no_*` row within noise of `abl_fixed`: that filter is",
        "   decoration -- delete it rather than tuning it.",
        "3. `abl_dayroll_off` / `abl_stop_clamp` / `abl_cooldown_off` /",
        "   `abl_impulse_v50` / `abl_risk_live`: how much of v5.0's published",
        "   number came from a bug rather than from the design.",
        "4. `abl_v6_voltarget` vs `abl_fixed`: the refactor should keep most of",
        "   the return while shrinking the spread across symbols. If it does",
        "   not, the corridor scaling was load-bearing and that is worth knowing",
        "   before deleting it.",
        "",
    ]
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", default=None, help="default: $QUANT_API_BASE_URL or http://127.0.0.1:8000")
    parser.add_argument("--api-key", default=None, help="default: $QP_ADMIN_API_KEY")
    parser.add_argument("--symbols", default=None, help="comma separated, default: ETH, SOL, BTC")
    parser.add_argument("--variants", default=None, help="comma separated subset of variant ids")
    parser.add_argument("--out-dir", default=str(HERE / "out"))
    parser.add_argument("--initial-usdt", type=float, default=10000.0)
    parser.add_argument("--limit", type=int, default=0, help="debug: only the first N variants and symbols")
    parser.add_argument("--force", action="store_true", help="re-launch even if a completed run exists")
    parser.add_argument("--dry-run", action="store_true", help="write the plan, make no API calls")
    return run(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
