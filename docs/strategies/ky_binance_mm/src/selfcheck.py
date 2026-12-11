"""
Simulator self-check.

The paper's quoting rule maximises  F(d) = A0*exp(-k*d) * z * [d + alpha - f - L - kappa*(...)]
so on a driftless price process with exponential arrivals the strategy must be
profitable (edge per fill = 1/k - kappa*(x+z/2) > 0).

This script checks that the simulator reproduces that behaviour on synthetic
data, and then measures how directional drift changes the result. It isolates
"simulator bug" from "real adverse selection".
"""
from __future__ import annotations
import json
import numpy as np
import pandas as pd
from .ky_mm_strategy import MMConfig, simulate_market_making


def synth(n=40000, drift_bp_per_bar=0.0, vol_bp_per_bar=8.0, seed=7):
    rng = np.random.default_rng(seed)
    ret = rng.normal(drift_bp_per_bar, vol_bp_per_bar, n) / 10000.0
    price = 100.0 * np.exp(np.cumsum(ret))
    o = np.concatenate([[100.0], price[:-1]])
    c = price
    h = np.maximum(o, c) * (1 + np.abs(rng.normal(0, vol_bp_per_bar / 10000 / 2, n)))
    l = np.minimum(o, c) * (1 - np.abs(rng.normal(0, vol_bp_per_bar / 10000 / 2, n)))
    v = np.abs(rng.normal(1000, 300, n))
    return pd.DataFrame({"timestamp": pd.date_range("2024-01-01", periods=n, freq="1h", tz="UTC"),
                         "open": o, "high": h, "low": l, "close": c, "volume": v})


def run():
    cfg_kwargs = dict(beta1=0.0, kappa=1.0, k=0.35, fee_bp=1.0, adverse_bp=1.0,
                       epsilon=0.0, order_notional_pct=0.02, q_cap_notional_pct=0.2,
                       max_inventory_notional_pct=0.5)
    rows = []
    for drift in (0.0, 1.0, 3.0, 8.0):
        df = synth(drift_bp_per_bar=drift)
        for model in ("touch", "exponential"):
            cfg = MMConfig(fill_model=model, **cfg_kwargs)
            m = simulate_market_making(df, cfg)["metrics"]
            rows.append({"drift_bp_per_bar": drift, "fill_model": model,
                         "annualized_return": m["annualized_return"],
                         "max_drawdown": m["max_drawdown"], "sharpe": m["sharpe"],
                         "trades": m["trades"], "ending_equity": m["ending_equity"]})
            print(f"drift={drift:4.1f}bp/bar {model:12s} ann={m['annualized_return']*100:9.2f}% "
                  f"dd={m['max_drawdown']*100:6.2f}% trades={m['trades']:7d} end={m['ending_equity']:.0f}")
    from pathlib import Path
    Path("reports").mkdir(exist_ok=True)
    Path("reports/simulator_selfcheck.json").write_text(json.dumps(rows, indent=2))
    return rows


if __name__ == "__main__":
    run()
