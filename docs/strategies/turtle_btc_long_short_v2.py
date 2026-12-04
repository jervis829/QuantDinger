"""
Turtle Trading for Crypto, long and short / Strategy API V2
===========================================================

Same Turtle core as ``turtle_btc_v2.py``, extended with the short side and a
moving-average regime gate. One net position per symbol, so the strategy is
declared ``one_way``: it can be long, flat, or short, never both at once.

Two things this changes, and what to expect from each
-----------------------------------------------------
1. **Short side** (``allow_short``). BTC spends its bear phases at -70% or worse
   and those are exactly where a long-only trend system gives everything back.
   Trading the breakdown is the single largest improvement available to the
   Turtle logic here. It is not free: short-side profit is smaller and choppier
   than long-side profit on a secularly rising asset, shorts pay funding on a
   perpetual (which Strategy API V2 does not model), and short squeezes produce
   the worst single trades in the run. Use ``allow_short=false`` to A/B it.

2. **Regime gate** (``regime_period``). This is the behaviour requested: above
   the average only longs are taken, below it only shorts. ``regime_period=0``
   disables the gate and you get the symmetric Turtle: long on an upper-channel
   breakout, short on a lower-channel breakdown, whatever the average says. Both
   are worth backtesting; they are different bets, not two settings of one bet.

3. **Regime exit** (``regime_exit``). Whether crossing the average *against* an
   open position closes it immediately, or whether the position is left to the
   Turtle exit (channel or 2N stop). This is the one genuinely open question in
   the design, so it is a parameter rather than a choice baked into the code:

   - ``true`` - the strategy flips sides with the average. It protects a long
     through the start of a bear market, but every whipsaw around the average
     costs a round trip *and* an immediate reversal, which in a range is death
     by a thousand fees.
   - ``false`` - the average only filters entries; exits stay Turtle. Fewer
     trades, but a long can survive until the 10-bar low actually breaks.

   Backtest both on the same window and compare trade count alongside return.

Position sizing, stops and pyramiding are unchanged from the long-only file:
one unit risks ``risk_per_unit`` of equity per ``atr_stop_mult * N`` move, the
stop never loosens, and a position may reach four units (``MAX_UNITS``).

What this will not do
---------------------
It will not beat buy-and-hold in every bull market. A 1x trend system with 2N
stops takes part of each leg; the compensation is that it is not down 75% in the
bear. Judge it on Calmar or Sharpe across a full cycle, not on bull-market CAGR
against the index.

Funding is not modelled: subtract it by hand before comparing a leveraged
``@swap`` result with spot. Signals read bar -2 and earlier only.
"""

# @param entry_period int 20 range=10:120:1
# @param exit_period int 10 range=5:60:1
# @param atr_stop_mult float 2.0 range=1:6:0.5
# @param risk_per_unit float 0.01 range=0.0025:0.03:0.0025
# @param regime_period int 200 range=0:300:10
# @param allow_short bool true
# @param regime_exit bool true
# @param pyramid_step float 0.0 range=0.0:2.0:0.25

# Constants on purpose: evolution samples eight declared parameters per source,
# and the eight above are worth more than these three. Full notional is 1.0;
# exposure above 1x comes from the backtest/deployment leverage setting.
ATR_PERIOD = 20
MAX_UNITS = 4
MAX_POSITION_PCT = 1.0


def initialize(context):
    g.symbol = "Crypto:BTC/USDT@swap"
    # Basket variant: list more symbols here; each gets its own position and
    # shares the same capital.
    #   context.set_universe(["Crypto:BTC/USDT@swap", "Crypto:ETH/USDT@swap"])
    context.set_universe([g.symbol])
    context.set_benchmark("Crypto:BTC/USDT@spot")
    context.subscribe(frequency="1d")
    # One net position that may be long or short.
    context.set_metadata(direction_mode="one_way")
    context.set_warmup(320)
    context.allow_leverage(max_leverage=3)
    g.book = {}


def _atr(highs, lows, closes, period):
    """Average true range of the last ``period`` completed bars."""
    finished = len(closes) - 1
    if finished < period + 1:
        return 0.0
    total = 0.0
    for index in range(finished - period, finished):
        total += max(
            highs[index] - lows[index],
            abs(highs[index] - closes[index - 1]),
            abs(lows[index] - closes[index - 1]),
        )
    return total / period


def _highest(values, period):
    window = values[-(period + 1):-1]
    return max(window) if window else 0.0


def _lowest(values, period):
    window = values[-(period + 1):-1]
    return min(window) if window else 0.0


def _average(values, period):
    window = values[-(period + 1):-1]
    return sum(window) / len(window) if window else 0.0


def _unit_target_pct(close, atr, atr_stop_mult, risk_per_unit, units):
    """Fraction of equity for ``units`` Turtle units, before the sign is applied."""
    stop_fraction = (atr_stop_mult * atr) / close
    if stop_fraction <= 0:
        return 0.0
    return max(0.0, min(MAX_POSITION_PCT, (risk_per_unit / stop_fraction) * units))


def _book_entry(symbol, side):
    book = g.book.get(symbol)
    if book is None or book.get("side") != side:
        book = {"side": side, "units": 0, "entry": 0.0, "stop": 0.0, "last_add": 0.0}
        g.book[symbol] = book
    return book


def _reset(book):
    book["side"] = ""
    book["units"] = 0
    book["entry"] = 0.0
    book["stop"] = 0.0
    book["last_add"] = 0.0


def handle_data(context, data):
    entry_period = int(context.params.get("entry_period", 20))
    exit_period = int(context.params.get("exit_period", 10))
    atr_stop_mult = float(context.params.get("atr_stop_mult", 2.0))
    risk_per_unit = float(context.params.get("risk_per_unit", 0.01))
    regime_period = int(context.params.get("regime_period", 200))
    allow_short = bool(context.params.get("allow_short", True))
    regime_exit = bool(context.params.get("regime_exit", True))
    pyramid_step = float(context.params.get("pyramid_step", 0.0))

    # Turtle only ever exits faster than it enters.
    if exit_period >= entry_period:
        return

    symbol = g.symbol
    required = max(entry_period, exit_period, ATR_PERIOD, regime_period) + 3
    bars = get_history(required, "1d", ["high", "low", "close"], symbol)
    if len(bars) < required:
        return

    highs = [float(value) for value in bars["high"]]
    lows = [float(value) for value in bars["low"]]
    closes = [float(value) for value in bars["close"]]

    close = closes[-1]
    atr = _atr(highs, lows, closes, ATR_PERIOD)
    if close <= 0 or atr <= 0:
        return

    entry_high = _highest(highs, entry_period)
    entry_low = _lowest(lows, entry_period)
    exit_high = _highest(highs, exit_period)
    exit_low = _lowest(lows, exit_period)

    # +1 above the average, -1 below it, 0 when the gate is disabled.
    regime = 0
    if regime_period > 0:
        regime_ma = _average(closes, regime_period)
        if regime_ma <= 0:
            return
        regime = 1 if close > regime_ma else -1

    amount = float(get_position(symbol).amount or 0.0)
    book = g.book.get(symbol) or {}

    if amount > 0:
        book = _book_entry(symbol, "long")
        stop_price = float(book["stop"] or 0.0)
        if (exit_low > 0 and close < exit_low) or (stop_price > 0 and close < stop_price) \
                or (regime_exit and regime < 0):
            reason = (
                "regime_flip" if regime_exit and regime < 0
                else "atr_stop" if stop_price > 0 and close < stop_price
                else "channel_exit"
            )
            order_target_percent(symbol, 0.0, reason="turtle_long_exit_" + reason)
            log.info("turtle long exit (%s) close=%.2f" % (reason, close))
            _reset(book)
            return
        if pyramid_step > 0 and int(book["units"]) < MAX_UNITS:
            if close >= float(book["last_add"] or 0.0) + pyramid_step * atr:
                units = int(book["units"]) + 1
                target = _unit_target_pct(close, atr, atr_stop_mult, risk_per_unit, units)
                if target > 0:
                    order_target_percent(symbol, target, reason="turtle_long_add")
                    book["units"] = units
                    book["last_add"] = close
                    book["stop"] = max(stop_price, close - atr_stop_mult * atr)
                    log.info("turtle long add unit %d close=%.2f" % (units, close))
        return

    if amount < 0:
        book = _book_entry(symbol, "short")
        stop_price = float(book["stop"] or 0.0)
        if (exit_high > 0 and close > exit_high) or (stop_price > 0 and close > stop_price) \
                or (regime_exit and regime > 0):
            reason = (
                "regime_flip" if regime_exit and regime > 0
                else "atr_stop" if stop_price > 0 and close > stop_price
                else "channel_exit"
            )
            order_target_percent(symbol, 0.0, reason="turtle_short_exit_" + reason)
            log.info("turtle short exit (%s) close=%.2f" % (reason, close))
            _reset(book)
            return
        if pyramid_step > 0 and int(book["units"]) < MAX_UNITS:
            if close <= float(book["last_add"] or 0.0) - pyramid_step * atr:
                units = int(book["units"]) + 1
                target = _unit_target_pct(close, atr, atr_stop_mult, risk_per_unit, units)
                if target > 0:
                    order_target_percent(symbol, -target, reason="turtle_short_add")
                    book["units"] = units
                    book["last_add"] = close
                    book["stop"] = min(stop_price, close + atr_stop_mult * atr)
                    log.info("turtle short add unit %d close=%.2f" % (units, close))
        return

    # Flat: the regime gate decides which breakout is allowed to trigger.
    if regime >= 0 and entry_high > 0 and close > entry_high:
        target = _unit_target_pct(close, atr, atr_stop_mult, risk_per_unit, 1)
        if target <= 0:
            return
        order_target_percent(symbol, target, reason="turtle_long_entry")
        book = _book_entry(symbol, "long")
        book["units"] = 1
        book["entry"] = close
        book["stop"] = close - atr_stop_mult * atr
        book["last_add"] = close
        log.info(
            "turtle long entry close=%.2f N=%.2f high=%.2f stop=%.2f target=%.3f"
            % (close, atr, entry_high, book["stop"], target)
        )
        return

    if allow_short and regime <= 0 and entry_low > 0 and close < entry_low:
        target = _unit_target_pct(close, atr, atr_stop_mult, risk_per_unit, 1)
        if target <= 0:
            return
        order_target_percent(symbol, -target, reason="turtle_short_entry")
        book = _book_entry(symbol, "short")
        book["units"] = 1
        book["entry"] = close
        book["stop"] = close + atr_stop_mult * atr
        book["last_add"] = close
        log.info(
            "turtle short entry close=%.2f N=%.2f low=%.2f stop=%.2f target=%.3f"
            % (close, atr, entry_low, book["stop"], target)
        )
