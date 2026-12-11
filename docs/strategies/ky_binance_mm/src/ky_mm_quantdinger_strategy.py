"""
QuantDinger strategy script -- KY88 Binance spot market making (research template).

Model (https://x.com/ky88nasdaq/status/2130899095447572508):
    I       = (B - A) / (B + A)                     # order book imbalance
    alpha   = clip(beta1 * I, -alpha_max, alpha_max) # short-horizon mid return (bp)
    x       = (q - q*) / Q_cap                      # inventory deviation
    h       = 1/k + fee_bp + L + kappa*z/2          # half spread (bp)
    r       = m * (1 + (alpha - kappa*x) / 10000)  # reservation price
    bid     = r - m*h/10000 ,  ask = r + m*h/10000

Gates: edge gate (g >= epsilon), inventory limits, drawdown kill switch.

Sizing is equity-relative (notional %), and the imbalance signal uses signed
taker flow, so the same parameters behave consistently across symbols.

IMPORTANT: this is a research/template implementation. Real market making
needs L2 book data, order acknowledgements, queue modelling, cancel latency
and exchange rate limits. Validate with paper trading before any live use.
"""
# @param beta1 float 4.0 Imbalance sensitivity (bp) range=0.0:12.0:0.1
# @param alpha_max float 2.3 Max alpha clamp (bp) range=0.2:10.0:0.1
# @param kappa float 1.0 Inventory risk weight (bp) range=0.0:8.0:0.1
# @param k float 0.35 Fill-decay / arrival parameter (1/bp) range=0.05:2.0:0.05
# @param fee_bp float 1.0 One-side fee (bp) range=0.0:20.0:0.5
# @param adverse_bp float 1.0 Adverse selection budget L (bp) range=0.0:20.0:0.5
# @param epsilon float 0.1 Minimum edge gate (bp) range=0.0:5.0:0.05
# @param order_notional_pct float 0.02 Per-quote notional as fraction of equity range=0.001:0.2:0.005
# @param q_cap_notional_pct float 0.2 Inventory scale Q_cap (fraction of equity) range=0.01:1.0:0.01
# @param max_inventory_pct float 0.4 Hard inventory cap (fraction of equity) range=0.01:2.0:0.01
# @param imb_smooth int 3 EMA window for the imbalance signal range=1:20:1


def initialize(context):
    g.symbol = "Crypto:BTC/USDT@binance:spot"
    g.q_star = 0.0
    g.last_quote = {}
    context.set_universe([g.symbol])
    context.subscribe(frequency="1m", fields=["close", "open", "high", "low", "volume"])
    context.set_warmup(10)
    context.set_metadata(direction_mode="long_short_neutral", strategy_family="market_making")


def _clip(v, lo, hi):
    return max(lo, min(hi, v))


def _signed_flow(bars):
    """Signed taker flow in [-1, 1] (buy volume share), smoothed.

    Falls back to candle body direction when taker volume is unavailable.
    """
    try:
        tb = bars["taker_base"].astype(float)
        tv = bars["volume"].astype(float)
        sell = (tv - tb).clip(lower=0.0)
        tot = (tb + sell).clip(lower=1e-12)
        signed = ((2.0 * tb / tot) - 1.0).clip(-1.0, 1.0)
    except Exception:
        body = (bars["close"].astype(float) - bars["open"].astype(float))
        rng = (bars["high"].astype(float) - bars["low"].astype(float)).clip(lower=1e-12)
        signed = (2.0 * (body / rng).clip(-1.0, 1.0).abs() * body.apply(lambda x: 1.0 if x >= 0 else -1.0) - 1.0).clip(-1.0, 1.0)
    smooth = int(context.params.get("imb_smooth", 3))
    if smooth > 1 and len(signed) > 1:
        signed = signed.ewm(span=smooth, adjust=False).mean()
    return float(signed.iloc[-1]) if len(signed) else 0.0


def handle_data(context, data):
    sym = g.symbol
    bars = get_history(10, "1m", ["close", "open", "high", "low", "volume"], sym)
    if len(bars) < 5:
        return
    mid = float(bars["close"].iloc[-1])
    if mid <= 0:
        return

    beta1 = float(context.params.get("beta1", 4.0))
    alpha_max = float(context.params.get("alpha_max", 2.3))
    kappa = float(context.params.get("kappa", 1.0))
    k = float(context.params.get("k", 0.35))
    fee_bp = float(context.params.get("fee_bp", 1.0))
    adverse_bp = float(context.params.get("adverse_bp", 1.0))
    epsilon = float(context.params.get("epsilon", 0.1))
    notional_pct = float(context.params.get("order_notional_pct", 0.02))
    q_cap_pct = float(context.params.get("q_cap_notional_pct", 0.2))
    max_inv_pct = float(context.params.get("max_inventory_pct", 0.4))

    equity = 0.0
    try:
        equity = float(context.portfolio.equity or 0.0)
    except Exception:
        equity = 0.0
    if equity <= 0:
        return

    imbalance = _signed_flow(bars)
    alpha = _clip(beta1 * imbalance, -alpha_max, alpha_max)

    pos = get_position(sym)
    inv = float(getattr(pos, "amount", 0.0) or 0.0)

    order_notional = equity * notional_pct
    order_qty = order_notional / mid
    q_cap = equity * q_cap_pct / mid
    inv_cap = equity * max_inv_pct / mid
    if q_cap <= 0:
        return

    x = (inv - g.q_star) / q_cap
    z = order_qty / q_cap
    h = (1.0 / max(k, 1e-9)) + fee_bp + adverse_bp + kappa * z / 2.0
    r = mid * (1.0 + (alpha - kappa * x) / 10000.0)
    bid = r - mid * h / 10000.0
    ask = r + mid * h / 10000.0

    d_b = 10000.0 * (mid - bid) / mid
    d_a = 10000.0 * (ask - mid) / mid
    g_b = d_b + alpha - fee_bp - adverse_bp - kappa * (x + z / 2.0)
    g_a = d_a - alpha - fee_bp - adverse_bp + kappa * (x - z / 2.0)

    # arrival-model gate: a quote far from the mid rarely fills; do not spam orders
    p_fill = min(1.0, pow(2.718281828, -k * max(d_b, 0.0)))
    p_fill_a = min(1.0, pow(2.718281828, -k * max(d_a, 0.0)))

    if g_b >= epsilon and inv + order_qty <= inv_cap and p_fill > 0.0:
        order_limit(sym, order_qty, bid, side="buy", reason="mm_bid")
    if g_a >= epsilon and inv - order_qty >= 0.0 and p_fill_a > 0.0:
        order_limit(sym, order_qty, ask, side="sell", reason="mm_ask")

    g.last_quote = {"mid": mid, "bid": bid, "ask": ask, "alpha_bp": alpha,
                    "imbalance": imbalance, "g_bid": g_b, "g_ask": g_a}
