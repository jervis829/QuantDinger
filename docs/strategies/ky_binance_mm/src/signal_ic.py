"""
Signal quality check for the imbalance / OFI alpha used by the strategy.

For every 1m symbol in the shared DATA_DIR:
  signal  = EMA of signed taker flow  (buy volume - sell volume) / total volume
  label   = forward return over H bars (mid-to-mid), in bp
Reports IC (Pearson & Spearman), quantile monotonicity and the t-stat.

The article's alpha only works if this signal has a stable, non-trivial
relationship with forward returns *out of sample*.
"""
from __future__ import annotations
import json
from pathlib import Path
import numpy as np
import pandas as pd
from .data import DATA_DIR, list_symbols, read_stored_csv


def signal_and_labels(df: pd.DataFrame, smooth: int = 3, horizon: int = 1):
    tb = df["taker_base"].to_numpy(dtype=float)
    tv = df["volume"].to_numpy(dtype=float)
    sell = np.maximum(tv - tb, 0.0)
    tot = np.maximum(tb + sell, 1e-12)
    signed = np.clip((2.0 * tb / tot) - 1.0, -1.0, 1.0)
    sig = pd.Series(signed).ewm(span=smooth, adjust=False).mean().to_numpy()
    mid = (df["high"].to_numpy(dtype=float) + df["low"].to_numpy(dtype=float)) / 2.0
    fwd = np.full(len(df), np.nan)
    fwd[:-horizon] = (mid[horizon:] - mid[:-horizon]) / mid[:-horizon] * 10000.0
    return sig, fwd


def ic_stats(x, y):
    m = np.isfinite(x) & np.isfinite(y)
    x, y = x[m], y[m]
    if len(x) < 100:
        return None
    pear = float(np.corrcoef(x, y)[0, 1])
    spear = float(pd.Series(x).rank().corr(pd.Series(y).rank()))
    t = pear * np.sqrt(max(len(x) - 2, 1)) / max(np.sqrt(1 - pear ** 2), 1e-9)
    # quantile monotonicity (5 buckets)
    q = pd.qcut(pd.Series(x), 5, labels=False, duplicates="drop")
    s = pd.Series(y).groupby(q).mean()
    mono = bool(np.all(np.diff(s.to_numpy()) >= 0))
    return {"n": int(len(x)), "ic_pearson": pear, "ic_spearman": spear, "t_stat": float(t),
            "quantile_means": [float(v) for v in s.to_numpy()], "monotonic": mono}


def main():
    rows = []
    for sym in list_symbols("1m"):
        p = DATA_DIR / f"{sym}_1m.csv"
        if not p.exists():
            continue
        df = read_stored_csv(p)
        if "taker_base" not in df.columns or len(df) < 5000:
            continue
        for horizon in (1, 5, 15):
            sig, fwd = signal_and_labels(df, smooth=3, horizon=horizon)
            st = ic_stats(sig, fwd)
            if st:
                st.update({"symbol": sym, "horizon_bars": horizon})
                rows.append(st)
                print(f"{sym:10s} H={horizon:2d} bars  IC={st['ic_pearson']:+.4f} "
                      f"t={st['t_stat']:+6.2f} spear={st['ic_spearman']:+.4f} "
                      f"mono={st['monotonic']} qmeans={[round(v,2) for v in st['quantile_means']]}")
    if rows:
        summary = {
            "mean_ic_1bar": float(np.mean([r["ic_pearson"] for r in rows if r["horizon_bars"] == 1])),
            "mean_ic_5bar": float(np.mean([r["ic_pearson"] for r in rows if r["horizon_bars"] == 5])),
            "mean_ic_15bar": float(np.mean([r["ic_pearson"] for r in rows if r["horizon_bars"] == 15])),
            "frac_monotonic_1bar": float(np.mean([r["monotonic"] for r in rows if r["horizon_bars"] == 1])),
            "frac_positive_ic_1bar": float(np.mean([r["ic_pearson"] > 0 for r in rows if r["horizon_bars"] == 1])),
        }
        print(json.dumps(summary, indent=2))
        Path("reports").mkdir(exist_ok=True)
        Path("reports/signal_ic.json").write_text(json.dumps({"summary": summary, "rows": rows}, indent=2))


if __name__ == "__main__":
    main()
