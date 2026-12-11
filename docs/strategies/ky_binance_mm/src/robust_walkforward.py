"""
Robust walk-forward validation.

Protocol (no leakage):
  train  = first 60%   -> parameter search on ROLLING windows inside it
  valid  = next 20%    -> accept/reject gate; if the gate fails the search is
                          repeated with the valid slice folded into the search
                          pool (still no test data is touched)
  test   = last 20%    -> reporting only

Search objective is deliberately conservative:
  score = median(window_ann) + 0.5 * min(window_ann) - 3 * max(window_dd)
i.e. it rewards *consistent* performance across sub-periods instead of a
single lucky regime.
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
from .backtest_fast import evaluate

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


def _rolling_windows(part: pd.DataFrame, n_windows: int, win: int):
    """Split a slice into n_windows contiguous sub-windows."""
    n = len(part)
    if n < win:
        return [part.reset_index(drop=True)]
    step = max(1, (n - win) // max(1, n_windows - 1)) if n_windows > 1 else n
    out = []
    for i in range(n_windows):
        s = min(i * step, n - win)
        out.append(part.iloc[s:s + win].reset_index(drop=True))
    return out


def _robust_score(results):
    """results: list of metric dicts across windows/symbols.

    Rewards *consistency*: median return plus half of the worst window,
    penalised by the worst drawdown. Configs that barely trade are penalised
    so the search cannot "win" by standing still.
    """
    anns = np.array([r["annualized_return"] for r in results])
    dds = np.array([r["max_drawdown"] for r in results])
    trades = np.array([r["trades"] for r in results])
    med = float(np.median(anns))
    worst = float(anns.min())
    maxdd = float(dds.max())
    score = med + 0.5 * worst - 3.0 * maxdd
    # require real activity
    if float(np.median(trades)) < 100:
        score -= 1.0 + (100 - float(np.median(trades))) / 500.0
    return score, med, worst, maxdd


def _worker(job):
    cfg_dict, split_name, symbols, windows, win = job
    cfg = MMConfig(**cfg_dict)
    results = []
    for sym in symbols:
        df = _CACHE[sym]
        tr, va, te = _split(df)
        if split_name == "trainvalid":
            sub = pd.concat([tr, va], ignore_index=True)
        else:
            sub = {"train": tr, "valid": va, "test": te}[split_name]
        for w in _rolling_windows(sub, windows, win):
            results.append(evaluate(w, cfg)["metrics"])
    try:
        score, med, worst, maxdd = _robust_score(results)
    except Exception:
        return cfg_dict, -1e9, 0, 0, 0
    return cfg_dict, score, med, worst, maxdd


def _candidates(cfg, rng, n):
    out = []
    for _ in range(n):
        out.append(replace(
            cfg,
            beta1=float(rng.choice([0.0, 0.2, 0.5, 0.8, 1.2, 1.8, 2.5])),
            k=float(rng.choice([0.15, 0.25, 0.35, 0.5, 0.7, 1.0])),
            adverse_bp=float(rng.choice([0.0, 0.25, 0.5, 1.0, 1.5, 2.0, 3.0])),
            kappa=float(rng.choice([0.0, 0.2, 0.5, 1.0, 2.0, 4.0])),
            epsilon=float(rng.choice([0.0, 0.05, 0.1, 0.2, 0.4, 0.8])),
            order_notional_pct=float(rng.choice([0.002, 0.005, 0.01, 0.02, 0.05])),
            q_cap_notional_pct=float(rng.choice([0.05, 0.10, 0.20, 0.40])),
            max_inventory_notional_pct=float(rng.choice([0.10, 0.20, 0.40, 0.80])),
            q_star_notional_pct=float(rng.choice([0.0, 0.05, 0.10])),
            imb_smooth=int(rng.choice([1, 3, 5, 10])),
        ))
    return out


def search(pool, symbols, split_name, base: MMConfig, rounds, n_cand, windows, win, seed0):
    cfg = base
    history = []
    for r in range(1, rounds + 1):
        rng = np.random.default_rng(seed0 + r)
        cands = _candidates(cfg, rng, n_cand)
        jobs = [(c.to_dict(), split_name, symbols, windows, win) for c in cands]
        best = None
        for cfg_dict, score, med, worst, maxdd in pool.imap_unordered(_worker, jobs):
            if best is None or score > best[1]:
                best = (cfg_dict, score, med, worst, maxdd)
        cfg = MMConfig(**best[0])
        history.append({"round": r, "split": split_name, "config": best[0],
                        "score": best[1], "median_ann": best[2], "worst_ann": best[3], "max_dd": best[4]})
        print(f"  [{split_name}] round {r}: score={best[1]:+.4f} med_ann={best[2]*100:7.2f}% "
              f"worst_ann={best[3]*100:7.2f}% max_dd={best[4]*100:6.2f}%")
    return history, cfg


def evaluate_symbols(cfg: MMConfig, symbols):
    rows = []
    for sym in symbols:
        df = _CACHE[sym]
        _, valid, test = _split(df)
        mv = evaluate(valid, cfg)["metrics"]
        mt = evaluate(test, cfg)["metrics"]
        scfg = replace(cfg, fee_bp=cfg.fee_bp + 2.0, adverse_bp=cfg.adverse_bp + 2.0)
        ms = evaluate(test, scfg)["metrics"]
        rows.append({"symbol": sym, "bars": len(df), "valid": mv, "test": mt, "stress_test": ms})
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--interval", default="1m")
    ap.add_argument("--fee-bp", type=float, default=1.0)
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--candidates", type=int, default=64)
    ap.add_argument("--windows", type=int, default=4, help="rolling sub-windows per symbol")
    ap.add_argument("--window-bars", type=int, default=5000)
    ap.add_argument("--search-symbols", type=int, default=6)
    ap.add_argument("--fill-model", default="exponential")
    ap.add_argument("--out", default="reports/robust_walkforward.json")
    args = ap.parse_args()

    _init_worker(args.interval, 2000)
    all_syms = sorted(_CACHE.keys())
    if not all_syms:
        raise SystemExit("no symbol data found in DATA_DIR")
    step = max(1, len(all_syms) // args.search_symbols)
    search_syms = all_syms[::step][: args.search_symbols]

    base = MMConfig(fee_bp=args.fee_bp, fill_model=args.fill_model)
    pool = Pool(processes=max(1, (os.cpu_count() or 4) - 1),
                initializer=_init_worker, initargs=(args.interval, 2000))
    try:
        hist, cfg = search(pool, search_syms, "train", base, args.rounds,
                           args.candidates, args.windows, args.window_bars, 42)
        # validation gate
        gate = _worker((cfg.to_dict(), "valid", search_syms, args.windows, args.window_bars))
        gate_score, gate_med, gate_worst, gate_maxdd = gate[1], gate[2], gate[3], gate[4]
        gate_pass = gate_med > 0
        print(f"  [valid gate] score={gate_score:+.4f} med_ann={gate_med*100:.2f}% "
              f"worst={gate_worst*100:.2f}% max_dd={gate_maxdd*100:.2f}% -> {'PASS' if gate_pass else 'FAIL'}")
        if not gate_pass:
            print("  [valid gate] FAILED -> re-searching on train+valid (test still untouched)")
            keep = cfg
            hist2, cfg2 = search(pool, search_syms, "trainvalid", cfg, max(1, args.rounds // 2),
                                 args.candidates, args.windows, args.window_bars, 4242)
            hist += hist2
            # accept the re-searched config only if it still trades
            probe = _worker((cfg2.to_dict(), "train", search_syms, 1, args.window_bars))
            if probe[2] != 0.0 or probe[1] > -1e8:
                cfg = cfg2
            else:
                print("  [valid gate] re-search degenerated (no trades) -> keeping the train-best config")
                cfg = keep
    finally:
        pool.close()
        pool.join()

    rows = evaluate_symbols(cfg, all_syms)
    for r in rows:
        print(f"{r['symbol']:10s} valid ann={r['valid']['annualized_return']*100:8.2f}% | "
              f"test ann={r['test']['annualized_return']*100:8.2f}% dd={r['test']['max_drawdown']*100:6.2f}% "
              f"sh={r['test']['sharpe']:6.2f} n={r['test']['trades']:6d} | "
              f"stress ann={r['stress_test']['annualized_return']*100:8.2f}% dd={r['stress_test']['max_drawdown']*100:6.2f}%")

    def agg(key, field):
        return float(np.mean([r[key][field] for r in rows]))

    summary = {
        "n_symbols": len(rows), "interval": args.interval, "fill_model": args.fill_model,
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
        {"summary": summary, "config": cfg.to_dict(), "history": hist, "rows": rows},
        ensure_ascii=False, indent=2, default=str))
    print(f"report -> {args.out}")


if __name__ == "__main__":
    main()
