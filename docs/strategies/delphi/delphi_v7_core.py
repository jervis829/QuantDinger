"""
Delphi VII -- regime core
=========================

Why this file exists
--------------------
Delphi II v5.x put all of its effort into *when to enter* and almost none into
*how much to be in the market*, and the measurements say that was the wrong
place to look. Over eight symbols and seven years (2019-01 .. 2026-07):

    variant            return      drawdown     trades   time in market
    v5.1 wider_stop    +8 .. +120%  -23 .. -50%     97        1 ..  6%
    random entry       -25 .. -69%  -46 .. -79%    139        3 ..  7%
    buy & hold        +60 .. +2086% -77%         (one)     100%

The entry beat its random control (paired t ~ 2.9 over eight symbols) and still
produced nothing that could be distinguished from zero (pooled t = 0.9 over 97
trades). Both facts follow from the same design decision: seven conjunctive
gates leave a setup that fires 1.7 times per symbol-year, at 1% risk each, with
the equity curve flat 97% of the time. What the book earned came from five
trades on BTC.

That is not a strategy you can make stable by tuning. It is a rare-event
detector with a 2% duty cycle.

So this file keeps the one thing that was measured to work -- the daily regime
filter, which separates the 2021 bull from the 2022 bear -- and inverts the
architecture: the regime decides *how much exposure to hold*, continuously, and
sizing is volatility-targeted. No conjunction, no arming window, no pullback
depth, no S/R proximity. One question per bar: is this a trend, and how big a
position does that trend justify at this volatility?

What is deliberately absent
---------------------------
*   No new entry gate. Every gate in v5 was a probability multiplier, and the
    product of seven multipliers is why there were 97 trades.
*   No counter-trend entries. Shorts exist (a down regime is a real state) but
    they are the same rule mirrored, not a second opinion.
*   No target price, no take profit. Exit is the regime flipping or a wide
    chandelier trail giving back `core_trail_atr_d` daily ATRs.

Known limitations, stated up front
----------------------------------
1.  The return will still be below buy & hold on a 500-2000% asset. The point
    of a regime core is the ratio, not the level: it should produce most of the
    trend with a small fraction of the drawdown, and it should do it with the
    equity curve moving every month instead of every third year.
2.  Funding is not modelled. Averaged exposure of 0.4x pays 0.4x the funding,
    which for a perpetual can be 5-10% a year in a hot market. On a 0.5x book
    that is a real but second-order cost; on a 1.5x book it is not.
3.  Fills are next-bar open. A regime that flips on a daily close is executed
    on the next hourly bar, which is the same modelling every run in this
    directory uses.
4.  Parameter defaults are a starting point, not a fit. They were chosen to be
    boring (35% vol target, 6 daily ATR trail) and must not be optimised on the
    same window that judges them.

Strategy API V2 contract: initialize / handle_data / after_trading_end, g.*,
order_target_percent. See run_core_backtest.py for the local runner.
"""

# @param core_target_vol float 0.35 Annualised volatility the position is sized to
# @param core_max_gross float 1.00 Maximum notional as a fraction of equity
# @param core_vol_floor float 0.15 Realised vol below this is treated as this, capping leverage
# @param core_vol_lookback_d int 20 Daily returns used for realised volatility
# @param core_regime str ema ema = fast/slow EMA stack; macd = MACD above zero; ema_macd = both
# @param core_fast_ema int 20 Fast daily EMA period
# @param core_slow_ema int 50 Slow daily EMA period
# @param core_slope_lookback_d int 4 Days the slow EMA slope is measured over
# @param core_macd_fast int 12 MACD fast EMA period
# @param core_macd_slow int 26 MACD slow EMA period
# @param core_macd_signal int 9 MACD signal EMA period
# @param core_trail_atr_d float 6.0 Chandelier distance in daily ATRs
# @param core_hard_stop_atr_d float 0.0 Fixed stop from the entry in daily ATRs (0 = off, does not ratchet)
# @param core_cooldown_bars int 72 Bars to stay flat after a trail exit
# @param core_rebalance_band float 0.25 Re-target only when drift exceeds this many equity units
# @param core_rebalance_gap_bars int 24 Bars between drift-driven rebalances
# @param core_enable_short int 1 range=0:1:1 Trade the mirrored down regime
# @param core_min_day_bars int 18 Drop a UTC day with fewer 1H bars than this
# @param trade_start str 2019-01-01 Signals are ignored before this UTC date (warm-up only)
# @param diag int 0 range=0:1:1 Log regime and exposure counters at the end (1 = on)

# The instrument is a module constant because Strategy API V2 resolves the
# universe at initialize() time, before parameters are readable. The local
# runner rewrites this one line per symbol.
INSTRUMENT = "Crypto:BTC/USDT@swap"

LEVERAGE = 3
ATR_PERIOD_D = 14
# EMA alphas are derived from the periods in _read_params: an EMA period is a
# parameter here, not a constant, because "EMA50" was never anything more than
# the first number that looked reasonable.
HISTORY_BARS = 240
WARMUP_BARS = 1400          # 55 daily candles of 24 bars plus slack
DAY_MS = 86400000
DIAG_EVERY = 250            # bars between diagnostic lines
YEAR_MS = 31536000000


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
        "d_closes": [],
        "d_trs": [],
        "ema_fast": 0.0,
        "ema_slow": 0.0,
        "ema_slow_hist": [],
        "macd_fast": 0.0,
        "macd_slow": 0.0,
        "macd_signal": 0.0,
        "macd_hist_hist": [],
        "day_key": None,
        "day": [],
        "target": 0.0,
        "last_order_idx": -999999,
        "idx": 0,
        "side": "",
        "extreme": 0.0,       # highest close while long, lowest while short
        "entry_px": 0.0,      # close when the position was opened, for the fixed stop
        "cooldown": 0,
        "diag": {
            "bars": 0,
            "warmup": 0,
            "regime_up": 0,
            "regime_down": 0,
            "regime_flat": 0,
            "trail_exit": 0,
            "hard_stop_exit": 0,
            "cooldown_blocked": 0,
            "entries": 0,
            "exits": 0,
            "orders": 0,
            "cap_breach": 0,
            "no_equity": 0,
            "days_dropped": 0,
        },
    }


# --------------------------------------------------------------------- helpers
def _read_params(context):
    get = context.params.get
    return {
        "core_target_vol": float(get("core_target_vol", 0.35)),
        "core_max_gross": float(get("core_max_gross", 1.00)),
        "core_vol_floor": float(get("core_vol_floor", 0.15)),
        "core_vol_lookback_d": int(get("core_vol_lookback_d", 20)),
        "core_regime": str(get("core_regime", "ema") or "ema"),
        "core_fast_ema": int(get("core_fast_ema", 20)),
        "core_slow_ema": int(get("core_slow_ema", 50)),
        "core_slope_lookback_d": int(get("core_slope_lookback_d", 4)),
        "core_macd_fast": int(get("core_macd_fast", 12)),
        "core_macd_slow": int(get("core_macd_slow", 26)),
        "core_macd_signal": int(get("core_macd_signal", 9)),
        "core_fast_alpha": 2.0 / (max(2, int(get("core_fast_ema", 20))) + 1.0),
        "core_slow_alpha": 2.0 / (max(2, int(get("core_slow_ema", 50))) + 1.0),
        "core_macd_fast_alpha": 2.0 / (max(2, int(get("core_macd_fast", 12))) + 1.0),
        "core_macd_slow_alpha": 2.0 / (max(2, int(get("core_macd_slow", 26))) + 1.0),
        "core_macd_signal_alpha": 2.0 / (max(2, int(get("core_macd_signal", 9))) + 1.0),
        "core_trail_atr_d": float(get("core_trail_atr_d", 6.0)),
        "core_hard_stop_atr_d": float(get("core_hard_stop_atr_d", 0.0)),
        "core_cooldown_bars": int(get("core_cooldown_bars", 72)),
        "core_rebalance_band": float(get("core_rebalance_band", 0.25)),
        "core_rebalance_gap_bars": int(get("core_rebalance_gap_bars", 24)),
        "core_enable_short": int(get("core_enable_short", 1)),
        "core_min_day_bars": int(get("core_min_day_bars", 18)),
        "trade_start": str(get("trade_start", "2019-01-01") or "2019-01-01"),
        "diag": int(get("diag", 0)),
    }


def _atr(values, period):
    if len(values) < period:
        return 0.0
    window = values[-period:]
    return sum(window) / float(period)


def _stdev(values):
    if len(values) < 2:
        return 0.0
    mean = sum(values) / float(len(values))
    variance = sum((value - mean) ** 2 for value in values) / float(len(values) - 1)
    return variance ** 0.5


def _realised_vol(closes, lookback):
    """Annualised standard deviation of daily log returns, or 0 when too short."""
    if len(closes) < lookback + 1:
        return 0.0
    window = closes[-(lookback + 1):]
    returns = []
    for i in range(1, len(window)):
        if window[i - 1] <= 0 or window[i] <= 0:
            return 0.0
        returns.append((window[i] / window[i - 1]) - 1.0)
    return _stdev(returns) * (365.0 ** 0.5)


def _close_day(st, p):
    """Turn the pending 1H bars of one UTC day into a single daily candle."""
    day = st["day"]
    if not day:
        return
    if len(day) < p["core_min_day_bars"]:
        st["diag"]["days_dropped"] += 1
        st["day"] = []
        return
    d_hi = max(row[0] for row in day)
    d_lo = min(row[1] for row in day)
    d_cl = day[-1][1]
    closes = st["d_closes"]
    if not closes:
        d_tr = d_hi - d_lo
    else:
        prev = closes[-1]
        d_tr = max(d_hi - d_lo, abs(d_hi - prev), abs(d_lo - prev))
    closes.append(d_cl)
    st["d_trs"].append(d_tr)
    fast_alpha = p["core_fast_alpha"]
    slow_alpha = p["core_slow_alpha"]
    st["ema_fast"] = d_cl if not st["ema_fast"] else fast_alpha * d_cl + (1 - fast_alpha) * st["ema_fast"]
    st["ema_slow"] = d_cl if not st["ema_slow"] else slow_alpha * d_cl + (1 - slow_alpha) * st["ema_slow"]
    st["ema_slow_hist"].append(st["ema_slow"])

    # MACD on daily closes. The regime only needs its sign, but the signal line
    # is what distinguishes "MACD above zero" from "MACD turning up", and both
    # are cheap to carry.
    macd_fast_alpha = p["core_macd_fast_alpha"]
    macd_slow_alpha = p["core_macd_slow_alpha"]
    signal_alpha = p["core_macd_signal_alpha"]
    st["macd_fast"] = d_cl if not st["macd_fast"] else macd_fast_alpha * d_cl + (1 - macd_fast_alpha) * st["macd_fast"]
    st["macd_slow"] = d_cl if not st["macd_slow"] else macd_slow_alpha * d_cl + (1 - macd_slow_alpha) * st["macd_slow"]
    macd_line = st["macd_fast"] - st["macd_slow"]
    st["macd_signal"] = macd_line if not st["macd_signal"] else signal_alpha * macd_line + (1 - signal_alpha) * st["macd_signal"]
    st["macd_hist_hist"].append(macd_line - st["macd_signal"])
    st["day"] = []


def _roll_day(st, bar_ts, high, low, close, p):
    day_key = int(bar_ts) // DAY_MS
    if st["day_key"] is None:
        st["day_key"] = day_key
    elif day_key != st["day_key"]:
        _close_day(st, p)
        st["day_key"] = day_key
    st["day"].append((high, close))


def _target_frac(st, sigma, p, want_long, want_short):
    """Exposure as a fraction of equity: the whole strategy in one statement."""
    if not (want_long or want_short):
        return 0.0
    vol = sigma if sigma > p["core_vol_floor"] else p["core_vol_floor"]
    if vol <= 0:
        return 0.0
    frac = p["core_target_vol"] / vol
    if frac > p["core_max_gross"]:
        frac = p["core_max_gross"]
    return frac if want_long else -frac


def _equity(context):
    """Account equity, or 0.0 when the runtime does not expose it.

    Sizing is expressed in percent of equity, but the *question the band asks*
    -- "has this position drifted far from its target" -- can only be answered
    against the position as it stands now, which means equity. Without it the
    band compares two targets and never notices that a winning position has
    doubled itself, or, far worse, that a losing one has.
    """
    # No getattr here: the V2 contract validates every global call name
    # against an allowlist, and getattr is not on it. Plain attribute access
    # inside a try is both allowed and clearer about what can be missing.
    try:
        portfolio = context.portfolio
        return float(portfolio.total_value or 0.0)
    except (AttributeError, TypeError, ValueError):
        return 0.0


def _actual_frac(context, symbol, close):
    """Current gross exposure as a fraction of equity, 0.0 when unknown."""
    equity = _equity(context)
    if equity <= 0 or close <= 0:
        return 0.0
    try:
        amount = float(get_position(symbol).amount or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return amount * close / equity


def _needs_order(target, actual, last_target, band, max_gross, bars_since, min_gap):
    """Decide whether to send an order, using exposure rather than intent.

    Three bugs lived in earlier versions of this one function, all silent:

    1.  It compared the new target against the *previous target*, so the book
        was never re-based. A 1.0x position that lost 40% of equity became a
        1.7x position, the target was still "1.0", nothing was sent, and the
        drift compounded -- the eight-symbol run averaged 1.62x under a cap of
        1.00 and reached -87% on BTC. A cap the book can drift through is not a
        cap.
    2.  It returned True whenever the target was flat, whether or not anything
        was held, so every flat bar sent ``order_target_percent(0)``: 2487
        "trades" and 5074 fills for a run that changed its mind a few dozen
        times, plus commission on every one of them.
    3.  It re-checked drift on every bar. A volatility target moves a little
        every bar; rebalancing it bar-by-bar is a fee pump, not risk control.

    So: exit when holding and flat is wanted; enter when flat and exposure is
    wanted; force a fix on a sign flip or a cap breach; otherwise only on a
    schedule and only when the drift is worth the commission.
    """
    flat_now = abs(actual) < 1e-6
    want_flat = target == 0.0
    if want_flat:
        return not flat_now
    if flat_now:
        return True
    if last_target == 0.0 or (target > 0) != (actual > 0):
        return True
    if abs(actual) > max_gross * 1.02:
        return True
    if bars_since < min_gap:
        return False
    if abs(target - actual) >= band:
        return True
    return abs(target - last_target) >= band


def _year_start_ms(year):
    """Epoch ms of 00:00 UTC on Jan 1 of ``year`` (leap-year aware)."""
    days = 0
    for y in range(1970, int(year)):
        days += 366 if (y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)) else 365
    return days * DAY_MS


def _hard_stop_breached(side, close, entry_px, atr_d, p):
    """Whether the fixed stop from the entry has been hit.

    This is the stop a risk budget is expressed against: it is set once, at the
    entry, and it never ratchets. The chandelier cannot play this role -- it
    only ever moves in the trade's favour, so it cannot define a fixed distance
    to size against.

    Off at 0.0, which keeps every recorded run reproducible.
    """
    hard = p["core_hard_stop_atr_d"]
    if hard <= 0.0 or entry_px <= 0.0:
        return False
    if side == "long":
        return close < entry_px - hard * atr_d
    if side == "short":
        return close > entry_px + hard * atr_d
    return False


def _exit_to_cash(st, p):
    """The three-line exit every stop shares: flat, cooled down, extreme reset."""
    st["diag"]["exits"] += 1
    st["cooldown"] = p["core_cooldown_bars"]
    st["side"] = ""
    st["extreme"] = 0.0
    st["entry_px"] = 0.0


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
    st["idx"] = st["idx"] + 1

    highs = bars["high"].to_numpy(dtype=float, copy=False)
    lows = bars["low"].to_numpy(dtype=float, copy=False)
    closes = bars["close"].to_numpy(dtype=float, copy=False)
    high, low, close = highs[-1], lows[-1], closes[-1]
    if close <= 0:
        return

    _roll_day(st, ts, high, low, close, p)

    if len(st["d_closes"]) < max(60, p["core_slow_ema"] + 10, p["core_macd_slow"] + 10):
        st["diag"]["warmup"] += 1
        return

    atr_d = _atr(st["d_trs"], ATR_PERIOD_D)
    if atr_d <= 0:
        return

    # The trade_start boundary exists so a 2019 backtest and a 2024 backtest
    # share one warm-up rule: before it, the state is built but nothing is
    # ordered.
    start_ts = _year_start_ms(int(str(p["trade_start"])[:4]))
    if ts < start_ts:
        st["diag"]["warmup"] += 1
        st["target"] = 0.0
        st["side"] = ""
        return

    # ------------------------------------------------------------- the regime
    ema_fast, ema_slow = st["ema_fast"], st["ema_slow"]
    last_d_close = st["d_closes"][-1]
    lookback = max(1, p["core_slope_lookback_d"])
    hist = st["ema_slow_hist"]
    slope_up = slope_dn = False
    if len(hist) > lookback:
        past = hist[-1 - lookback]
        slope_up = ema_slow > past
        slope_dn = ema_slow < past

    ema_long = last_d_close > ema_slow and ema_fast > ema_slow and slope_up
    ema_short = last_d_close < ema_slow and ema_fast < ema_slow and slope_dn

    # MACD 水上 / 水下: the line above or below zero is the slow/fast EMA
    # difference, which is the same information as the EMA stack expressed a
    # second way. It is here because "same information, different estimator" is
    # exactly what a sweep should compare -- if both orderings agree across
    # assets the signal is real, and if a parameter wins with one and loses
    # with the other, it was fitting.
    macd_line = st["macd_fast"] - st["macd_slow"]
    macd_long = macd_line > 0.0
    macd_short = macd_line < 0.0

    mode = p["core_regime"]
    if mode == "macd":
        want_long = macd_long
        want_short = p["core_enable_short"] and macd_short
    elif mode == "ema_macd":
        want_long = ema_long and macd_long
        want_short = p["core_enable_short"] and ema_short and macd_short
    else:
        want_long = ema_long
        want_short = p["core_enable_short"] and ema_short
    if want_long:
        st["diag"]["regime_up"] += 1
    elif want_short:
        st["diag"]["regime_down"] += 1
    else:
        st["diag"]["regime_flat"] += 1

    # ------------------------------------------------------------ the trail
    # The trail tracks the extreme close since the position was opened, so it
    # only ratchets. It is what turns "in the market" into "in the market while
    # the move holds" without needing a second opinion from another indicator.
    if st["side"] == "long":
        if close > st["extreme"]:
            st["extreme"] = close
        if _hard_stop_breached("long", close, st["entry_px"], atr_d, p):
            # The fixed stop is checked before the trail: when both would fire
            # on the same bar only the counter changes, and "the tight stop did
            # it" is the reading that matches what the position was sized for.
            st["diag"]["hard_stop_exit"] += 1
            _exit_to_cash(st, p)
            want_long = False
        else:
            stop = st["extreme"] - p["core_trail_atr_d"] * atr_d
            if close < stop:
                st["diag"]["trail_exit"] += 1
                _exit_to_cash(st, p)
                want_long = False
    elif st["side"] == "short":
        if st["extreme"] == 0.0 or close < st["extreme"]:
            st["extreme"] = close
        if _hard_stop_breached("short", close, st["entry_px"], atr_d, p):
            st["diag"]["hard_stop_exit"] += 1
            _exit_to_cash(st, p)
            want_short = False
        else:
            stop = st["extreme"] + p["core_trail_atr_d"] * atr_d
            if close > stop:
                st["diag"]["trail_exit"] += 1
                _exit_to_cash(st, p)
                want_short = False

    if st["cooldown"] > 0:
        st["cooldown"] -= 1
        if st["cooldown"] > 0:
            st["diag"]["cooldown_blocked"] += 1
            want_long = want_short = False

    # ------------------------------------------------------------ the sizing
    sigma = _realised_vol(st["d_closes"], p["core_vol_lookback_d"])
    target = _target_frac(st, sigma, p, want_long, want_short)

    actual = _actual_frac(context, symbol, close)
    if actual == 0.0 and target != 0.0:
        st["diag"]["no_equity"] += 1
    if actual != 0.0 and abs(actual) > p["core_max_gross"] * 1.02:
        st["diag"]["cap_breach"] += 1
    if not _needs_order(
        target,
        actual,
        st["target"],
        p["core_rebalance_band"],
        p["core_max_gross"],
        st["idx"] - st["last_order_idx"],
        p["core_rebalance_gap_bars"],
    ):
        return
    st["last_order_idx"] = st["idx"]

    reason = "core_flat"
    if target > 0:
        reason = "core_long"
    elif target < 0:
        reason = "core_short"

    equity = _equity(context)
    if equity <= 0:
        return

    st["diag"]["orders"] += 1
    if target != 0.0 and st["target"] == 0.0:
        st["diag"]["entries"] += 1
    elif target == 0.0 and st["target"] != 0.0:
        st["diag"]["exits"] += 1

    # order_target_percent multiplies by the platform leverage: with
    # allow_leverage(3), a "0.33" order buys 0.99x equity, not 0.33x. That is
    # the contract's definition (percent of buying power), and it is how the
    # first eight-symbol run ended up at 1.62x average exposure under a cap of
    # 1.00 while telling itself it was at 0.5x. A target quantity has no such
    # multiplier, so the position is exactly what the sizing formula asked for
    # whatever leverage the runner is configured with.
    order_target(symbol, target * equity / close, reason=reason)
    st["target"] = target
    if target > 0:
        if st["side"] != "long":
            st["side"] = "long"
            st["extreme"] = close
            st["entry_px"] = close
    elif target < 0:
        if st["side"] != "short":
            st["side"] = "short"
            st["extreme"] = close
            st["entry_px"] = close
    else:
        st["side"] = ""
        st["extreme"] = 0.0
        st["entry_px"] = 0.0


def after_trading_end(context, data):
    """Emit the regime / exposure funnel every DIAG_EVERY bars when asked.

    The counters answer the only question this file was written for: how much
    of the time is the book actually exposed, and what ends the exposure --
    the regime flipping or the trail giving back. Two exits that look identical
    in the return column mean opposite things for the next change.
    """
    p = _read_params(context)
    if not p["diag"]:
        return
    diag = g.st["diag"]
    if diag["bars"] == 0 or diag["bars"] % DIAG_EVERY:
        return
    log.info("[diag] " + " ".join("%s=%d" % (key, diag[key]) for key in diag.keys()))
