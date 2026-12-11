from __future__ import annotations
import json
from dataclasses import replace
from .data import load_or_fetch_csv
from .ky_mm_strategy import MMConfig, simulate_market_making

def run():
    df = load_or_fetch_csv('data/BTCUSDT_1m_3000.csv', symbol='BTCUSDT', interval='1m', max_bars=3000)
    cfg = MMConfig(beta1=0.0, kappa=4.0, k=0.35, fee_bp=1.0, adverse_bp=3.0, epsilon=0.4, order_qty=0.02, q_cap=2.0, q_star=0.0)
    cases = {
        'base_test_split_proxy': ('test split handled in optimize; this is full-sample proxy', cfg),
        'higher_fee_2bp': ('maker/taker worse', replace(cfg, fee_bp=2.0)),
        'higher_adverse_5bp': ('adverse selection worse', replace(cfg, adverse_bp=5.0)),
        'fee2_adverse5': ('realistic stress', replace(cfg, fee_bp=2.0, adverse_bp=5.0)),
        'lower_liquidity_k0.8': ('harder fills', replace(cfg, k=0.8)),
        'combined_harsh': ('harsh', replace(cfg, fee_bp=2.0, adverse_bp=5.0, k=0.8, epsilon=0.8)),
    }
    out={}
    for name,(_,c) in cases.items():
        res=simulate_market_making(df,c,initial_cash=10000)
        m=res['metrics']
        out[name]={k:m[k] for k in ['annualized_return','max_drawdown','sharpe','trades','ending_equity','win_rate_sells','realized_pnl_fifo']}
    print(json.dumps(out, ensure_ascii=False, indent=2))

if __name__=='__main__':
    run()
