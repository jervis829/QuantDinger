"""
QuantDinger strategy-script version (v2-style initialize/handle_data).
Implements inventory-skewed market making with order-book-imbalance alpha.

NOTE: True market-making needs L2/order-stream execution. This script provides
the signal/risk logic and can be used as a research template in QuantDinger.
"""
# @param beta1 float 0.8 Imbalance sensitivity (bp) range=0.0:3.0:0.1
# @param alpha_max float 2.0 Max alpha clamp (bp) range=0.2:10.0:0.2
# @param kappa float 1.5 Inventory risk weight (bp) range=0.1:8.0:0.1
# @param k float 0.5 Fill-decay parameter (1/bp) range=0.1:3.0:0.1
# @param fee_bp float 1.0 One-side fee (bp) range=0.0:20.0:0.5
# @param adverse_bp float 1.0 Adverse selection budget (bp) range=0.0:20.0:0.5
# @param epsilon float 0.2 Minimum edge gate (bp) range=0.0:5.0:0.05
# @param order_qty float 0.01 Order quantity in base asset range=0.001:1.0:0.001
# @param q_cap float 1.0 Inventory scale range=0.1:10.0:0.1
# @param max_inventory float 1.5 Absolute max inventory range=0.1:10.0:0.1

def initialize(context):
    g.symbol = "Crypto:BTC/USDT@binance:spot"
    g.q_star = 0.0
    context.set_universe([g.symbol])
    context.subscribe(frequency="1m", fields=["close", "volume", "open", "high", "low"])
    context.set_warmup(5)
    context.set_metadata(direction_mode="long_short_neutral", strategy_family="market_making")


def _clip(v, lo, hi):
    return max(lo, min(hi, v))


def handle_data(context, data):
    sym = g.symbol
    bars = get_history(2, "1m", ["close", "open", "high", "low", "volume"], sym)
    if len(bars) < 2:
        return
    last = bars.iloc[-1]
    prev = bars.iloc[-2]
    mid = float(last["close"])
    if mid <= 0:
        return

    # Imbalance proxy (real deployment should use L2 bid/ask size)
    body = float(last["close"] - last["open"])
    rng = max(float(last["high"] - last["low"]), 1e-9)
    imb = _clip(body / rng, -1.0, 1.0)

    beta1 = float(context.params.get("beta1", 0.8))
    alpha_max = float(context.params.get("alpha_max", 2.0))
    alpha = _clip(beta1 * imb, -alpha_max, alpha_max)

    pos = get_position(sym)
    inv = float(getattr(pos, "amount", 0.0) or 0.0)
    q_cap = float(context.params.get("q_cap", 1.0))
    kappa = float(context.params.get("kappa", 1.5))
    k = float(context.params.get("k", 0.5))
    fee_bp = float(context.params.get("fee_bp", 1.0))
    adverse_bp = float(context.params.get("adverse_bp", 1.0))
    epsilon = float(context.params.get("epsilon", 0.2))
    order_qty = float(context.params.get("order_qty", 0.01))
    max_inventory = float(context.params.get("max_inventory", 1.5))

    x = (inv - g.q_star) / max(q_cap, 1e-9)
    z = order_qty / max(q_cap, 1e-9)
    h = (1.0 / max(k, 1e-9)) + fee_bp + adverse_bp + kappa * z / 2.0
    r = mid * (1.0 + (alpha - kappa * x) / 10000.0)
    bid = r - mid * h / 10000.0
    ask = r + mid * h / 10000.0

    d_b = 10000.0 * (mid - bid) / mid
    d_a = 10000.0 * (ask - mid) / mid
    g_b = d_b + alpha - fee_bp - adverse_bp - kappa * (x + z / 2.0)
    g_a = d_a - alpha - fee_bp - adverse_bp + kappa * (x - z / 2.0)

    # Inventory/risk gates
    if g_b >= epsilon and inv + order_qty <= max_inventory:
        order_limit(sym, order_qty, bid, side="buy", reason="mm_bid")
    if g_a >= epsilon and inv - order_qty >= 0.0:
        order_limit(sym, order_qty, ask, side="sell", reason="mm_ask")
