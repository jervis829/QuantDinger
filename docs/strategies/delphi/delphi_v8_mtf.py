"""
Delphi VIII v2 -- implements STRATEGY_MTF_SPEC.md v2
==================================================

Four layers, each answering exactly one question. The whole file is arranged in
that order, because the previous version failed by letting one layer answer two:

    daily   permits?   EMA20 > EMA50 and close > EMA50, on completed bars
    4H      where?     trend intact (EMA20 > EMA50, close > EMA50) and price has
                       retraced 0.5-2.0 4H-ATRs from the leg extreme
    1H      when?      close reclaims the 1H EMA20
    4H      wrong?     the stop goes behind the pullback segment's extreme,
                       +/- 0.3 4H-ATRs (0.45 on the short side)

Why the stop is 4H and not 1H
-----------------------------
The thesis is a 4H thesis: "the 4H trend is intact and price came back to it".
A stop at the 1H low is the noise extreme of that pullback, not its invalidation
point, so price can take it out without the premise changing -- repeatedly. The
previous version did exactly that and bled through streaks of small losses.

The wider stop also fixes the arithmetic: distance goes from ~1% to ~2.2%, so
round-trip cost falls from 17.5% of R to 6-8%, and 1R becomes half a week
instead of one day of noise.

Exit shape
----------
    1. close through the stop            (the premise was wrong)
    2. daily or 4H no longer agrees      (the premise is gone, stop never hit)
    3. +2R: half off, rest to break-even (see below)
    4. trail the rest behind confirmed 4H swings, tightening only

The partial sits at 2R, not 1R: at a 40% win rate break-even needs W = 1.89R, and
banking half at 1R caps W at 0.5*1 + 0.5*X, which needs X = 2.8R to survive.
At 2R it needs 1.77R, which a 4H structure trail can actually deliver. 2R also
happens to land near the prior leg extreme, which is the first level that
actually resists.

What this file does not do
--------------------------
The portfolio caps (3 concurrent, 2% total risk, half-size for the second and
third same-direction position) are a live-trading rule. The local backtest runs
one symbol at a time, so there is nothing to cap. They are in the spec, not here.

Perpetual funding, margin and liquidation are not modelled. A levered @swap run
overstates a long-heavy result by roughly 2%/year at this exposure.
"""

INSTRUMENT = "Crypto:BTC/USDT@swap"

HISTORY_BARS = 1600
WARMUP_BARS = 1500
LEVERAGE = 3
# Literals on purpose: the V2 contract refuses a top-level BinOp, and a strategy
# that fails to compile looks exactly like a strategy that never trades.
DAY_MS = 86400000
FOUR_H_MS = 14400000
DIAG_EVERY = 250

# @param mtf_fast int 20 Fast EMA period on all three clocks
# @param mtf_slow int 50 Slow EMA period on all three clocks
# @param mtf_depth_min float 0.5 Pullback must reach this many 4H ATRs to count
# @param mtf_depth_max float 2.0 Deeper than this is a knife, not a pullback
# @param mtf_zone_bars int 12 4H bars a pullback zone stays valid
# @param mtf_atr4h_period int 24 4H bars in the ATR used for depth and stops
# @param mtf_buffer_atr float 0.3 Long stop buffer, in 4H ATRs
# @param mtf_short_buffer_atr float 0.45 Short stop buffer: wicks up, not down
# @param mtf_min_stop_pct float 0.01 Reject a stop closer than this fraction of price
# @param mtf_max_stop_atr float 3.0 Reject a stop wider than this many 4H ATRs
# @param mtf_enable_short int 1 range=0:1:1 Trade the mirrored down side
# @param mtf_partial_at_r float 2.0 Take part of the position off at this many R (0 = never)
# @param mtf_partial_frac float 0.5 Fraction banked there; the rest trails 4H structure
# @param mtf_risk_frac float 0.005 Equity risked per trade, which sets the position size
# @param mtf_max_gross float 1.0 Maximum notional as a fraction of equity
# @param mtf_cooldown_bars int 6 Bars to stay flat after an exit
# @param mtf_max_entries_per_leg int 2 Entries allowed inside one 4H leg
# @param mtf_scale_1h int 0 range=0:1:1 Measure depth and stop on the 1H clock (scale experiment)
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
        "h4_highs": [],
        "h4_lows": [],
        "h4_trs": [],
        "h4_last_close": 0.0,
        "h4_ema_fast": 0.0,
        "h4_ema_slow": 0.0,
        "h4_swing_low": 0.0,
        "h4_swing_high": 0.0,
        "leg_side": "",
        "leg_ext": 0.0,
        "leg_opp": 0.0,
        "leg_zone_bars": 0,
        "leg_entries": 0,
        "leg_locked": False,
        "h1_ext": 0.0,
        "h1_opp": 0.0,
        "h1_ext_ref": 0.0,
        "ema_1h_fast": 0.0,
        "side": "",
        "entry_px": 0.0,
        "stop_px": 0.0,
        "r_dist": 0.0,
        "partial_done": False,
        "cooldown": 0,
        "diag": {
            "bars": 0,
            "warmup": 0,
            "bias_long": 0,
            "bias_short": 0,
            "bias_flat": 0,
            "zone_open": 0,
            "zone_expired": 0,
            "depth_shallow": 0,
            "depth_deep": 0,
            "trigger_hold": 0,
            "entries": 0,
            "stop_band_reject": 0,
            "leg_cap_blocked": 0,
            "cooldown_blocked": 0,
            "stop_exit": 0,
            "bias_exit": 0,
            "partials": 0,
            "trail_raises": 0,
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
        "mtf_depth_min": float(get("mtf_depth_min", 0.5)),
        "mtf_depth_max": float(get("mtf_depth_max", 2.0)),
        "mtf_zone_bars": max(1, int(get("mtf_zone_bars", 12))),
        "mtf_atr4h_period": max(2, int(get("mtf_atr4h_period", 24))),
        "mtf_buffer_atr": float(get("mtf_buffer_atr", 0.3)),
        "mtf_short_buffer_atr": float(get("mtf_short_buffer_atr", 0.45)),
        "mtf_min_stop_pct": float(get("mtf_min_stop_pct", 0.01)),
        "mtf_max_stop_atr": float(get("mtf_max_stop_atr", 3.0)),
        "mtf_enable_short": int(get("mtf_enable_short", 1)),
        "mtf_partial_at_r": float(get("mtf_partial_at_r", 2.0)),
        "mtf_partial_frac": min(0.9, max(0.05, float(get("mtf_partial_frac", 0.5)))),
        "mtf_risk_frac": float(get("mtf_risk_frac", 0.005)),
        "mtf_max_gross": float(get("mtf_max_gross", 1.0)),
        "mtf_cooldown_bars": max(0, int(get("mtf_cooldown_bars", 6))),
        "mtf_max_entries_per_leg": max(1, int(get("mtf_max_entries_per_leg", 2))),
        "mtf_scale_1h": int(get("mtf_scale_1h", 0)),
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


def _scan_swings(st):
    """Last confirmed 4H swing, one bar either side.

    A pivot needs the bar after it to exist, so this only ever reports structure
    that was already true on the previous close -- which is the only kind a stop
    may be placed behind.
    """
    lows = st["h4_lows"]
    highs = st["h4_highs"]
    if len(lows) < 3:
        return
    if lows[-2] < lows[-3] and lows[-2] < lows[-1]:
        st["h4_swing_low"] = lows[-2]
    if highs[-2] > highs[-3] and highs[-2] > highs[-1]:
        st["h4_swing_high"] = highs[-2]


def _leg_update(st, high, low):
    """Track the leg extreme and the pullback segment that followed it.

    `leg_ext` is the highest high since the 4H stack turned up; `leg_opp` is the
    lowest low since that high. The distance between them, in 4H ATRs, is the
    pullback depth -- and it is measured from the leg high, never from a 1H
    swing, or a 5% 4H decline hands you a dozen separate "qualified" dips.
    """
    closes = st["h4_closes"]
    if not closes:
        return
    up = st["h4_ema_fast"] > st["h4_ema_slow"] and closes[-1] > st["h4_ema_slow"]
    dn = st["h4_ema_fast"] < st["h4_ema_slow"] and closes[-1] < st["h4_ema_slow"]
    if up:
        if st["leg_side"] != "long":
            st["leg_side"] = "long"
            st["leg_ext"] = high
            st["leg_opp"] = low
            st["leg_zone_bars"] = 0
            st["leg_entries"] = 0
            st["leg_locked"] = False
        elif high > st["leg_ext"]:
            st["leg_ext"] = high
            st["leg_opp"] = low
        elif low < st["leg_opp"]:
            st["leg_opp"] = low
        return
    if dn:
        if st["leg_side"] != "short":
            st["leg_side"] = "short"
            st["leg_ext"] = low
            st["leg_opp"] = high
            st["leg_zone_bars"] = 0
            st["leg_entries"] = 0
            st["leg_locked"] = False
        elif low < st["leg_ext"]:
            st["leg_ext"] = low
            st["leg_opp"] = high
        elif high > st["leg_opp"]:
            st["leg_opp"] = high
        return
    # Neither side holds: the 4H premise is gone, and a new leg starts whenever
    # the stack re-forms. Old extremes must not leak into it.
    st["leg_side"] = ""
    st["leg_ext"] = 0.0
    st["leg_opp"] = 0.0
    st["leg_zone_bars"] = 0
    st["leg_entries"] = 0
    st["leg_locked"] = False


def _close_4h(st, p):
    """Fold the pending 1H bars of one 4-hour bucket into a completed 4H bar."""
    if st["h4_close"] <= 0.0:
        return
    close = st["h4_close"]
    high = st["h4_high"]
    low = st["h4_low"]
    prev = st["h4_last_close"]
    if prev > 0.0:
        st["h4_trs"].append(max(high - low, abs(high - prev), abs(low - prev)))
        if len(st["h4_trs"]) > 400:
            del st["h4_trs"][:-400]
    st["h4_last_close"] = close
    st["h4_closes"].append(close)
    st["h4_highs"].append(high)
    st["h4_lows"].append(low)
    if len(st["h4_closes"]) > 400:
        del st["h4_closes"][:-400]
        del st["h4_highs"][:-400]
        del st["h4_lows"][:-400]
    if st["h4_ema_fast"] == 0.0:
        st["h4_ema_fast"] = close
        st["h4_ema_slow"] = close
    else:
        st["h4_ema_fast"] = p["alpha_fast"] * close + (1 - p["alpha_fast"]) * st["h4_ema_fast"]
        st["h4_ema_slow"] = p["alpha_slow"] * close + (1 - p["alpha_slow"]) * st["h4_ema_slow"]
    _scan_swings(st)
    _leg_update(st, high, low)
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


def _atr4h(st, period):
    trs = st["h4_trs"]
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


def _depth(st, side, price, atr4h):
    """How far price has retraced from the leg extreme, in 4H ATR units."""
    if atr4h <= 0.0 or st["leg_ext"] <= 0.0:
        return 0.0
    if side == "long":
        return (st["leg_ext"] - price) / atr4h
    return (price - st["leg_ext"]) / atr4h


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


def _stop_price(side, opp, atr4h, p):
    """The stop behind the pullback extreme, with the side's own buffer.

    Shorts get the wider one because crypto moves up in liquidation wicks: the
    same buffer value gets swept more often on the short side, so the asymmetry
    is in the market and belongs in the parameter.
    """
    if side == "long":
        return opp - p["mtf_buffer_atr"] * atr4h
    return opp + p["mtf_short_buffer_atr"] * atr4h


# -------------------------------------------------------------- the open trade
def _position_amount(symbol):
    # Same allowlisted call the daily book uses; a missing position is 0, not an
    # exception, because the first bar of a run always has none.
    try:
        return float(get_position(symbol).amount or 0.0)
    except (AttributeError, TypeError, ValueError):
        return 0.0


def _r_progress(st, side, close):
    """How far this trade has travelled in units of the risk it put up."""
    if st["r_dist"] <= 0.0:
        return 0.0
    if side == "long":
        return (close - st["entry_px"]) / st["r_dist"]
    return (st["entry_px"] - close) / st["r_dist"]


def _trail_stop(st, side, atr4h, p):
    """Ratchet the stop behind the last confirmed 4H swing. Never loosens."""
    if side == "long":
        buffer = p["mtf_buffer_atr"] * atr4h
        swing = st["h4_swing_low"]
        if swing <= 0.0:
            return
        candidate = swing - buffer
        if candidate > st["stop_px"]:
            st["stop_px"] = candidate
            st["diag"]["trail_raises"] += 1
    else:
        buffer = p["mtf_short_buffer_atr"] * atr4h
        swing = st["h4_swing_high"]
        if swing <= 0.0:
            return
        candidate = swing + buffer
        if candidate < st["stop_px"]:
            st["stop_px"] = candidate
            st["diag"]["trail_raises"] += 1


def _bank_half(st, p, symbol, side, close):
    """At +2R take half off and move the rest to break-even.

    The partial is not decoration: a stop with no way to keep a winner caps every
    trade at a fraction of an R while every loss costs a full one. At a 40% win
    rate break-even needs W = 1.89R; banking half at 2R leaves the remainder
    needing 1.77R, which is reachable. Banking half at 1R would need 2.8R.
    """
    if st["partial_done"] or p["mtf_partial_at_r"] <= 0.0:
        return False
    if _r_progress(st, side, close) < p["mtf_partial_at_r"]:
        return False
    amount = _position_amount(symbol)
    if amount == 0.0:
        return False
    st["partial_done"] = True
    st["diag"]["partials"] += 1
    st["diag"]["orders"] += 1
    order_target(symbol, amount * (1.0 - p["mtf_partial_frac"]), reason="mtf_partial")
    if side == "long" and st["entry_px"] > st["stop_px"]:
        st["stop_px"] = st["entry_px"]
    elif side == "short" and st["entry_px"] < st["stop_px"]:
        st["stop_px"] = st["entry_px"]
    return True


def _flat(st, p):
    st["side"] = ""
    st["entry_px"] = 0.0
    st["stop_px"] = 0.0
    st["r_dist"] = 0.0
    st["partial_done"] = False
    st["cooldown"] = p["mtf_cooldown_bars"]
    st["leg_locked"] = False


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
    st["prev_close"] = close

    if len(st["d_closes"]) < p["mtf_slow"] or len(st["h4_closes"]) < p["mtf_slow"]:
        st["diag"]["warmup"] += 1
        return
    atr4h = _atr4h(st, p["mtf_atr4h_period"])
    if atr4h <= 0.0:
        st["diag"]["warmup"] += 1
        return

    start_ts = _year_start_ms(int(str(p["trade_start"])[:4]))
    if ts < start_ts:
        st["diag"]["warmup"] += 1
        return

    # --- 1H references, only when the scale experiment asks for them -----
    if st["leg_side"]:
        if st["leg_ext"] != st["h1_ext_ref"]:
            st["h1_ext_ref"] = st["leg_ext"]
            st["h1_ext"] = high
            st["h1_opp"] = low
        elif st["leg_side"] == "long":
            st["h1_ext"] = max(st["h1_ext"], high)
            st["h1_opp"] = min(st["h1_opp"], low)
        else:
            st["h1_ext"] = min(st["h1_ext"], low)
            st["h1_opp"] = max(st["h1_opp"], high)

    # --- the two slow layers --------------------------------------------
    d_up, d_dn = _trend(st["d_closes"], st["d_ema_fast"], st["d_ema_slow"])
    h4_up, h4_dn = _trend(st["h4_closes"], st["h4_ema_fast"], st["h4_ema_slow"])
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

    equity = _equity(context)
    if equity <= 0.0:
        st["diag"]["no_equity"] += 1

    # --- exits first: a position must be closable on the bar that hits the stop
    if st["side"]:
        side = st["side"]
        breach = (side == "long" and close < st["stop_px"]) or (
            side == "short" and close > st["stop_px"]
        )
        lost = (side == "long" and not bias_long) or (side == "short" and not bias_short)
        if breach or lost:
            if breach:
                st["diag"]["stop_exit"] += 1
            else:
                st["diag"]["bias_exit"] += 1
            st["diag"]["orders"] += 1
            order_target(symbol, 0.0, reason="mtf_stop" if breach else "mtf_bias")
            _flat(st, p)
            return
        _bank_half(st, p, symbol, side, close)
        if st["partial_done"]:
            _trail_stop(st, side, atr4h, p)
        # A position never looks for a second entry: the zone engine below would
        # otherwise re-target the quantity mid-trade and reset its risk.
        return

    # --- the two fast layers --------------------------------------------
    if not bias_long and not bias_short:
        st["leg_locked"] = False
        return
    side = "long" if bias_long else "short"

    # Depth from the leg extreme, in 4H ATRs. With the scale experiment on, the
    # leg extreme and the pullback extreme are the 1H ones instead -- a coherent
    # 1H version, not a 1H stop glued onto a 4H depth.
    if p["mtf_scale_1h"]:
        opp = st["h1_opp"]
        depth = 0.0
        if atr4h > 0.0 and st["h1_ext"] > 0.0:
            moved = (st["h1_ext"] - close) if side == "long" else (close - st["h1_ext"])
            depth = moved / atr4h
    else:
        opp = st["leg_opp"]
        depth = _depth(st, side, close, atr4h)

    if depth < p["mtf_depth_min"]:
        st["diag"]["depth_shallow"] += 1
        st["leg_zone_bars"] = 0
        st["leg_locked"] = False
        return
    if depth > p["mtf_depth_max"]:
        # Past this the 4H trend is bending, not breathing. The trade here is to
        # wait for the stack to re-form, not to buy the knife.
        st["diag"]["depth_deep"] += 1
        st["leg_zone_bars"] = 0
        st["leg_locked"] = False
        return

    st["diag"]["zone_open"] += 1
    if st["leg_locked"]:
        return
    if st["leg_zone_bars"] > p["mtf_zone_bars"]:
        st["diag"]["zone_expired"] += 1
        return
    if st["leg_entries"] >= p["mtf_max_entries_per_leg"]:
        st["diag"]["leg_cap_blocked"] += 1
        return

    # 1H: has the falling stopped? One condition, and it is the cheap one.
    if side == "long":
        if close <= st["ema_1h_fast"]:
            st["diag"]["trigger_hold"] += 1
            return
    elif close >= st["ema_1h_fast"]:
        st["diag"]["trigger_hold"] += 1
        return
    stop_px = _stop_price(side, opp, atr4h, p)
    _enter(context, st, p, symbol, side, close, stop_px, atr4h, equity)


def _enter(context, st, p, symbol, side, close, stop_px, atr4h, equity):
    """One entry, all of its guards, and the order that follows from them."""
    if side == "long":
        distance = close - stop_px
    else:
        distance = stop_px - close
    if distance <= 0.0:
        st["leg_locked"] = True
        return
    if distance < p["mtf_min_stop_pct"] * close or distance > p["mtf_max_stop_atr"] * atr4h:
        # A stop inside the cost band, or one wider than the 4H structure can
        # justify, is not a trade with a known risk. Skip it and wait for the
        # next zone rather than widening the stop to make it fit.
        st["diag"]["stop_band_reject"] += 1
        st["leg_locked"] = True
        return
    if equity <= 0.0:
        st["diag"]["no_equity"] += 1
        st["leg_locked"] = True
        return
    quantity = _size(equity, close, distance, p, st)
    if quantity <= 0.0:
        st["leg_locked"] = True
        return
    st["diag"]["orders"] += 1
    st["diag"]["entries"] += 1
    order_target(symbol, quantity if side == "long" else -quantity, reason="mtf_entry")
    st["side"] = side
    st["entry_px"] = close
    st["stop_px"] = stop_px
    st["r_dist"] = distance
    st["partial_done"] = False
    st["leg_entries"] += 1
    st["leg_locked"] = True


def after_trading_end(context, data):
    """Emit the gate counters on request: which gate is stopping the book."""
    p = _read_params(context)
    if not p["diag"]:
        return
    diag = g.st["diag"]
    if diag["bars"] == 0 or diag["bars"] % DIAG_EVERY:
        return
    log.info("[diag] " + " ".join("%s=%d" % (key, diag[key]) for key in diag.keys()))
