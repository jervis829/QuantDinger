"""Multi-symbol / multi-year validation of the KY88 market-making model.

Uses every kline file found in the shared DATA_DIR (docs/strategies/delphi/data),
runs the same config across symbols with a train/valid/test split per symbol,
and reports aggregate stability. This is still an OHLCV-proxy simulation.
"""
from __future__ import annotations
import json
from dataclasses import replace
from pathlib import Path
import numpy as np
import pandas as pd
from .data import DATA_DIR, list_symbols, read_stored_csv
from .ky_mm_strategy import MMConfig, simulate_market_making


def metrics_for(df: pd.DataFrame, cfg: MMConfig, cash: float = 10000.0) -> dict:
    res = simulate_market_making(df, cfg, initial_cash=cash)
    return res["metrics"]


def run(cfg: MMConfig, interval: str = "1h", symbols=None, min_bars: int = 2000, stress: bool = True):
    symbols = symbols or list_symbols(interval)
    rows = []
    for sym in symbols:
        path = DATA_DIR / f"{sym}_{interval}.csv"
        if not path.exists():
            continue
        df = read_stored_csv(path)
        if len(df) < min_bars:
            continue
        n = len(df)
        train, valid, test = df.iloc[: int(n * .6)], df.iloc[int(n * .6): int(n * .8)], df.iloc[int(n * .8):]
        m_train = metrics_for(train.reset_index(drop=True), cfg)
        m_valid = metrics_for(valid.reset_index(drop=True), cfg)
        m_test = metrics_for(test.reset_index(drop=True), cfg)
        row = {"symbol": sym, "bars": n, "start": str(df["timestamp"].iloc[0]), "end": str(df["timestamp"].iloc[-1]),
               "train": m_train, "valid": m_valid, "test": m_test}
        if stress:
            scfg = replace(cfg, fee_bp=cfg.fee_bp + 2.0, adverse_bp=cfg.adverse_bp + 2.0)
            row["stress_test"] = metrics_for(test.reset_index(drop=True), scfg)
        rows.append(row)
        print(f"{sym:12s} test ann={m_test['annualized_return']*100:9.1f}% dd={m_test['max_drawdown']*100:6.2f}% "
              f"trades={m_test['trades']:6d} sharpe={m_test['sharpe']:7.2f}"
              + (f" | stress ann={row['stress_test']['annualized_return']*100:9.1f}% dd={row['stress_test']['max_drawdown']*100:6.2f}%" if stress else ""))
    return rows


def summarize(rows: list) -> dict:
    ann = np.array([r["test"]["annualized_return"] for r in rows])
    dd = np.array([r["test"]["max_drawdown"] for r in rows])
    sh = np.array([r["test"]["sharpe"] for r in rows])
    ann_v = np.array([r["valid"]["annualized_return"] for r in rows])
    out = {
        "n_symbols": len(rows),
        "test_ann_mean": float(ann.mean()), "test_ann_median": float(np.median(ann)),
        "test_ann_min": float(ann.min()), "test_ann_max": float(ann.max()),
        "test_ann_positive_frac": float((ann > 0).mean()),
        "test_ann_gt_100pct_frac": float((ann > 1.0).mean()),
        "valid_ann_mean": float(ann_v.mean()), "valid_ann_median": float(np.median(ann_v)),
        "test_dd_mean": float(dd.mean()), "test_dd_max": float(dd.max()),
        "test_dd_under_30pct_frac": float((dd < 0.30).mean()),
        "test_sharpe_mean": float(sh.mean()), "test_sharpe_median": float(np.median(sh)),
    }
    if "stress_test" in rows[0]:
        sann = np.array([r["stress_test"]["annualized_return"] for r in rows])
        sdd = np.array([r["stress_test"]["max_drawdown"] for r in rows])
        out.update({
            "stress_ann_mean": float(sann.mean()), "stress_ann_median": float(np.median(sann)),
            "stress_ann_positive_frac": float((sann > 0).mean()),
            "stress_dd_max": float(sdd.max()), "stress_dd_under_30pct_frac": float((sdd < 0.30).mean()),
        })
    return out


if __name__ == "__main__":
    cfg = MMConfig(beta1=0.0, kappa=4.0, k=0.35, fee_bp=1.0, adverse_bp=3.0, epsilon=0.4,
                   order_qty=0.02, q_cap=2.0, q_star=0.0)
    rows = run(cfg, interval="1h")
    summary = summarize(rows)
    print(json.dumps(summary, indent=2))
    Path("reports").mkdir(exist_ok=True)
    Path("reports/validation_multisymbol_1h.json").write_text(
        json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=2, default=str))
