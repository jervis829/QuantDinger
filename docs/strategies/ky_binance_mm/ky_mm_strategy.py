"""
Binance spot market-making strategy inspired by:
- Part 1: https://x.com/ky88nasdaq/status/2130204438568873998
- Part 2: https://x.com/ky88nasdaq/status/2130899095447572508

Core model (from article 2):
  I = (B-A)/(B+A)                      # order book imbalance
  alpha = clip(beta0 + beta1*I, -a_max, a_max)  # short-horizon mid return forecast (bp)
  x = (q-q*)/Q_cap                     # inventory deviation
  h = 1/k + f + L + kappa*z/2          # half-spread (bp)
  r = m * (1 + (alpha - kappa*x)/10000)  # reservation price
  p_bid = r - m*h/10000
  p_ask = r + m*h/10000

Risk gates: fee/edge gate, inventory limits, uncertainty threshold epsilon, kill switch.
This is a research/backtest implementation, not production trading advice.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Optional, Dict, Any
import numpy as np
import pandas as pd


def clip(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


@dataclass
class MMConfig:
    # signal
    beta0: float = 0.0
    beta1: float = 0.8          # bp sensitivity to imbalance
    alpha_max: float = 2.0      # bp
    # inventory
    q_star: float = 0.5         # target BTC inventory ratio of capital in base units
    q_cap: float = 1.0          # max inventory scale in BTC
    kappa: float = 1.5          # bp inventory risk weight
    # execution/cost model
    k: float = 0.5              # fill decay (bp^-1); larger => harder to fill far quotes
    fee_bp: float = 2.0         # one-side fee in bp (2bp = 0.02%)
    adverse_bp: float = 1.0     # L: adverse selection budget in bp
    epsilon: float = 0.2        # uncertainty gate in bp
    # order sizing
    order_qty: float = 0.01     # BTC per quote
    min_notional: float = 5.0   # USDT
    # risk controls
    max_inventory: float = 1.5  # absolute BTC cap
    min_inventory: float = 0.0  # spot no-short
    max_drawdown_stop: float = 0.30
    cooldown_bars: int = 0
    # simulation
    latency_bars: int = 0       # quote applies next bar

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class InventoryMarketMaker:
    def __init__(self, config: MMConfig):
        self.cfg = config

    def imbalance(self, bid_qty: float, ask_qty: float) -> float:
        denom = bid_qty + ask_qty
        if denom <= 0:
            return 0.0
        return (bid_qty - ask_qty) / denom

    def alpha(self, imb: float) -> float:
        raw = self.cfg.beta0 + self.cfg.beta1 * imb
        return clip(raw, -self.cfg.alpha_max, self.cfg.alpha_max)

    def half_spread(self) -> float:
        z = self.cfg.order_qty / max(self.cfg.q_cap, 1e-9)
        h = (1.0 / max(self.cfg.k, 1e-9)) + self.cfg.fee_bp + self.cfg.adverse_bp + self.cfg.kappa * z / 2.0
        return max(h, 0.1)

    def reservation_price(self, mid: float, alpha_bp: float, inv: float) -> float:
        x = (inv - self.cfg.q_star) / max(self.cfg.q_cap, 1e-9)
        return mid * (1.0 + (alpha_bp - self.cfg.kappa * x) / 10000.0)

    def quote(self, mid: float, bid_qty: float, ask_qty: float, inv: float) -> Dict[str, float]:
        imb = self.imbalance(bid_qty, ask_qty)
        a = self.alpha(imb)
        h = self.half_spread()
        r = self.reservation_price(mid, a, inv)
        bid = r - mid * h / 10000.0
        ask = r + mid * h / 10000.0
        # edge/gate estimates
        z = self.cfg.order_qty / max(self.cfg.q_cap, 1e-9)
        x = (inv - self.cfg.q_star) / max(self.cfg.q_cap, 1e-9)
        d_b = 10000.0 * (mid - bid) / mid
        d_a = 10000.0 * (ask - mid) / mid
        g_b = d_b + a - self.cfg.fee_bp - self.cfg.adverse_bp - self.cfg.kappa * (x + z / 2.0)
        g_a = d_a - a - self.cfg.fee_bp - self.cfg.adverse_bp + self.cfg.kappa * (x - z / 2.0)
        return {
            "mid": mid, "imbalance": imb, "alpha_bp": a, "half_spread_bp": h,
            "reservation": r, "bid": bid, "ask": ask, "g_bid": g_b, "g_ask": g_a, "x": x,
        }

    def can_buy(self, inv: float, pending_buy_qty: float = 0.0) -> bool:
        return (inv + pending_buy_qty + self.cfg.order_qty) <= self.cfg.max_inventory

    def can_sell(self, inv: float, pending_sell_qty: float = 0.0) -> bool:
        return (inv - pending_sell_qty - self.cfg.order_qty) >= self.cfg.min_inventory


def simulate_market_making(
    df: pd.DataFrame,
    config: MMConfig,
    initial_cash: float = 10000.0,
) -> Dict[str, Any]:
    """
    df columns required: timestamp, open, high, low, close, volume.
    Optional: bid_qty, ask_qty (if absent, proxy from candle body/volume).
    Simulation model:
      - at bar t compute quotes from close/mid proxy and imbalance
      - bar t+1 fill: buy fills if low <= bid; sell fills if high >= ask
      - if both touched, use conservative assumption: adverse side first (worst case)
      - fees applied on notional
    """
    mm = InventoryMarketMaker(config)
    cash = initial_cash
    inv = 0.0
    equity_curve = []
    trades = []
    cooldown = 0
    peak = initial_cash
    stopped = False

    for i in range(len(df)):
        row = df.iloc[i]
        ts = row["timestamp"] if "timestamp" in df.columns else i
        close = float(row["close"])
        high = float(row["high"])
        low = float(row["low"])
        open_ = float(row["open"])
        volume = float(row.get("volume", 0.0) or 0.0)

        # imbalance proxy when no L2 data:
        # positive body + volume => buying pressure; negative => selling pressure.
        body = close - open_
        rng = max(high - low, 1e-9)
        body_ratio = clip(body / rng, -1.0, 1.0)
        vol_bias = clip(np.tanh(body_ratio * 2.0), -0.95, 0.95)
        bid_qty = float(row["bid_qty"]) if "bid_qty" in row and not pd.isna(row["bid_qty"]) else 1.0 + max(vol_bias, 0)
        ask_qty = float(row["ask_qty"]) if "ask_qty" in row and not pd.isna(row["ask_qty"]) else 1.0 + max(-vol_bias, 0)

        mid = close
        q = mm.quote(mid, bid_qty, ask_qty, inv)
        equity = cash + inv * close
        peak = max(peak, equity)
        dd = (peak - equity) / peak if peak > 0 else 0.0

        # kill switch
        if dd >= config.max_drawdown_stop:
            stopped = True

        # execute fills on NEXT bar's price action? For bar-based proxy we use current bar as execution window.
        buy_filled = sell_filled = False
        fill_px_buy = fill_px_sell = None
        if not stopped and cooldown <= 0:
            # uncertainty gate
            allow_buy = q["g_bid"] >= config.epsilon and mm.can_buy(inv)
            allow_sell = q["g_ask"] >= config.epsilon and mm.can_sell(inv)
            buy_touch = allow_buy and low <= q["bid"]
            sell_touch = allow_sell and high >= q["ask"]

            # adverse-first when both touched: if close < open assume down move hit buy then stayed down (bad)
            # if close > open assume up move hit sell then stayed up (bad). Conservative.
            order = ["buy", "sell"]
            if buy_touch and sell_touch:
                order = ["buy", "sell"] if close <= open_ else ["sell", "buy"]

            for side in order:
                if side == "buy" and buy_touch and mm.can_buy(inv):
                    px = q["bid"]
                    notional = px * config.order_qty
                    fee = notional * config.fee_bp / 10000.0
                    if cash >= notional + fee and notional >= config.min_notional:
                        cash -= (notional + fee)
                        inv += config.order_qty
                        buy_filled = True
                        fill_px_buy = px
                        trades.append({"timestamp": ts, "side": "buy", "price": px, "qty": config.order_qty, "fee": fee, "mid": mid, "alpha_bp": q["alpha_bp"], "inv_after": inv})
                if side == "sell" and sell_touch and mm.can_sell(inv):
                    px = q["ask"]
                    notional = px * config.order_qty
                    fee = notional * config.fee_bp / 10000.0
                    if inv >= config.order_qty and notional >= config.min_notional:
                        cash += (notional - fee)
                        inv -= config.order_qty
                        sell_filled = True
                        fill_px_sell = px
                        trades.append({"timestamp": ts, "side": "sell", "price": px, "qty": config.order_qty, "fee": fee, "mid": mid, "alpha_bp": q["alpha_bp"], "inv_after": inv})
        else:
            if cooldown > 0:
                cooldown -= 1

        equity = cash + inv * close
        peak = max(peak, equity)
        dd = (peak - equity) / peak if peak > 0 else 0.0
        equity_curve.append({
            "timestamp": ts, "close": close, "equity": equity, "cash": cash, "inventory": inv,
            "drawdown": dd, "bid": q["bid"], "ask": q["ask"], "alpha_bp": q["alpha_bp"],
            "imbalance": q["imbalance"], "buy_filled": buy_filled, "sell_filled": sell_filled,
            "stopped": stopped,
        })

    eq = pd.DataFrame(equity_curve)
    tr = pd.DataFrame(trades)
    metrics = compute_metrics(eq, tr, initial_cash)
    metrics["config"] = config.to_dict()
    return {"equity": eq, "trades": tr, "metrics": metrics}


def compute_metrics(eq: pd.DataFrame, trades: pd.DataFrame, initial_cash: float) -> Dict[str, Any]:
    if eq.empty:
        return {"total_return": 0.0, "annualized_return": 0.0, "max_drawdown": 1.0, "sharpe": 0.0, "trades": 0}
    equity = eq["equity"].astype(float)
    total_return = equity.iloc[-1] / initial_cash - 1.0
    n = len(eq)
    # infer bars/year from timestamp if possible
    bars_per_year = 365 * 24 * 60  # default 1m bars
    if "timestamp" in eq.columns and len(eq) > 2:
        try:
            ts = pd.to_datetime(eq["timestamp"])
            dt = (ts.iloc[-1] - ts.iloc[0]).total_seconds()
            if dt > 0:
                bars_per_year = n * (365 * 24 * 3600 / dt)
        except Exception:
            pass
    ann = (1 + total_return) ** (bars_per_year / max(n, 1)) - 1 if (1 + total_return) > 0 else -1.0
    rets = equity.pct_change().fillna(0.0)
    vol = rets.std()
    sharpe = (rets.mean() / vol * np.sqrt(bars_per_year)) if vol > 0 else 0.0
    dd = ((equity.cummax() - equity) / equity.cummax()).max()
    win_trades = 0
    # round-trip PnL approximation: pair buys/sells FIFO
    pnl = 0.0
    inv_queue = []
    for _, t in trades.iterrows() if not trades.empty else []:
        if t["side"] == "buy":
            inv_queue.append((t["qty"], t["price"], t["fee"]))
        else:
            qty_left = t["qty"]
            sell_fee = t["fee"]
            while qty_left > 1e-12 and inv_queue:
                bq, bp, bf = inv_queue[0]
                m = min(bq, qty_left)
                trade_pnl = m * (t["price"] - bp) - bf * (m / bq) - sell_fee * (m / t["qty"])
                pnl += trade_pnl
                if trade_pnl > 0:
                    win_trades += 1
                bq -= m; qty_left -= m
                sell_fee -= sell_fee * (m / t["qty"])
                if bq <= 1e-12:
                    inv_queue.pop(0)
                else:
                    inv_queue[0] = (bq, bp, bf)
    sells = int((trades["side"] == "sell").sum()) if not trades.empty else 0
    return {
        "total_return": float(total_return),
        "annualized_return": float(ann),
        "max_drawdown": float(dd),
        "sharpe": float(sharpe),
        "trades": int(len(trades)),
        "sell_trades": sells,
        "win_sell_trades": int(win_trades),
        "win_rate_sells": float(win_trades / sells) if sells else 0.0,
        "realized_pnl_fifo": float(pnl),
        "ending_equity": float(equity.iloc[-1]),
        "bars": int(n),
    }
