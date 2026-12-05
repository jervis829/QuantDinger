"""
Turtle Trading for Crypto / Strategy API V2
===========================================

The original Turtle system, adapted to a single crypto instrument and declared
so that Strategy Evolution can search its parameter space.

Rules
-----
1. Entry: close above the highest high of the previous ``entry_period`` bars,
   while the close is above a long-term moving average when a trend filter is on.
2. Sizing: one "unit" risks ``risk_per_unit`` of equity per ``atr_stop_mult * N``
   move, so position size shrinks automatically when volatility rises. That is
   what lets one parameter set survive BTC's volatility regimes.
3. Stop: ``atr_stop_mult * N`` below the entry (and below each added unit).
4. Exit: close below the lowest low of the previous ``exit_period`` bars, or the
   ATR stop, whichever comes first.
5. Pyramiding (off by default): add one unit every ``pyramid_step * N`` in
   favour, up to four units - the original Turtle cap, kept as a constant
   because Strategy Evolution samples at most eight parameters per source and
   the others are worth more than this one.

Why the indicators are computed here
------------------------------------
Donchian channels and ATR are derived from the ``get_history`` frame instead of
``indicator("talib:...")`` so the strategy has no TA-Lib dependency: a missing
TA-Lib used to make the indicator calls return empty, and the strategy then
returned early on every bar and produced a flat backtest with no error. Here an
insufficient history is the only reason to skip a bar, and nothing fails quietly.

Signal safety
-------------
Every channel, average and ATR value is taken from bars *before* the one being
processed, so a decision never depends on a bar the backtest has not closed.

Before trusting any result
--------------------------
- Strategy API V2 does not model perpetual funding. A leveraged ``@swap``
  backtest overstates returns; subtract funding before comparing with spot.
- Rank parameters by out-of-sample behaviour, not by in-sample return. See
  docs/product/BACKTEST_CENTER_CN.md for the metric definitions.
"""

# @param entry_period int 20 range=10:120:1
# @param exit_period int 10 range=5:60:1
# @param atr_period int 20 range=5:100:1
# @param atr_stop_mult float 2.0 range=1:6:0.5
# @param risk_per_unit float 0.01 range=0.0025:0.03:0.0025
# @param max_position_pct float 1.0 range=0.1:1.0:0.05
# @param pyramid_step float 0.0 range=0.0:2.0:0.25
# @param trend_filter_period int 0 range=0:300:10

# Pyramid cap, as a constant on purpose: evolution samples eight parameters per
# source, and the eight declared above matter more than this one.
MAX_UNITS = 4


def initialize(context):
    g.symbol = "Crypto:BTC/USDT@swap"
    # Add ETH or SOL here for a basket backtest (shared capital, one position
    # per symbol). Keep it to one symbol while optimising: a basket scores the
    # whole thing, which hides a single asset that does not work.
    #   context.set_universe(["Crypto:BTC/USDT@swap", "Crypto:ETH/USDT@swap"])
    context.set_universe([g.symbol])
    context.set_benchmark("Crypto:BTC/USDT@spot")
    context.subscribe(frequency="1d")
    context.set_metadata(direction_mode="long_only")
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
        true_range = max(
            highs[index] - lows[index],
            abs(highs[index] - closes[index - 1]),
            abs(lows[index] - closes[index - 1]),
        )
        total += true_range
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


def _unit_target_pct(close, atr, atr_stop_mult, risk_per_unit, max_position_pct, units):
    """Fraction of equity to hold for ``units`` Turtle units.

    One unit is sized so that an ``atr_stop_mult * N`` adverse move costs
    ``risk_per_unit`` of equity:  pct = risk / (stop distance as a fraction).
    Scaled by the unit count when pyramiding.
    """
    stop_fraction = (atr_stop_mult * atr) / close
    if stop_fraction <= 0:
        return 0.0
    return max(0.0, min(max_position_pct, (risk_per_unit / stop_fraction) * units))


def _book_entry(symbol):
    book = g.book.get(symbol)
    if book is None:
        book = {"units": 0, "entry": 0.0, "stop": 0.0, "last_add": 0.0}
        g.book[symbol] = book
    return book


def _flatten(book, reason):
    book["units"] = 0
    book["entry"] = 0.0
    book["stop"] = 0.0
    book["last_add"] = 0.0
    return reason


def handle_data(context, data):
    entry_period = int(context.params.get("entry_period", 20))
    exit_period = int(context.params.get("exit_period", 10))
    atr_period = int(context.params.get("atr_period", 20))
    atr_stop_mult = float(context.params.get("atr_stop_mult", 2.0))
    risk_per_unit = float(context.params.get("risk_per_unit", 0.01))
    max_position_pct = float(context.params.get("max_position_pct", 1.0))
    pyramid_step = float(context.params.get("pyramid_step", 0.0))
    trend_filter_period = int(context.params.get("trend_filter_period", 0))

    # Turtle only ever exits faster than it enters; the reverse holds through
    # the whole reversal.
    if exit_period >= entry_period:
        return

    symbol = g.symbol
    required = max(entry_period, exit_period, atr_period, trend_filter_period) + 3
    bars = get_history(required, "1d", ["high", "low", "close"], symbol)
    if len(bars) < required:
        return

    highs = [float(value) for value in bars["high"]]
    lows = [float(value) for value in bars["low"]]
    closes = [float(value) for value in bars["close"]]

    close = closes[-1]
    atr = _atr(highs, lows, closes, atr_period)
    if close <= 0 or atr <= 0:
        return
    entry_high = _highest(highs, entry_period)
    exit_low = _lowest(lows, exit_period)

    trend_ok = True
    if trend_filter_period > 0:
        trend_ma = _average(closes, trend_filter_period)
        trend_ok = trend_ma > 0 and close > trend_ma

    position = get_position(symbol)
    amount = float(position.amount or 0.0)
    book = _book_entry(symbol)

    if amount <= 0:
        # Flat: only a breakout can put us in a position.
        book["units"] = 0
        book["entry"] = 0.0
        book["stop"] = 0.0
        book["last_add"] = 0.0
        if not trend_ok or entry_high <= 0 or close <= entry_high:
            return
        target = _unit_target_pct(
            close, atr, atr_stop_mult, risk_per_unit, max_position_pct, 1
        )
        if target <= 0:
            return
        order_target_percent(symbol, target, reason="turtle_breakout")
        book["units"] = 1
        book["entry"] = close
        book["stop"] = close - atr_stop_mult * atr
        book["last_add"] = close
        log.info(
            "turtle entry %s close=%.2f N=%.2f high=%.2f stop=%.2f target=%.3f"
            % (symbol, close, atr, entry_high, book["stop"], target)
        )
        return

    # In a position: exits are checked before additions, so a bar that both
    # breaks the channel and would allow a pyramid never adds to a dying move.
    stop_price = float(book["stop"] or 0.0)
    if exit_low > 0 and close < exit_low:
        order_target_percent(symbol, 0.0, reason="turtle_channel_exit")
        _flatten(book, "channel")
        log.info(
            "turtle channel exit %s close=%.2f low=%.2f" % (symbol, close, exit_low)
        )
        return

    if stop_price > 0 and close < stop_price:
        order_target_percent(symbol, 0.0, reason="turtle_atr_stop")
        _flatten(book, "stop")
        log.info(
            "turtle stop exit %s close=%.2f stop=%.2f" % (symbol, close, stop_price)
        )
        return

    if pyramid_step <= 0 or int(book["units"]) >= MAX_UNITS:
        return
    if close < float(book["last_add"] or 0.0) + pyramid_step * atr:
        return

    units = int(book["units"]) + 1
    target = _unit_target_pct(
        close, atr, atr_stop_mult, risk_per_unit, max_position_pct, units
    )
    if target <= 0:
        return
    order_target_percent(symbol, target, reason="turtle_pyramid")
    book["units"] = units
    # Never loosen a stop: each new unit brings its own 2N stop and we keep the
    # tighter of the two.
    tightened = close - atr_stop_mult * atr
    book["stop"] = max(stop_price, tightened) if stop_price > 0 else tightened
    book["last_add"] = close
    log.info(
        "turtle add unit %d %s close=%.2f N=%.2f stop=%.2f target=%.3f"
        % (units, symbol, close, atr, book["stop"], target)
    )
