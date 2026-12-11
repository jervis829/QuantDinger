"""
Calibrated configuration test.

Instead of a blind random search, the alpha parameters are calibrated from the
measured relationship between the imbalance signal and the forward return
(see src/signal_ic.py:  IC ~ +0.125 over 1 bar, top/bottom quintile spread
~ +/-1.6 bp).  Then the strategy is evaluated with a strict
train -> valid -> test protocol on every symbol in the shared DATA_DIR.

Fills are simulated with the paper's own arrival model (exponential), so the
numbers are comparable with what the theory assumes.
"""
from __future__ import annotations
import argparse
import json
from dataclasses import replace
from pathlib import Path
import numpy as np
import pandas as pd
from .data import DATA_DIR, list_symbols, read_stored_csv
from .ky_mm_strategy import MMConfig, simulate_market_making


def split(df):
    n = len(df)
    return (df.iloc[: int(n * .6)].reset_index(drop=True),
            df.iloc[int(n * .6): int(n * .8)].reset_index(drop=True),
            df.iloc[int(n * .8):].reset_index(drop=True))


def calib_alpha(df: pd.DataFrame, horizon: int = 1, smooth: int = 3):
    """Regress forward return (bp) on the imbalance signal -> (beta1, alpha_max)."""
    tb = df["taker_base"].to_numpy(dtype=float)
    tv = df["volume"].to_numpy(dtype=float)
    sell = np.maximum(tv - tb, 0.0)
    tot = np.maximum(tb + sell, 1e-12)
    signed = np.clip((2.0 * tb / tot) - 1.0, -1.0, 1.0)
    sig = pd.Series(signed).ewm(span=smooth, adjust=False).mean().to_numpy()
    mid = (df["high"].to_numpy(dtype=float) + df["low"].to_numpy(dtype=float)) / 2.0
    fwd = np.full(len(df), np.nan)
    fwd[:-horizon] = (mid[horizon:] - mid[:-horizon]) / mid[:-horizon] * 10000.0
    m = np.isfinite(sig) & np.isfinite(fwd)
    x, y = sig[m], fwd[m]
    beta = float(np.polyfit(x, y, 1)[0])
    # clip at the 95th percentile of the predicted move
    pred = beta * x
    alpha_max = float(np.percentile(np.abs(pred), 95))
    return beta, alpha_max, float(np.corrcoef(x, y)[0, 1])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--interval", default="1m")
    ap.add_argument("--fee-bp", type=float, default=1.0)
    ap.add_argument("--fill-model", default="exponential")
    ap.add_argument("--out", default="reports/calibrated_test.json")
    args = ap.parse_args()

    syms = [s for s in list_symbols(args.interval)
            if (DATA_DIR / f"{s}_{args.interval}.csv").exists()]
    rows = []
    for sym in syms:
        df = read_stored_csv(DATA_DIR / f"{sym}_{args.interval}.csv")
        if "taker_base" not in df.columns or len(df) < 5000:
            continue
        tr, va, te = split(df)
        beta1, amax, ic = calib_alpha(tr)
        cfg = MMConfig(beta1=round(beta1, 3), alpha_max=round(max(amax, 0.5), 3),
                       kappa=1.0, k=0.35, fee_bp=args.fee_bp, adverse_bp=1.0, epsilon=0.1,
                       order_notional_pct=0.02, q_cap_notional_pct=0.2, max_inventory_notional_pct=0.4,
                       signal="taker", imb_smooth=3, fill_model=args.fill_model)
        mv = simulate_market_making(va, cfg)["metrics"]
        mt = simulate_market_making(te, cfg)["metrics"]
        scfg = replace(cfg, fee_bp=cfg.fee_bp + 2.0, adverse_bp=cfg.adverse_bp + 2.0)
        ms = simulate_market_making(te, scfg)["metrics"]
        rows.append({"symbol": sym, "beta1": cfg.beta1, "alpha_max": cfg.alpha_max, "train_ic": ic,
                     "valid": mv, "test": mt, "stress_test": ms})
        print(f"{sym:10s} beta1={cfg.beta1:+.3f} amax={cfg.alpha_max:.2f} IC={ic:+.4f} | "
              f"valid ann={mv['annualized_return']*100:8.2f}% | "
              f"test ann={mt['annualized_return']*100:8.2f}% dd={mt['max_drawdown']*100:6.2f}% "
              f"n={mt['trades']:5d} | stress ann={ms['annualized_return']*100:8.2f}%")

    if rows:
        def agg(k, f):
            return float(np.mean([r[k][f] for r in rows]))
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
            "valid_ann_mean": agg("valid", "annualized_return"),
            "valid_ann_positive_frac": float(np.mean([r["valid"]["annualized_return"] > 0 for r in rows])),
            "stress_ann_mean": agg("stress_test", "annualized_return"),
            "stress_ann_positive_frac": float(np.mean([r["stress_test"]["annualized_return"] > 0 for r in rows])),
        }
        print(json.dumps(summary, indent=2))
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps({"summary": summary, "rows": rows},
                                             ensure_ascii=False, indent=2, default=str))
        print(f"report -> {args.out}")


if __name__ == "__main__":
    main()
