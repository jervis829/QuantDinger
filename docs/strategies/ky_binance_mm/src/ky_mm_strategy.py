"""
Binance spot market-making strategy inspired by:
- Part 1: https://x.com/ky88nasdaq/status/2130204438568873998
- Part 2: https://x.com/ky88nasdaq/status/2130899095447572508

Core model (from article 2):
  I = (B-A)/(B+A)                              # order book imbalance
  alpha = clip(beta0 + beta1*I, -a_max, a_max)  # short-horizon mid return forecast (bp)
  x = (q-q*)/Q_cap                             # inventory deviation
  h = 1/k + f + L + kappa*z/2                  # half-spread (bp)
  r = m * (1 + (alpha - kappa*x)/10000)        # reservation price
  p_bid = r - m*h/10000
  p_ask = r + m*h/10000

Risk gates: edge gate (g >= epsilon), inventory limits, drawdown kill switch.

Sizing is *equity-relative* (notional-based) so the same parameter set behaves
consistently across symbols with very different unit prices; a fixed base
quantity falls under min_notional on cheap coins and never trades at all.

Research/backtest implementation -- not production trading advice.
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
    signal: str = "taker"       # "taker" (signed flow) | "candle" (body) | "book" (explicit L2)
    imb_smooth: int = 3         # EMA/rolling window for the imbalance signal
    alpha_decay_bars: int = 0   # 0 = use the raw signal; >0 = predict a future return
    # inventory (equity-relative; *_notional_pct are fractions of equity)
    q_star_notional_pct: float = 0.0    # target inventory as fraction of equity
    q_cap_notional_pct: float = 0.10    # inventory scale Q_cap as fraction of equity
    max_inventory_notional_pct: float = 0.15  # hard inventory cap (fraction of equity)
    q_star: float = 0.0         # target inventory (base units; used if notional_pct == 0)
    q_cap: float = 1.0          # inventory scale (base units; used if notional_pct == 0)
    max_inventory: float = 1.5  # absolute base-unit cap (used if notional_pct == 0)
    kappa: float = 1.5          # bp inventory risk weight
    # execution/cost model
    k: float = 0.5              # fill decay (bp^-1); larger => harder to fill far quotes
    fee_bp: float = 2.0         # one-side fee in bp (2bp = 0.02%)
    adverse_bp: float = 1.0     # L: adverse selection budget in bp
    epsilon: float = 0.2        # uncertainty gate in bp
    # order sizing
    order_notional_pct: float = 0.01  # per-quote notional as fraction of equity
    order_qty: float = 0.01     # base-unit fallback size (used if order_notional_pct <= 0)
    min_notional: float = 5.0   # USDT
    # risk controls
    min_inventory: float = 0.0  # spot no-short
    max_drawdown_stop: float = 0.30
    # fill model
    #   "touch"        : bar high/low touches the quote -> fill (optimistic)
    #   "queue"        : volume-based fill with a queue standing ahead of us
    #   "exponential"  : the paper's arrival model, fill prob = exp(-k * distance_bp)
    fill_model: str = "exponential"
    realistic_fill: bool = False  # legacy flag -> maps to fill_model="queue"
    queue_mult: float = 1.0       # queue ahead of us, in units of our own order size
    fill_prob: float = 1.0        # extra probability haircut on a fill
    # simulation
    latency_bars: int = 0       # quote applies next bar
    seed: int = 12345

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class InventoryMarketMaker:
    """Pure strategy logic: turns (mid, book, inventory, equity) into quotes."""

    def __init__(self, config: MMConfig):
        self.cfg = config

    # ---------- sizing helpers (equity-relative) ----------
    def inv_scale(self, equity: float, mid: float) -> float:
        """Q_cap in base units."""
        if self.cfg.q_cap_notional_pct > 0 and mid > 0:
            return max((equity * self.cfg.q_cap_notional_pct) / mid, 1e-8)
        return max(self.cfg.q_cap, 1e-9)

    def inv_target(self, equity: float, mid: float) -> float:
        if self.cfg.q_star_notional_pct > 0 and mid > 0:
            return (equity * self.cfg.q_star_notional_pct) / mid
        return self.cfg.q_star

    def inv_cap(self, equity: float, mid: float) -> float:
        if self.cfg.max_inventory_notional_pct > 0 and mid > 0:
            return (equity * self.cfg.max_inventory_notional_pct) / mid
        return self.cfg.max_inventory

    def order_size(self, equity: float, mid: float) -> float:
        """Order size in base units."""
        if self.cfg.order_notional_pct > 0 and mid > 0:
            return max((equity * self.cfg.order_notional_pct) / mid, 1e-8)
        return self.cfg.order_qty

    # ---------- model ----------
    def imbalance(self, bid_qty: float, ask_qty: float) -> float:
        denom = bid_qty + ask_qty
        if denom <= 0:
            return 0.0
        return (bid_qty - ask_qty) / denom

    def alpha(self, imb: float) -> float:
        return clip(self.cfg.beta0 + self.cfg.beta1 * imb, -self.cfg.alpha_max, self.cfg.alpha_max)

    def half_spread(self, order_qty: float, q_cap: float) -> float:
        z = order_qty / max(q_cap, 1e-9)
        h = (1.0 / max(self.cfg.k, 1e-9)) + self.cfg.fee_bp + self.cfg.adverse_bp + self.cfg.kappa * z / 2.0
        return max(h, 0.1)

    def quote(self, mid: float, bid_qty: float, ask_qty: float, inv: float, equity: float,
              order_qty: Optional[float] = None) -> Dict[str, float]:
        imb = self.imbalance(bid_qty, ask_qty)
        a = self.alpha(imb)
        qty = self.order_size(equity, mid) if order_qty is None else order_qty
        q_cap = self.inv_scale(equity, mid)
        q_star = self.inv_target(equity, mid)
        x = (inv - q_star) / max(q_cap, 1e-9)
        z = qty / max(q_cap, 1e-9)
        h = self.half_spread(qty, q_cap)
        r = mid * (1.0 + (a - self.cfg.kappa * x) / 10000.0)
        bid = r - mid * h / 10000.0
        ask = r + mid * h / 10000.0
        d_b = 10000.0 * (mid - bid) / mid
        d_a = 10000.0 * (ask - mid) / mid
        g_b = d_b + a - self.cfg.fee_bp - self.cfg.adverse_bp - self.cfg.kappa * (x + z / 2.0)
        g_a = d_a - a - self.cfg.fee_bp - self.cfg.adverse_bp + self.cfg.kappa * (x - z / 2.0)
        return {
            "mid": mid, "imbalance": imb, "alpha_bp": a, "half_spread_bp": h,
            "reservation": r, "bid": bid, "ask": ask, "g_bid": g_b, "g_ask": g_a,
            "x": x, "z": z, "order_qty": qty,
            "inv_cap": self.inv_cap(equity, mid), "q_star": q_star, "q_cap": q_cap,
        }

    def can_buy(self, inv: float, equity: float, mid: float, order_qty: float) -> bool:
        return (inv + order_qty) <= self.inv_cap(equity, mid)

    def can_sell(self, inv: float, order_qty: float) -> bool:
        return (inv - order_qty) >= self.cfg.min_inventory


def _arrival_fill_prob(distance_bp: float, k: float) -> float:
    """Fill probability from the article's exponential arrival model.

    nu(d) = A0 * exp(-k d): a quote quoted `distance_bp` away from the mid is
    hit with probability proportional to exp(-k * distance_bp). A0 is absorbed
    into the normalisation so that a quote exactly at the mid fills with
    probability 1.
    """
    if k <= 0:
        return 1.0
    return float(np.clip(np.exp(-k * max(distance_bp, 0.0)), 0.0, 1.0))


def _fill_fraction(bar_volume: float, rng_hi: float, rng_lo: float, mid: float,
                    quote_px: float, side: str, our_notional: float,
                    queue_mult: float) -> float:
    """Queue-aware fill fraction.

    Assume the bar's traded volume is spread uniformly over its price range.
    The volume that traded *through* our quote is the sweep depth past it.
    We only get filled from the part of that volume that is not already
    consumed by the queue standing in front of us.

    side='buy'  -> we are hit by sellers trading down through our bid
    side='sell' -> we are hit by buyers trading up through our ask
    """
    rng = max(rng_hi - rng_lo, 1e-12)
    if side == "buy":
        depth = (quote_px - rng_lo) / rng
    else:
        depth = (rng_hi - quote_px) / rng
    if depth <= 0:
        return 0.0
    through_volume = bar_volume * min(depth, 1.0) * mid  # quote-currency volume traded through
    queue_ahead = queue_mult * our_notional
    available = through_volume - queue_ahead
    if available <= 0:
        return 0.0
    return min(1.0, available / max(our_notional, 1e-9))


def simulate_market_making(
    df: pd.DataFrame,
    config: MMConfig,
    initial_cash: float = 10000.0,
) -> Dict[str, Any]:
    """
    OHLCV proxy simulation (numpy implementation).

    df columns: timestamp, open, high, low, close, volume.
    Fill model: a quote fills when the bar's low/high touches it, at our quote
    price. If both sides could fill in the same bar, the adverse side fills
    first (worst case ordering).

    Omits queue position, partial fills, latency and cancel latency, so it
    overstates market-making profitability. Research proxy only.
    """
    mm = InventoryMarketMaker(config)
    n = len(df)
    if n == 0:
        return {"equity": pd.DataFrame(), "trades": pd.DataFrame(),
                "metrics": compute_metrics(pd.DataFrame(), pd.DataFrame(), initial_cash)}

    o = df["open"].to_numpy(dtype=float)
    h = df["high"].to_numpy(dtype=float)
    l = df["low"].to_numpy(dtype=float)
    c = df["close"].to_numpy(dtype=float)
    vol = df["volume"].to_numpy(dtype=float) if "volume" in df.columns else np.zeros(n)
    rnd = np.random.default_rng(config.seed)

    has_book = "bid_qty" in df.columns and "ask_qty" in df.columns
    if has_book:
        bq_all = df["bid_qty"].to_numpy(dtype=float)
        aq_all = df["ask_qty"].to_numpy(dtype=float)
    elif config.signal == "taker" and "taker_base" in df.columns:
        # signed taker flow: buy volume vs sell volume over the bar (OFI-style)
        tb = df["taker_base"].to_numpy(dtype=float)
        tv = vol
        tot = np.maximum(tb + np.maximum(tv - tb, 0.0), 1e-12)
        signed = np.clip((2.0 * tb / tot) - 1.0, -1.0, 1.0)
        if config.imb_smooth > 1:
            signed = pd.Series(signed).ewm(span=config.imb_smooth, adjust=False).mean().to_numpy()
        bq_all = 1.0 + np.maximum(signed, 0.0)
        aq_all = 1.0 + np.maximum(-signed, 0.0)
    else:
        body = c - o
        rng_px = np.maximum(h - l, 1e-9)
        vol_bias = np.clip(np.tanh(np.clip(body / rng_px, -1.0, 1.0) * 2.0), -0.95, 0.95)
        bq_all = 1.0 + np.maximum(vol_bias, 0.0)
        aq_all = 1.0 + np.maximum(-vol_bias, 0.0)

    ts_col = df["timestamp"].to_numpy() if "timestamp" in df.columns else np.arange(n)

    cash = float(initial_cash)
    inv = 0.0
    peak = float(initial_cash)
    stopped = False

    eq_buf = np.empty(n)
    cash_buf = np.empty(n)
    inv_buf = np.empty(n)
    dd_buf = np.empty(n)
    bid_buf = np.empty(n)
    ask_buf = np.empty(n)
    alpha_buf = np.empty(n)
    imb_buf = np.empty(n)
    qty_buf = np.empty(n)
    trades = []

    fee_rate = config.fee_bp / 10000.0
    for i in range(n):
        mid = c[i]
        if mid <= 0:
            eq_buf[i] = cash + inv * mid
            cash_buf[i] = cash; inv_buf[i] = inv; dd_buf[i] = 0.0
            bid_buf[i] = np.nan; ask_buf[i] = np.nan; alpha_buf[i] = 0.0
            imb_buf[i] = 0.0; qty_buf[i] = 0.0
            continue

        equity_now = cash + inv * mid
        order_qty = mm.order_size(equity_now, mid)
        q = mm.quote(mid, bq_all[i], aq_all[i], inv, equity_now, order_qty=order_qty)

        equity = cash + inv * mid
        peak = max(peak, equity)
        if peak > 0 and (peak - equity) / peak >= config.max_drawdown_stop:
            stopped = True

        if not stopped:
            allow_buy = q["g_bid"] >= config.epsilon and mm.can_buy(inv, equity_now, mid, order_qty)
            allow_sell = q["g_ask"] >= config.epsilon and mm.can_sell(inv, order_qty)
            buy_touch = allow_buy and l[i] <= q["bid"]
            sell_touch = allow_sell and h[i] >= q["ask"]

            sides = ("buy", "sell") if c[i] <= o[i] else ("sell", "buy")
            model = config.fill_model
            if config.realistic_fill and model == "touch":
                model = "queue"

            for side in sides:
                if side == "buy":
                    if not buy_touch:
                        continue
                    px = q["bid"]
                    frac = 1.0
                    if model == "exponential":
                        dist = 10000.0 * (mid - px) / mid
                        frac = _arrival_fill_prob(dist, config.k)
                        if config.fill_prob < 1.0:
                            frac *= config.fill_prob
                        if frac <= 0 or rnd.random() > frac:
                            continue
                    elif model == "queue":
                        frac = _fill_fraction(vol[i], h[i], l[i], mid, px, "buy",
                                              px * order_qty, config.queue_mult)
                        if config.fill_prob < 1.0 and rnd.random() > config.fill_prob:
                            frac = 0.0
                    if frac <= 0:
                        continue
                    fill_qty = order_qty * frac
                    notional = px * fill_qty
                    fee = notional * fee_rate
                    if cash >= notional + fee and notional >= config.min_notional:
                        cash -= (notional + fee)
                        inv += fill_qty
                        trades.append((ts_col[i], "buy", px, fill_qty, fee, mid, q["alpha_bp"], inv))
                else:
                    if not sell_touch:
                        continue
                    px = q["ask"]
                    frac = 1.0
                    if model == "exponential":
                        dist = 10000.0 * (px - mid) / mid
                        frac = _arrival_fill_prob(dist, config.k)
                        if config.fill_prob < 1.0:
                            frac *= config.fill_prob
                        if frac <= 0 or rnd.random() > frac:
                            continue
                    elif model == "queue":
                        frac = _fill_fraction(vol[i], h[i], l[i], mid, px, "sell",
                                              px * order_qty, config.queue_mult)
                        if config.fill_prob < 1.0 and rnd.random() > config.fill_prob:
                            frac = 0.0
                    if frac <= 0:
                        continue
                    fill_qty = order_qty * frac
                    notional = px * fill_qty
                    fee = notional * fee_rate
                    if inv >= fill_qty and notional >= config.min_notional:
                        cash += (notional - fee)
                        inv -= fill_qty
                        trades.append((ts_col[i], "sell", px, fill_qty, fee, mid, q["alpha_bp"], inv))

        equity = cash + inv * c[i]
        peak = max(peak, equity)
        eq_buf[i] = equity
        cash_buf[i] = cash
        inv_buf[i] = inv
        dd_buf[i] = (peak - equity) / peak if peak > 0 else 0.0
        bid_buf[i] = q["bid"]
        ask_buf[i] = q["ask"]
        alpha_buf[i] = q["alpha_bp"]
        imb_buf[i] = q["imbalance"]
        qty_buf[i] = order_qty

    eq = pd.DataFrame({
        "timestamp": ts_col, "close": c, "equity": eq_buf, "cash": cash_buf, "inventory": inv_buf,
        "drawdown": dd_buf, "bid": bid_buf, "ask": ask_buf, "alpha_bp": alpha_buf,
        "imbalance": imb_buf, "order_qty": qty_buf,
    })
    tr = pd.DataFrame(trades, columns=["timestamp", "side", "price", "qty", "fee", "mid", "alpha_bp", "inv_after"])
    metrics = compute_metrics(eq, tr, initial_cash)
    metrics["config"] = config.to_dict()
    return {"equity": eq, "trades": tr, "metrics": metrics}


def compute_metrics(eq: pd.DataFrame, trades: pd.DataFrame, initial_cash: float) -> Dict[str, Any]:
    if eq.empty:
        return {"total_return": 0.0, "annualized_return": 0.0, "max_drawdown": 1.0, "sharpe": 0.0,
                "trades": 0, "ending_equity": initial_cash, "win_rate_sells": 0.0,
                "realized_pnl_fifo": 0.0, "bars": 0}
    equity = eq["equity"].astype(float)
    total_return = equity.iloc[-1] / initial_cash - 1.0
    n = len(eq)
    bars_per_year = 365 * 24 * 60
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

    pnl = 0.0
    win_trades = 0
    inv_queue: list = []
    if not trades.empty:
        for _, t in trades.iterrows():
            if t["side"] == "buy":
                inv_queue.append([t["qty"], t["price"], t["fee"]])
            else:
                qty_left = float(t["qty"])
                sell_fee = float(t["fee"])
                total_sell_qty = max(float(t["qty"]), 1e-12)
                while qty_left > 1e-12 and inv_queue:
                    bq, bp, bf = inv_queue[0]
                    m = min(bq, qty_left)
                    trade_pnl = m * (t["price"] - bp) - bf * (m / bq) - sell_fee * (m / total_sell_qty)
                    pnl += trade_pnl
                    if trade_pnl > 0:
                        win_trades += 1
                    bq -= m
                    qty_left -= m
                    sell_fee -= sell_fee * (m / total_sell_qty)
                    if bq <= 1e-12:
                        inv_queue.pop(0)
                    else:
                        inv_queue[0] = [bq, bp, bf]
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
