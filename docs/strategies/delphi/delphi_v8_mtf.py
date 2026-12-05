"""
Delphi VIII - three timeframes, one idea applied three times
===========================================================

The question this file answers is not "which indicator" but "does a decision
made at a slower clock survive being executed at a faster one". The bias comes
from the daily bar, the permission from the 4H bar, and the entry from a
pullback on the 1H bar. Nothing else is measured on a fourth clock.

    daily up    and 4H up    -> look for a long
    daily down  and 4H down  -> look for a short
    anything else            -> do nothing

`mtf_counter` = 1 relaxes the first two lines into "the 4H decides": daily up
with 4H down becomes a short, daily down with 4H up becomes a long. That is the
"或不做" branch of the design, so both readings are built in rather than guessed
at -- and the runner runs both, because a design that only works when the daily
is permitted to veto is a different strategy from one that only works when it
is not.

The entry
---------
A trend is not an entry. Waiting for the pullback is what turns a bias into a
price you can risk against: the stop goes just under the low the pullback made,
which is a level the market actually respected, not an arbitrary percentage.

    long:  the 1H close was below the fast EMA (a pullback), then closes back
           above it (企稳), and the dip was at least `mtf_pullback_atr` deep
    stop:  the lowest low of that dip, minus `mtf_stop_buffer_atr`

The depth filter is what stops a two-bar wobble from being called a pullback,
and it is expressed in ATRs so it means the same thing on BTC and on DOGE.

Size from the stop, not from a vol target
-----------------------------------------
`mtf_risk_frac` of equity is what a stopped-out trade costs, so

    notional = risk_frac * equity / stop_distance

and the stop distance is measured before the order, which is the whole point of
a structural stop. Two guards: a stop closer than `mtf_min_stop_atr` is noise
wearing a stop's clothes, and one wider than `mtf_max_stop_atr` is a broken bar
or a gap, not a trade.

Exit
----
The stop, or the bias disappearing. There is no take-profit and no trailing
stop: this design's winners are supposed to run until the 4H or the daily
disagrees, and every experiment on the older book said the exit width is not a
lever worth pulling.

What is not modelled
--------------------
Perpetual funding, margin and liquidation. A levered `@swap` run therefore
overstates a short-heavy result; subtract funding before believing it. Fills
are the next bar's open, so a stop measured at 1.5% can cost more than 1.5%.
"""

INSTRUMENT = "Crypto:BTC/USDT@swap"

HISTORY_BARS = 1600
WARMUP_BARS = 1500
LEVERAGE = 3
# Literal on purpose: the V2 contract refuses a top-level BinOp, and a
# strategy that fails to compile looks exactly like a strategy that never trades.
DAY_MS = 86400000
FOUR_H_MS = 14400000
DIAG_EVERY = 250

# @param mtf_fast int 20 Fast EMA period, applied on the daily, 4H and 1H clocks
# @param mtf_slow int 50 Slow EMA period, applied on the daily, 4H and 1H clocks
# @param mtf_counter int 0 range=0:1:1 Let the 4H decide alone, ignoring the daily veto
# @param mtf_enable_short int 1 range=0:1:1 Trade the mirrored down side
# @param mtf_pullback_atr float 0.5 Minimum pullback depth in 1H ATRs before an entry counts
# @param mtf_stop_buffer_atr float 0.3 Stop this many 1H ATRs under the pullback low
# @param mtf_min_stop_atr float 0.3 Reject entries whose stop is closer than this many 1H ATRs
# @param mtf_max_stop_atr float 3.0 Reject entries whose stop is wider than this many 1H ATRs
# @param mtf_risk_frac float 0.005 Equity risked per trade, which sets the position size
# @param mtf_max_gross float 1.0 Maximum notional as a fraction of equity
# @param mtf_atr_period int 24 1H bars in the ATR used for stops and depth
# @param mtf_cooldown_bars int 12 Bars to stay flat after an exit
# @param mtf_min_day_bars int 18 Drop a UTC day with fewer 1H bars than this
# @param trade_start str 2019-01-01 Signals are ignored before this UTC date (warm-up only)
# @param diag int 0 range=0:1:1 Log the gate counters at the end (1 = on)


def initialize(context):
    g.symbol = INSTRUMENT
    context.set_universe([g.symbol])
    context.set_benchmark(g.symbol)
    context.subscribe(frequency="1h")
    context.set_warmup(WARMUP_BARS)
    context.allow_leverage(max_leverage=LEVERAGE)
    # One net position, long or short, never both.
    context.set_metadata(direction_mode="one_way")
    g.st = {
        "last_ts": None,
        "prev_close": 0.0,
        "day_key": None,
        "day": [],
        "d_closes": [],
        "d_ema_fast": 0.0,
        "d_ema_slow": 0.0,
        "h4_key": None,
        "h4_high": 0.0,
        "h4_low": 0.0,
        "h4_close": 0.0,
        "h4_closes": [],
        "h4_ema_fast": 0.0,
        "h4_ema_slow": 0.0,
        "ema_1h_fast": 0.0,
        "trs": [],
        "pb_high": 0.0,
        "pb_low": 0.0,
        "side": "",
        "entry_px": 0.0,
        "stop_px": 0.0,
        "cooldown": 0,
        "diag": {
            "bars": 0,
            "warmup": 0,
            "bias_long": 0,
            "bias_short": 0,
            "bias_flat": 0,
            "pullback_seen": 0,
            "stop_band_reject": 0,
            "entries": 0,
            "stop_exit": 0,
            "bias_exit": 0,
            "cooldown_blocked": 0,
            "gross_capped": 0,
            "orders": 0,
            "no_equity": 0,
            "days_dropped": 0,
        },
    }


# --------------------------------------------------------------------- params
def _read_params(context):
    get = context.params.get
    fast = max(2, int(get("mtf_fast", 20)))
    slow = max(fast + 1, int(get("mtf_slow", 50)))
    return {
        "mtf_fast": fast,
        "mtf_slow": slow,
        "alpha_fast": 2.0 / (fast + 1.0),
        "alpha_slow": 2.0 / (slow + 1.0),
        "mtf_counter": int(get("mtf_counter", 0)),
        "mtf_enable_short": int(get("mtf_enable_short", 1)),
        "mtf_pullback_atr": float(get("mtf_pullback_atr", 0.5)),
        "mtf_stop_buffer_atr": float(get("mtf_stop_buffer_atr", 0.3)),
        "mtf_min_stop_atr": float(get("mtf_min_stop_atr", 0.3)),
        "mtf_max_stop_atr": float(get("mtf_max_stop_atr", 3.0)),
        "mtf_risk_frac": float(get("mtf_risk_frac", 0.005)),
        "mtf_max_gross": float(get("mtf_max_gross", 1.0)),
        "mtf_atr_period": max(2, int(get("mtf_atr_period", 24))),
        "mtf_cooldown_bars": max(0, int(get("mtf_cooldown_bars", 12))),
        "mtf_min_day_bars": max(1, int(get("mtf_min_day_bars", 18))),
        "trade_start": str(get("trade_start", "2019-01-01") or "2019-01-01"),
        "diag": int(get("diag", 0)),
    }


def _year_start_ms(year):
    days = 0
    for y in range(1970, int(year)):
        days += 366 if (y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)) else 365
    return days * DAY_MS


# ------------------------------------------------------------------ aggregation
def _close_day(st, p):
    """Turn the pending 1H bars of one UTC day into one completed daily candle."""
    day = st["day"]
    if not day:
        return
    if len(day) < p["mtf_min_day_bars"]:
        # A half-empty day is a data gap, not a quiet day; folding it in would
        # drag the daily EMA toward a close that never happened.
        st["diag"]["days_dropped"] += 1
        st["day"] = []
        return
    close = day[-1]
    st["d_closes"].append(close)
    if st["d_ema_fast"] == 0.0:
        st["d_ema_fast"] = close
        st["d_ema_slow"] = close
    else:
        st["d_ema_fast"] = p["alpha_fast"] * close + (1 - p["alpha_fast"]) * st["d_ema_fast"]
        st["d_ema_slow"] = p["alpha_slow"] * close + (1 - p["alpha_slow"]) * st["d_ema_slow"]
    st["day"] = []


def _roll_day(st, bar_ts, close, p):
    key = int(bar_ts) // DAY_MS
    if st["day_key"] is None:
        st["day_key"] = key
    elif key != st["day_key"]:
        _close_day(st, p)
        st["day_key"] = key
    st["day"].append(close)


def _close_4h(st, p):
    """Fold the pending 1H bars of one 4-hour bucket into a completed 4H close."""
    if st["h4_close"] <= 0.0:
        return
    close = st["h4_close"]
    st["h4_closes"].append(close)
    if st["h4_ema_fast"] == 0.0:
        st["h4_ema_fast"] = close
        st["h4_ema_slow"] = close
    else:
        st["h4_ema_fast"] = p["alpha_fast"] * close + (1 - p["alpha_fast"]) * st["h4_ema_fast"]
        st["h4_ema_slow"] = p["alpha_slow"] * close + (1 - p["alpha_slow"]) * st["h4_ema_slow"]
    st["h4_high"] = 0.0
    st["h4_low"] = 0.0
    st["h4_close"] = 0.0


def _roll_4h(st, bar_ts, high, low, close, p):
    key = int(bar_ts) // FOUR_H_MS
    if st["h4_key"] is None:
        st["h4_key"] = key
    elif key != st["h4_key"]:
        _close_4h(st, p)
        st["h4_key"] = key
    st["h4_high"] = high if st["h4_high"] == 0.0 else max(st["h4_high"], high)
    st["h4_low"] = low if st["h4_low"] == 0.0 else min(st["h4_low"], low)
    st["h4_close"] = close


def _atr(st, period):
    trs = st["trs"]
    if len(trs) < period:
        return 0.0
    return sum(trs[-period:]) / float(period)


def _trend(closes, ema_fast, ema_slow):
    """(up, down) for one clock: price and a stack of two averages must agree."""
    if not closes or ema_fast <= 0.0 or ema_slow <= 0.0:
        return False, False
    close = closes[-1]
    up = close > ema_slow and ema_fast > ema_slow
    down = close < ema_slow and ema_fast < ema_slow
    return up, down


# ---------------------------------------------------------------------- sizing
def _equity(context):
    # No getattr: the V2 contract validates global call names against an
    # allowlist, and plain attribute access inside a try is both allowed and
    # clearer about what can be missing.
    try:
        portfolio = context.portfolio
        return float(portfolio.total_value or 0.0)
    except (AttributeError, TypeError, ValueError):
        return 0.0


def _size(equity, close, stop_distance, p, st):
    """Notional from the distance to the stop -- the only number known up front."""
    if equity <= 0.0 or close <= 0.0 or stop_distance <= 0.0:
        return 0.0
    stop_frac = stop_distance / close
    if stop_frac <= 0.0:
        return 0.0
    notional_frac = p["mtf_risk_frac"] / stop_frac
    if notional_frac > p["mtf_max_gross"]:
        notional_frac = p["mtf_max_gross"]
        st["diag"]["gross_capped"] += 1
    return notional_frac * equity / close


# ------------------------------------------------------------------ the engine
def handle_data(context, data):
    p = _read_params(context)
    st = g.st
    symbol = g.symbol

    bars = get_history(HISTORY_BARS, "1h", ["high", "low", "close"], symbol)
    if len(bars) < 130:
        return
    ts = int(bars.index[-1].value // 1000000)  # ns -> ms
    if st["last_ts"] == ts:
        return
    st["last_ts"] = ts
    st["diag"]["bars"] += 1

    highs = bars["high"].to_numpy(dtype=float, copy=False)
    lows = bars["low"].to_numpy(dtype=float, copy=False)
    closes = bars["close"].to_numpy(dtype=float, copy=False)
    high, low, close = highs[-1], lows[-1], closes[-1]
    if close <= 0:
        return

    # --- clocks ---------------------------------------------------------
    _roll_day(st, ts, close, p)
    _roll_4h(st, ts, high, low, close, p)

    alpha_fast = p["alpha_fast"]
    st["ema_1h_fast"] = close if st["ema_1h_fast"] == 0.0 else (
        alpha_fast * close + (1 - alpha_fast) * st["ema_1h_fast"]
    )
    prev_close = st["prev_close"]
    if prev_close > 0.0:
        st["trs"].append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
        if len(st["trs"]) > 400:
            del st["trs"][:-400]
    st["prev_close"] = close

    if len(st["d_closes"]) < p["mtf_slow"] // 2 or len(st["h4_closes"]) < p["mtf_slow"] // 2:
        st["diag"]["warmup"] += 1
        return
    atr = _atr(st, p["mtf_atr_period"])
    if atr <= 0.0:
        st["diag"]["warmup"] += 1
        return

    start_ts = _year_start_ms(int(str(p["trade_start"])[:4]))
    if ts < start_ts:
        st["diag"]["warmup"] += 1
        return

    # --- bias -----------------------------------------------------------
    d_up, d_dn = _trend(st["d_closes"], st["d_ema_fast"], st["d_ema_slow"])
    h4_up, h4_dn = _trend(st["h4_closes"], st["h4_ema_fast"], st["h4_ema_slow"])
    if p["mtf_counter"]:
        # "跟随 4H"：日线不再否决方向
        bias_long = h4_up
        bias_short = h4_dn and p["mtf_enable_short"]
    else:
        bias_long = d_up and h4_up
        bias_short = d_dn and h4_dn and p["mtf_enable_short"]
    if bias_long:
        st["diag"]["bias_long"] += 1
    elif bias_short:
        st["diag"]["bias_short"] += 1
    else:
        st["diag"]["bias_flat"] += 1

    if st["cooldown"] > 0:
        st["cooldown"] -= 1
        if st["cooldown"] > 0:
            st["diag"]["cooldown_blocked"] += 1
            bias_long = bias_short = False

    ema_1h = st["ema_1h_fast"]
    equity = _equity(context)
    if equity <= 0.0:
        st["diag"]["no_equity"] += 1

    # --- exits first: a position must be closable on the bar that hits the stop
    if st["side"]:
        breach = (st["side"] == "long" and close < st["stop_px"]) or (
            st["side"] == "short" and close > st["stop_px"]
        )
        lost = (st["side"] == "long" and not bias_long) or (
            st["side"] == "short" and not bias_short
        )
        if breach or lost:
            if breach:
                st["diag"]["stop_exit"] += 1
            else:
                st["diag"]["bias_exit"] += 1
            st["diag"]["orders"] += 1
            order_target(symbol, 0.0, reason="mtf_stop" if breach else "mtf_bias")
            st["side"] = ""
            st["entry_px"] = 0.0
            st["stop_px"] = 0.0
            st["cooldown"] = p["mtf_cooldown_bars"]
            st["pb_high"] = 0.0
            st["pb_low"] = 0.0
            return

    # --- pullback bookkeeping -------------------------------------------
    # pb_high is the high of the leg that a pullback would be measured against;
    # pb_low is the low of the dip. Both reset when the bias is lost, so a
    # pullback from three weeks ago is never the reference for today's entry.
    if not bias_long and not bias_short:
        st["pb_high"] = 0.0
        st["pb_low"] = 0.0
        return

    want_long = bias_long
    if want_long:
        if close > ema_1h:
            if st["pb_low"] > 0.0:
                depth = st["pb_high"] - st["pb_low"] if st["pb_high"] > 0.0 else 0.0
                if depth >= p["mtf_pullback_atr"] * atr:
                    st["diag"]["pullback_seen"] += 1
                    stop_px = st["pb_low"] - p["mtf_stop_buffer_atr"] * atr
                    _enter(context, st, p, symbol, "long", close, stop_px, atr, equity)
                    st["pb_high"] = 0.0
                    st["pb_low"] = 0.0
                    return
            if st["pb_high"] < high:
                st["pb_high"] = high
            st["pb_low"] = 0.0
        else:
            if st["pb_high"] <= 0.0:
                st["pb_high"] = high
            st["pb_low"] = low if st["pb_low"] == 0.0 else min(st["pb_low"], low)
        return

    if close < ema_1h:
        if st["pb_high"] > 0.0:
            depth = st["pb_high"] - st["pb_low"] if st["pb_low"] > 0.0 else 0.0
            if depth >= p["mtf_pullback_atr"] * atr:
                st["diag"]["pullback_seen"] += 1
                stop_px = st["pb_low"] + p["mtf_stop_buffer_atr"] * atr
                _enter(context, st, p, symbol, "short", close, stop_px, atr, equity)
                st["pb_high"] = 0.0
                st["pb_low"] = 0.0
                return
        if st["pb_low"] == 0.0 or low < st["pb_low"]:
            st["pb_low"] = low
        st["pb_high"] = 0.0
    else:
        if st["pb_low"] <= 0.0:
            st["pb_low"] = low
        st["pb_high"] = high if st["pb_high"] == 0.0 else max(st["pb_high"], high)


def _enter(context, st, p, symbol, side, close, stop_px, atr, equity):
    """One entry, all of its guards, and the order that follows from them."""
    if side == "long":
        distance = close - stop_px
    else:
        distance = stop_px - close
    if distance <= 0.0:
        return
    if distance < p["mtf_min_stop_atr"] * atr or distance > p["mtf_max_stop_atr"] * atr:
        # A stop inside the noise band, or one wider than the bar structure can
        # justify, is not a trade with a known risk -- it is a trade with an
        # unknown one dressed up as a known one.
        st["diag"]["stop_band_reject"] += 1
        return
    if equity <= 0.0:
        st["diag"]["no_equity"] += 1
        return
    quantity = _size(equity, close, distance, p, st)
    if quantity <= 0.0:
        return
    st["diag"]["orders"] += 1
    st["diag"]["entries"] += 1
    order_target(symbol, quantity if side == "long" else -quantity, reason="mtf_entry")
    st["side"] = side
    st["entry_px"] = close
    st["stop_px"] = stop_px
    st["pb_high"] = 0.0
    st["pb_low"] = 0.0


def after_trading_end(context, data):
    """Emit the gate counters on request: which gate is stopping the book."""
    p = _read_params(context)
    if not p["diag"]:
        return
    diag = g.st["diag"]
    if diag["bars"] == 0 or diag["bars"] % DIAG_EVERY:
        return
    log.info("[diag] " + " ".join("%s=%d" % (key, diag[key]) for key in diag.keys()))
