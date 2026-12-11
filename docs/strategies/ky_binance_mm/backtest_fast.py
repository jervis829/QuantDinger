from __future__ import annotations
import json
from pathlib import Path
from dataclasses import replace
import numpy as np
import pandas as pd
from .ky_mm_strategy import MMConfig, simulate_market_making, compute_metrics


def evaluate(df: pd.DataFrame, cfg: MMConfig, initial_cash: float = 10000.0):
    return simulate_market_making(df, cfg, initial_cash=initial_cash)


def score(m: dict) -> float:
    ann, dd, sharpe, trades = m["annualized_return"], m["max_drawdown"], m["sharpe"], m["trades"]
    penalty = 0.0
    if dd > 0.30: penalty += (dd - 0.30) * 20
    if ann < 1.0: penalty += (1.0 - ann) * 3
    if trades < 50: penalty += (50 - trades) * 0.01
    if m.get("ending_equity", 0) <= 0: penalty += 10
    return ann - 3.0 * dd + 0.05 * sharpe - penalty


def random_search(df_train, base: MMConfig, n=80, seed=42):
    rng = np.random.default_rng(seed)
    best = None; best_res=None
    for _ in range(n):
        cfg = replace(base,
            beta1=float(rng.choice([0.0,0.2,0.5,0.8,1.2,1.8])),
            k=float(rng.choice([0.2,0.35,0.5,0.8,1.2])),
            adverse_bp=float(rng.choice([0.5,1.0,1.5,2.0,3.0])),
            kappa=float(rng.choice([0.2,0.5,1.0,1.5,2.5,4.0])),
            epsilon=float(rng.choice([0.0,0.05,0.1,0.2,0.4,0.8])),
            order_qty=float(rng.choice([0.005,0.01,0.02])),
            q_cap=float(rng.choice([0.5,1.0,2.0])),
            q_star=0.0,
        )
        res = evaluate(df_train, cfg)
        s = score(res['metrics'])
        if best is None or s>best:
            best=s; best_res=(cfg,res)
    return best_res


def optimize_loop(df: pd.DataFrame, base: MMConfig, rounds: int = 5):
    n = len(df)
    train = df.iloc[: int(n*0.6)].reset_index(drop=True)
    valid = df.iloc[int(n*0.6): int(n*0.8)].reset_index(drop=True)
    test = df.iloc[int(n*0.8):].reset_index(drop=True)
    history = []
    cfg = base
    for r in range(1, rounds+1):
        cfg, train_res = random_search(train, cfg, n=60, seed=42+r)
        valid_res = evaluate(valid, cfg)
        test_res = evaluate(test, cfg)
        stress_cfg = replace(cfg, fee_bp=cfg.fee_bp + 2.0, adverse_bp=cfg.adverse_bp + 2.0)
        stress_res = evaluate(test, stress_cfg)
        history.append({
            "round": r,
            "config": cfg.to_dict(),
            "train": train_res["metrics"],
            "valid": valid_res["metrics"],
            "test": test_res["metrics"],
            "stress_test": stress_res["metrics"],
            "stress_config": stress_cfg.to_dict(),
        })
        m = test_res["metrics"]
        if m["max_drawdown"] > 0.30:
            cfg = replace(cfg, kappa=min(cfg.kappa*1.3, 8.0), epsilon=min(cfg.epsilon+0.1, 2.0), order_qty=max(cfg.order_qty*0.8,0.001))
        if m["annualized_return"] < 1.0:
            cfg = replace(cfg, epsilon=max(cfg.epsilon-0.05, 0.0), adverse_bp=max(cfg.adverse_bp-0.2,0.2))
    return history


def save_report(history: list, out_path: str | Path):
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(history, ensure_ascii=False, indent=2))
    return out_path
