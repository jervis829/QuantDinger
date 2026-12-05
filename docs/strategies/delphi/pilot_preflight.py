"""
Can this symbol even be traded at this account size?
====================================================

The pilot's first question is not "will it make money" -- it is "can the order
be placed at all". Every perp has a minimum amount, a lot step and a minimum
notional, and at 1000U those minimums are the same order of magnitude as the
position the strategy wants to take. Getting this wrong shows up as an exchange
rejection in production, or worse, as a position nine times larger than the backtest.

This tool takes a snapshot of contract rules plus the account's sizing policy
and answers, per symbol:

    target notional   what the strategy would size at this equity
    smallest order    the exchange's floor: max(min_amount, min_notional / price)
    actual notional   what you would really get after rounding to the lot step
    implied risk      what a stop-out costs if you are forced to the floor
    verdict           OK / COARSE / NO

Usage
-----
    python docs/strategies/delphi/pilot_preflight.py --rules rules.json \
        --symbols BTC,ETH,LINK,XRP --equity 1000 --sleeves 3

`rules.json` is a snapshot, one object per symbol, prices included:

    {
      "BTC": {"price": 110000, "min_amount": 0.001, "amount_step": 0.001,
              "min_notional": 100, "price_tick": 0.1},
      "LINK": {"price": 20.0, "min_amount": 0.01, "amount_step": 0.01,
               "min_notional": 5, "price_tick": 0.001}
    }

Two ways to fill it: copy the values from the exchange's contract info page, or
read them from the platform's own `InstrumentRules` (which already parses
binance / bybit / okx / bitget / gate / htx). The numbers below are examples,
not quoted specifications -- check them against your exchange before trading.
"""

from __future__ import annotations

import argparse
import json
import math
from decimal import Decimal, ROUND_FLOOR
from pathlib import Path

DEFAULT_EXPOSURE = 0.185   # the daily book's mean gross exposure, from its own backtest
DEFAULT_STOP = 0.30        # its ATR trail width in price terms, used only for the risk column
MAINTENANCE_MARGIN = 0.005  # roughly what every venue holds back; check yours


def liquidation_distance(leverage: float, maintenance: float = MAINTENANCE_MARGIN) -> float:
    """How far price can move against an isolated position before it is closed.

    Isolated margin of M with leverage L buys M*L of notional; the position is
    gone when the loss reaches the margin, i.e. after 1/L of price movement, less
    the maintenance margin the venue keeps.
    """
    if leverage <= 0:
        return 0.0
    return max(0.0, 1.0 / leverage - maintenance)


def max_safe_leverage(stop_pct: float, maintenance: float = MAINTENANCE_MARGIN) -> float:
    """The leverage at which liquidation and the stop coincide.

    Above this the stop never fires -- the exchange closes the position first,
    at a price nobody chose, possibly through insurance. That is a different
    event from a stop-out, so it gets its own number rather than a footnote.
    """
    if stop_pct <= 0:
        return float("inf")
    return 1.0 / (stop_pct + maintenance)


def risk_fraction(margin_pct: float, leverage: float, stop_pct: float) -> float:
    """What one stopped-out position costs, as a fraction of the account.

    Isolated margin does not set the risk by itself: risk = margin x leverage x
    stop. Two very different readings of "5% per position" follow from it.
    """
    return margin_pct * leverage * stop_pct


def floor_to_step(quantity: float, step: float) -> float:
    if step <= 0:
        return float(quantity)
    return float((Decimal(str(quantity)) / Decimal(str(step))).to_integral_value(rounding=ROUND_FLOOR) * Decimal(str(step)))


def check_symbol(name, rule, target, sleeve_equity, stop_pct):
    price = float(rule.get("price") or 0.0)
    min_amount = float(rule.get("min_amount") or 0.0)
    step = float(rule.get("amount_step") or 0.0)
    min_notional = float(rule.get("min_notional") or 0.0)
    if price <= 0:
        return {"symbol": name, "verdict": "NO", "reason": "no price in the rules snapshot"}

    qty_target = target / price
    qty = floor_to_step(qty_target, step)

    # The exchange floor, expressed in notional: whichever of the two minimums
    # binds harder. A zero step means "no lot rule", not "cannot trade".
    floor_qty = max(min_amount, (min_notional / price) if min_notional > 0 else 0.0)
    floor_qty = math.ceil(floor_qty / step) * step if step > 0 else floor_qty

    too_small = qty * price < min_notional or qty < min_amount or qty <= 0.0
    if too_small:
        qty = floor_qty
    actual = qty * price

    granularity = abs(actual - target) / target if target > 0 else 0.0
    if too_small:
        verdict = "COARSE" if actual <= sleeve_equity else "NO"
        reason = f"below the exchange floor; the smallest legal order is {actual:,.2f}U"
    elif granularity > 0.25:
        verdict = "COARSE"
        reason = f"{granularity:.0%} away from the size the strategy asked for"
    else:
        verdict = "OK"
        reason = ""

    # What a stop-out costs at this size, as a share of the sleeve and of the
    # whole account. For a forced-up order this is the number that matters: it
    # is the risk the exchange's minimum imposes on you, not the risk you chose.
    risk_sleeve = actual * stop_pct
    return {
        "symbol": name,
        "price": price,
        "target": target,
        "actual": actual,
        "qty": qty,
        "qty_target": qty_target,
        "granularity": granularity,
        "risk_sleeve": risk_sleeve,
        "risk_sleeve_pct": (risk_sleeve / sleeve_equity) if sleeve_equity > 0 else 0.0,
        "verdict": verdict,
        "reason": reason,
    }


def render(rows, equity, sleeves, exposure, stop_pct):
    sleeve = equity / sleeves
    lines = [
        f"账户 {equity:,.0f}U / {sleeves} 个 sleeve = 每份 {sleeve:,.0f}U",
        f"目标毛暴露 {exposure:.1%} → 每份目标名义 {sleeve * exposure:,.2f}U",
        f"止损宽度假设 {stop_pct:.0%}（只用于算风险列，不参与判据）",
        "",
        "| 标的 | 价格 | 目标名义 | 实际名义 | 数量 | 颗粒度误差 | 一张单的风险 | 占本份 | 判定 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        if row["verdict"] == "NO" and "price" not in row:
            lines.append(f"| {row['symbol']} | — | — | — | — | — | — | — | NO：{row['reason']} |")
            continue
        lines.append(
            f"| {row['symbol']} | {row['price']:,.4g} | {row['target']:,.2f}U | {row['actual']:,.2f}U | "
            f"{row['qty']:.6g} | {row['granularity']:.0%} | {row['risk_sleeve']:,.2f}U | "
            f"{row['risk_sleeve_pct']:.1%} | **{row['verdict']}** |"
        )
    lines.append("")
    bad = [r["symbol"] for r in rows if r["verdict"] == "NO"]
    coarse = [r["symbol"] for r in rows if r["verdict"] == "COARSE"]
    if bad:
        lines.append(f"**不能下单：** {', '.join(bad)} —— 最小单大于目标尺寸，从 pilot 里去掉。")
    if coarse:
        lines.append(f"**颗粒度粗：** {', '.join(coarse)} —— 能下单，但一张单就偏离目标尺寸 >25%，"
                     "意味着你的实际暴露不是回测里的那个数。可以跑，但要把它当成'约等于'。")
    if not bad and not coarse:
        lines.append("**全部可下单且颗粒度可接受。**")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Can the pilot place these orders?")
    parser.add_argument("--rules", required=True, help="JSON snapshot of contract rules, one object per symbol")
    parser.add_argument("--symbols", default="", help="subset to check (default: all in the file)")
    parser.add_argument("--equity", type=float, default=1000.0)
    parser.add_argument("--sleeves", type=int, default=3)
    parser.add_argument("--exposure", type=float, default=DEFAULT_EXPOSURE,
                        help="vol-target mode: mean gross exposure per sleeve")
    parser.add_argument("--margin", type=float, default=0.0,
                        help="isolated-margin mode: fraction of equity posted per position")
    parser.add_argument("--leverage", type=float, default=1.0,
                        help="leverage used with --margin (isolated)")
    parser.add_argument("--risk", type=float, default=0.0,
                        help="fixed-risk mode: fraction of TOTAL equity a stop may cost "
                             "(overrides --exposure, and is the mode the sizing rule uses)")
    parser.add_argument("--stop-pct", type=float, default=DEFAULT_STOP)
    args = parser.parse_args(argv)

    rules = json.loads(Path(args.rules).read_text(encoding="utf-8"))
    if not isinstance(rules, dict):
        raise SystemExit("--rules must be a JSON object keyed by symbol")
    wanted = [s.strip().upper() for s in args.symbols.split(",") if s.strip()] or sorted(rules)
    missing = [s for s in wanted if s not in rules]
    if missing:
        raise SystemExit(f"no rules for {missing}; the snapshot has {sorted(rules)}")

    sleeve = args.equity / max(1, args.sleeves)
    if args.margin > 0.0:
        target = args.equity * args.margin * args.leverage
        exposure = target / sleeve
        per_trade_risk = args.margin * args.leverage * args.stop_pct
        print(f"[margin] 逐仓 {args.margin:.1%} × 杠杆 {args.leverage:g}x = 名义 {target:,.2f}U/笔")
        print(f"[margin] 每笔风险 {per_trade_risk:.2%} × 85R ≈ 最大回撤 {per_trade_risk * 85:.0%}")
        print(f"[margin] 强平距离 {liquidation_distance(args.leverage):.2%} vs 止损 {args.stop_pct:.2%} "
              f"→ {'**强平先于止损**' if args.stop_pct >= liquidation_distance(args.leverage) else '止损先到，安全'}")
        print(f"[margin] 止损能活下来的杠杆上限 {max_safe_leverage(args.stop_pct):.1f}x；"
              f"留一倍余量建议 ≤ {max_safe_leverage(args.stop_pct) / 2:.1f}x")
        print()
    elif args.risk > 0.0:
        # Fixed-risk sizing: what one stop costs is the constant, so the notional
        # is risk / stop distance -- and it does not depend on how many sleeves
        # there are, because each sleeve risks the same slice of the account.
        target = args.equity * args.risk / max(args.stop_pct, 1e-9)
        exposure = target / sleeve
    else:
        target = sleeve * args.exposure
        exposure = args.exposure
    rows = [check_symbol(sym, rules[sym], target, sleeve, args.stop_pct) for sym in wanted]
    print(render(rows, args.equity, args.sleeves, exposure, args.stop_pct))
    return 0 if all(r["verdict"] != "NO" for r in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
