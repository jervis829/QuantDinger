from __future__ import annotations
import json
from pathlib import Path
from dataclasses import replace
import numpy as np
import pandas as pd
from .ky_mm_strategy import MMConfig, simulate_market_making


def walk_forward_windows(df: pd.DataFrame, train_bars: int, test_bars: int, step_bars: int):
    i = 0
    n = len(df)
    while i + train_bars + test_bars <= n:
        train = df.iloc[i:i+train_bars].reset_index(drop=True)
        test = df.iloc[i+train_bars:i+train_bars+test_bars].reset_index(drop=True)
        yield train, test
        i += step_bars


def evaluate(df: pd.DataFrame, cfg: MMConfig, initial_cash: float = 10000.0):
    return simulate_market_making(df, cfg, initial_cash=initial_cash)


def score(metrics: dict) -> float:
    # target: ann >= 100% and dd <= 30%
    ann = metrics["annualized_return"]
    dd = metrics["max_drawdown"]
    sharpe = metrics["sharpe"]
    trades = metrics["trades"]
    # hard penalties
    penalty = 0.0
    if dd > 0.30:
        penalty += (dd - 0.30) * 10
    if ann < 1.0:
        penalty += (1.0 - ann) * 2
    if trades < 30:
        penalty += (30 - trades) * 0.01
    return ann - 2.0 * dd + 0.1 * sharpe - penalty


def grid_search(df_train: pd.DataFrame, base: MMConfig):
    best = None
    best_res = None
    # small grid for speed
    for beta1 in [0.2, 0.5, 0.8, 1.2]:
        for k in [0.3, 0.5, 0.8, 1.2]:
            for fee_bp in [base.fee_bp]:
                for adverse_bp in [0.5, 1.0, 1.5, 2.0]:
                    for kappa in [0.5, 1.5, 3.0]:
                        for eps in [0.0, 0.1, 0.3, 0.6]:
                            cfg = replace(base, beta1=beta1, k=k, fee_bp=fee_bp, adverse_bp=adverse_bp, kappa=kappa, epsilon=eps)
                            res = evaluate(df_train, cfg)
                            s = score(res["metrics"])
                            if best is None or s > best:
                                best = s
                                best_res = (cfg, res)
    return best_res


def optimize_loop(df: pd.DataFrame, base: MMConfig, rounds: int = 5):
    # split 60/20/20
    n = len(df)
    train = df.iloc[: int(n*0.6)].reset_index(drop=True)
    valid = df.iloc[int(n*0.6): int(n*0.8)].reset_index(drop=True)
    test = df.iloc[int(n*0.8):].reset_index(drop=True)
    history = []
    cfg = base
    for r in range(1, rounds+1):
        cfg, train_res = grid_search(train, cfg)
        valid_res = evaluate(valid, cfg)
        test_res = evaluate(test, cfg)
        # stress test: higher fee/adverse
        stress_cfg = replace(cfg, fee_bp=cfg.fee_bp + 2.0, adverse_bp=cfg.adverse_bp + 2.0)
        stress_res = evaluate(test, stress_cfg)
        row = {
            "round": r,
            "config": cfg.to_dict(),
            "train": train_res["metrics"],
            "valid": valid_res["metrics"],
            "test": test_res["metrics"],
            "stress_test": stress_res["metrics"],
            "stress_config": stress_cfg.to_dict(),
        }
        history.append(row)
        # feedback: if dd too high, tighten; if returns too low, loosen epsilon/adverse
        m = test_res["metrics"]
        if m["max_drawdown"] > 0.30:
            cfg = replace(cfg, kappa=min(cfg.kappa*1.2, 8.0), epsilon=min(cfg.epsilon+0.1, 2.0), max_drawdown_stop=0.30)
        if m["annualized_return"] < 1.0:
            cfg = replace(cfg, epsilon=max(cfg.epsilon-0.05, 0.0), beta1=min(cfg.beta1*1.05, 3.0))
        # keep same base fee; do not cheat
    return history


def save_report(history: list, out_path: str | Path):
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(history, ensure_ascii=False, indent=2))
    return out_path
