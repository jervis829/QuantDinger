"""
Multi-symbol walk-forward validation of the KY88 market-making model.

Protocol
--------
For every symbol in the shared DATA_DIR:
    train  = first 60%   (parameter search pool)
    valid  = next 20%    (accept / reject + loop feedback)
    test   = last 20%    (reporting only, never used to pick parameters)

Parameters are searched on pooled train slices, then the selected config is
scored per symbol on valid and test, plus a stress config (fees +2bp,
adverse selection +2bp).

Still an OHLCV proxy simulation (no L2 book, no queue position, no partial
fills, no latency) -> optimistic for market making.
"""
from __future__ import annotations
import argparse
import json
import os
from dataclasses import replace
from multiprocessing import Pool
from pathlib import Path
import numpy as np
import pandas as pd
from .data import DATA_DIR, list_symbols, read_stored_csv
from .ky_mm_strategy import MMConfig
from .backtest_fast import evaluate, score

_CACHE: dict = {}


def _init_worker(interval: str, min_bars: int):
    global _CACHE
    _CACHE = {}
    for sym in list_symbols(interval):
        p = DATA_DIR / f"{sym}_{interval}.csv"
        if not p.exists():
            continue
        df = read_stored_csv(p)
        if len(df) >= min_bars:
            _CACHE[sym] = df


def _split(df):
    n = len(df)
    return (df.iloc[: int(n * .6)].reset_index(drop=True),
            df.iloc[int(n * .6): int(n * .8)].reset_index(drop=True),
            df.iloc[int(n * .8):].reset_index(drop=True))


def _eval_cfg_on(cfg_dict, split_name, symbols, subsample=None):
    cfg = MMConfig(**cfg_dict)
    out = {}
    for sym in symbols:
        df = _CACHE[sym]
        part = {"train": 0, "valid": 1, "test": 2}[split_name]
        sub = _split(df)[part]
        if subsample and len(sub) > subsample:
            sub = sub.iloc[-subsample:].reset_index(drop=True)
        out[sym] = evaluate(sub, cfg)["metrics"]
    return out


def _worker(job):
    cfg_dict, split_name, symbols, subsample = job
    try:
        return cfg_dict, _eval_cfg_on(cfg_dict, split_name, symbols, subsample)
    except Exception as exc:  # pragma: no cover
        return cfg_dict, {"error": repr(exc)}


def _agg_score(res_by_sym):
    ann = np.mean([m["annualized_return"] for m in res_by_sym.values()])
    dd = np.max([m["max_drawdown"] for m in res_by_sym.values()])
    sh = np.mean([m["sharpe"] for m in res_by_sym.values()])
    tr = np.sum([m["trades"] for m in res_by_sym.values()])
    return score({"annualized_return": float(ann), "max_drawdown": float(dd),
                  "sharpe": float(sh), "trades": int(tr), "ending_equity": 10000})


def search_params(pool, symbols, base: MMConfig, rounds: int, n_cand: int, subsample: int, seed0: int):
    history = []
    cfg = base
    for r in range(1, rounds + 1):
        rng = np.random.default_rng(seed0 + r)
        cands = []
        for _ in range(n_cand):
            cands.append(replace(
                cfg,
                beta1=float(rng.choice([0.0, 0.2, 0.5, 0.8, 1.2, 1.8])),
                k=float(rng.choice([0.2, 0.35, 0.5, 0.8, 1.2])),
                adverse_bp=float(rng.choice([0.5, 1.0, 1.5, 2.0, 3.0])),
                kappa=float(rng.choice([0.2, 0.5, 1.0, 1.5, 2.5, 4.0])),
                epsilon=float(rng.choice([0.0, 0.05, 0.1, 0.2, 0.4, 0.8])),
                order_notional_pct=float(rng.choice([0.005, 0.01, 0.02, 0.05])),
                q_cap_notional_pct=float(rng.choice([0.05, 0.10, 0.20, 0.40])),
                max_inventory_notional_pct=float(rng.choice([0.10, 0.20, 0.40, 0.80])),
                q_star_notional_pct=float(rng.choice([0.0, 0.05, 0.10])),
            ))
        jobs = [(c.to_dict(), "train", symbols, subsample) for c in cands]
        best_s, best_c, best_res = None, None, None
        for cfg_dict, res in pool.imap_unordered(_worker, jobs):
            if "error" in res:
                continue
            s = _agg_score(res)
            if best_s is None or s > best_s:
                best_s, best_c, best_res = s, cfg_dict, res
        cfg = MMConfig(**best_c)
        history.append({"round": r, "config": best_c, "train_score": best_s,
                        "train_metrics": {k: {kk: vv for kk, vv in v.items() if kk != "config"}
                                          for k, v in best_res.items()}})
        print(f"  round {r}: score={best_s:.4f} train_ann_mean="
              f"{np.mean([m['annualized_return'] for m in best_res.values()])*100:.2f}%")
    return history, cfg


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--interval", default="1h")
    ap.add_argument("--fee-bp", type=float, default=1.0)
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--candidates", type=int, default=48)
    ap.add_argument("--subsample", type=int, default=8000, help="train bars used per candidate")
    ap.add_argument("--search-symbols", type=int, default=8, help="symbols used in the search pool")
    ap.add_argument("--fill-model", default="exponential",
                    choices=["exponential", "queue", "touch"])
    ap.add_argument("--out", default="reports/walkforward_multisymbol.json")
    args = ap.parse_args()

    interval = args.interval
    min_bars = 2000
    # populate the parent cache too (Pool workers get their own copy)
    _init_worker(interval, min_bars)
    all_syms = sorted(_CACHE.keys())
    pool = Pool(processes=max(1, (os.cpu_count() or 4) - 1),
                initializer=_init_worker, initargs=(interval, min_bars))
    try:
        if not all_syms:
            raise SystemExit("no symbol data found in DATA_DIR")
        # spread the search symbols across the alphabetical list for coverage
        step = max(1, len(all_syms) // args.search_symbols)
        search_syms = all_syms[::step][: args.search_symbols]

        base = MMConfig(fee_bp=args.fee_bp, fill_model=args.fill_model)
        history, cfg = search_params(pool, search_syms, base, args.rounds,
                                     args.candidates, args.subsample, seed0=42)

        rows = []
        for sym in all_syms:
            df = _CACHE[sym]
            _, valid, test = _split(df)
            mv = evaluate(valid, cfg)["metrics"]
            mt = evaluate(test, cfg)["metrics"]
            scfg = replace(cfg, fee_bp=cfg.fee_bp + 2.0, adverse_bp=cfg.adverse_bp + 2.0)
            ms = evaluate(test, scfg)["metrics"]
            rows.append({"symbol": sym, "bars": len(df), "valid": mv, "test": mt, "stress_test": ms})
            print(f"{sym:12s} valid ann={mv['annualized_return']*100:8.2f}% | "
                  f"test ann={mt['annualized_return']*100:8.2f}% dd={mt['max_drawdown']*100:6.2f}% "
                  f"sh={mt['sharpe']:6.2f} n={mt['trades']:6d} | stress ann={ms['annualized_return']*100:8.2f}% "
                  f"dd={ms['max_drawdown']*100:6.2f}%")

        def agg(key, field):
            return float(np.mean([r[key][field] for r in rows]))

        summary = {
            "n_symbols": len(rows),
            "interval": interval,
            "fill_model": args.fill_model,
            "test_ann_mean": agg("test", "annualized_return"),
            "test_ann_median": float(np.median([r["test"]["annualized_return"] for r in rows])),
            "test_ann_min": float(np.min([r["test"]["annualized_return"] for r in rows])),
            "test_ann_max": float(np.max([r["test"]["annualized_return"] for r in rows])),
            "test_ann_positive_frac": float(np.mean([r["test"]["annualized_return"] > 0 for r in rows])),
            "test_ann_gt_100pct_frac": float(np.mean([r["test"]["annualized_return"] > 1.0 for r in rows])),
            "test_dd_max": float(np.max([r["test"]["max_drawdown"] for r in rows])),
            "test_dd_under_30pct_frac": float(np.mean([r["test"]["max_drawdown"] < 0.30 for r in rows])),
            "test_sharpe_mean": agg("test", "sharpe"),
            "valid_ann_mean": agg("valid", "annualized_return"),
            "valid_ann_positive_frac": float(np.mean([r["valid"]["annualized_return"] > 0 for r in rows])),
            "stress_ann_mean": agg("stress_test", "annualized_return"),
            "stress_ann_positive_frac": float(np.mean([r["stress_test"]["annualized_return"] > 0 for r in rows])),
            "stress_dd_max": float(np.max([r["stress_test"]["max_drawdown"] for r in rows])),
        }
        print(json.dumps(summary, indent=2))
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(
            {"summary": summary, "config": cfg.to_dict(), "history": history, "rows": rows},
            ensure_ascii=False, indent=2, default=str))
        print(f"report -> {args.out}")
    finally:
        pool.close()
        pool.join()


if __name__ == "__main__":
    main()
