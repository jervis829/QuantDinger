from __future__ import annotations
import argparse
import json
from pathlib import Path
from .data import DATA_DIR, data_path, load_or_fetch_csv
from .ky_mm_strategy import MMConfig
from .backtest_fast import optimize_loop, save_report


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--symbol', default='BTCUSDT')
    p.add_argument('--interval', default='1m')
    p.add_argument('--bars', type=int, default=3000)
    p.add_argument('--rounds', type=int, default=4)
    p.add_argument('--fee-bp', type=float, default=1.0, help='one-side fee in bp (1=0.01%, 2=0.02%)')
    p.add_argument('--out', default='reports/optimization_report.json')
    args = p.parse_args()

    path = data_path(args.symbol, args.interval)
    df = load_or_fetch_csv(path, symbol=args.symbol, interval=args.interval, max_bars=args.bars)
    if df.empty or len(df) < 500:
        raise SystemExit(f'Not enough data: {len(df)}')

    base = MMConfig(fee_bp=args.fee_bp)
    history = optimize_loop(df, base, rounds=args.rounds)
    out = save_report(history, args.out)

    last = history[-1]
    def pick(m):
        return {k: m[k] for k in ['annualized_return','max_drawdown','sharpe','trades','ending_equity','win_rate_sells']}
    print(json.dumps({
        'symbol': args.symbol, 'interval': args.interval, 'bars': len(df),
        'data_file': str(path), 'data_dir': str(DATA_DIR),
        'report': str(out),
        'last_test': pick(last['test']),
        'last_stress': pick(last['stress_test']),
        'last_config': last['config'],
    }, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
