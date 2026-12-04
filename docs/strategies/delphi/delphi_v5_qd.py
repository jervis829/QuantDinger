"""
Delphi II v5.0 / v6 -- Strategy API V2 port for this instance
=============================================================

This is a port, not the original. Delphi II was written against the
QuantPlatform SDK (`quant_platform.core.interfaces.Strategy`, `Signal`,
`ui_param`, `ctx.get_balance`). That code cannot run here: Strategy API V2 has a
different contract (`initialize` / `handle_data`, `g.*`, `order_target_percent`,
`get_history`). The entry rules, the S/R + Chanlun fractal geometry and every
threshold are carried over unchanged, so the same ablation matrix can be run
locally with no second service.

What is identical to the original
---------------------------------
*   Daily EMAs (20/50) and daily ATR(14) built from 1H bars, rolled on the UTC
    day boundary, causal: the bar that starts a new day is the moment the old
    day is known to be complete.
*   Chanlun inclusion merging on 3-bar aggregates, top/bottom fractals, and the
    right-side confirmation (close beyond the fractal neckline, above/below the
    1H EMA20, and beyond the previous bar's close).
*   S/R proximity (fractal extreme within `sr_touch_atr` ATR of daily EMA20 /
    EMA50 / the 48H impulse neckline), minimum pullback depth vs the 96H
    extreme, arming window, and `one_pb_per_impulse`.
*   Distance gate on |close - EMA50_d| / ATR_d, extended-corridor position
    scaling, short discount.
*   Structural stop placed outside the level by `sr_stop_n_atr`, then
    `stop_mode=gate` (v5.1: reject the trade when the structure is unusable)
    or `clamp` (v5.0: silently move the stop into the band).
*   Chandelier trails with a single ATR definition, one-bar cooldown after a
    stop, daily-reversal exit, deterministic random-entry control.
*   `sizing_model=risk` reproduces v5.1 (risk budget capped by notional), and
    `sizing_model=vol_target` reproduces v6 (target vol capped by a per-symbol
    share of a portfolio heat budget).

What necessarily differs -- read before quoting numbers
------------------------------------------------------
1.  **Fills.** Orders are queued at bar close and filled at the next bar's
    open by this engine. The original fired STOP_MARKET orders that filled at
    the stop price. Exits here are therefore slightly worse than the original:
    a stop is *detected* on the bar that breaches it and *executed* on the next
    open. The bias is small relative to a 3.5-6 ATR stop distance, but it is
    real, and it means absolute returns are not comparable with the
    QuantPlatform numbers -- only *relative* comparisons between variants here
    are.
2.  **Funding** is not modelled by Strategy API V2. Shorts on a perpetual pay
    funding; a v6-style vol-targeted book is much less exposed to this than
    v5.0's 90%-notional shorts, but neither number includes the cost.
3.  **Leverage** is capped at `LEVERAGE`. `order_target_percent` above 1.0
    needs `allow_leverage`; the original had no such limit and its 0.90 cap
    per symbol happened to stay inside 1x per symbol (3x account gross).
4.  **Equity is implicit.** `order_target_percent` already expresses the
    position as a fraction of equity, so the sizing formulas are written with
    the equity term cancelled out. They are algebraically the same expressions.

Parameters default to the v5.0 shipped payload, not to the stale v4.x defaults
that shipped inside the original class.
"""

# @param min_dist_atr_d float 0.20 Minimum |close-EMA50_d| / ATR_d; below this the market is glued to the average
# @param soft_dist_atr_d float 2.8 Corridor above which position size is scaled by extended_size_mult
# @param max_dist_atr_d float 5.5 Hard extension veto for longs
# @param short_max_dist_atr_d float 3.4 Hard extension veto for shorts
# @param extended_size_mult float 0.55 Size multiplier inside the extended corridor
# @param short_size_mult float 0.50 Additional size multiplier for shorts
# @param channel_lookback int 48 1H channel lookback used for the impulse neckline
# @param channel_atr_mult float 0.10 ATR buffer added to the channel for the breakout engine
# @param require_close_breakout bool true Require a close beyond the channel instead of a wick
# @param require_ema50_slope bool true Require the daily EMA50 slope to agree with the trade direction
# @param enable_sr_fractal_entry bool true Enable the S/R pullback + fractal engine
# @param enable_breakout_entry bool false Enable the 1H Donchian breakout engine
# @param fractal_tf_bars int 3 Bars per Chanlun aggregate (3 x 1H = 3H fractals)
# @param sr_touch_atr float 1.2 Tolerance for a fractal extreme to count as touching a level
# @param min_pullback_atr float 2.5 Minimum pullback depth versus the 96H extreme
# @param sr_stop_n_atr float 2.5 Structural stop buffer outside the level
# @param sr_min_stop_atr float 3.5 Minimum usable stop width; narrower setups are skipped
# @param sr_max_stop_atr float 6.0 Maximum usable stop width; wider setups are skipped
# @param stop_mode str gate gate = reject unusable structure (v5.1); clamp = move the stop inside the band (v5.0)
# @param require_fresh_impulse bool true Require a fresh 48H break before arming a pullback (v5.0: yes)
# @param one_pb_per_impulse bool true Allow only one pullback per impulse
# @param impulse_dedupe bool true Require a genuinely new impulse before re-arming after an entry
# @param impulse_rearm_bars int 48 Bars before a still-valid impulse may be counted again
# @param fractal_arm_bars int 36 Bars an armed fractal stays valid
# @param init_stop_atr float 5.0 Reference hard stop width in 1H ATR
# @param trail_activate_atr float 3.5 Profit in ATR before the chandelier trail engages
# @param long_trail_atr float 8.0 Long chandelier distance in ATR
# @param short_trail_atr float 5.4 Short chandelier distance in ATR
# @param short_trail_activate_atr float 4.0 Short-specific trail activation (0 = use trail_activate_atr)
# @param short_close_anchor bool true Anchor the short trail on the lowest close instead of the lowest low
# @param lock_entry_atr bool true Freeze the ATR at entry for both activation and trail distance
# @param enable_reversal_exit bool true Close on a daily EMA20/EMA50 reversal
# @param cooldown_bars int 24 Bars with no new entry after a stop-out
# @param utc_day_roll bool true Aggregate daily candles on the UTC boundary instead of every 24 bars
# @param min_day_bars int 18 Drop days with fewer 1H bars than this (data gaps)
# @param sizing_model str risk risk = fixed risk budget capped by notional; vol_target = v6
# @param risk_pct float 0.045 Per-trade risk budget for sizing_model=risk
# @param max_notional_frac float 0.90 Per-symbol notional cap for sizing_model=risk
# @param target_vol_annual float 0.35 Annualised volatility target for sizing_model=vol_target
# @param vol_lookback_d int 20 Daily returns used for realised volatility
# @param max_gross_frac float 1.00 Per-symbol notional cap for sizing_model=vol_target
# @param max_portfolio_heat float 0.06 Combined stop-loss budget across assumed concurrent symbols
# @param concurrent_symbols int 3 Symbols assumed to be held at the same time
# @param entry_mode str signal signal = real rules; random = null-hypothesis control
# @param random_entry_prob float 0.02 Per-bar entry probability in random mode
# @param random_seed int 7 Seed for the deterministic random control
# @param trade_start str 2024-01-01 Signals are ignored before this UTC date (warm-up only)
# @param diag int 0 range=0:1:1 Log gate-level rejection counters at the end (1 = on)

# The instrument is a module constant because Strategy API V2 resolves the
# universe at initialize() time, before parameters are readable. The local
# runner rewrites this one line per symbol.
INSTRUMENT = "Crypto:BTC/USDT@swap"

LEVERAGE = 3
ATR_PERIOD_1H = 14
ATR_PERIOD_D = 14
EMA20_ALPHA = 0.0952380952380952   # 2 / 21, literal: top-level values must be literal
EMA50_ALPHA = 0.0392156862745098   # 2 / 51
HISTORY_BARS = 240          # >= 96H pullback window + 1
WARMUP_BARS = 1400          # 55 daily candles of 24 bars plus slack
DAY_MS = 86400000
LUT_CAP = 32                # merged Chanlun candles kept
DIAG_EVERY = 250            # bars between diagnostic lines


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
        "idx": 0,
        "ema20_1h": 0.0,
        "trs": [],
        "day_key": None,
        "day": [],
        "d_closes": [],
        "d_trs": [],
        "ema20_d": 0.0,
        "ema50_d": 0.0,
        "ema20_hist": [],
        "ema50_hist": [],
        "tf_buf": [],
        "merged": [],
        "arm_long": None,
        "arm_short": None,
        "bull_ready": False,
        "bull_used": False,
        "bull_stamp": None,
        "bull_neck": None,
        "bear_ready": False,
        "bear_used": False,
        "bear_stamp": None,
        "bear_neck": None,
        "book": _empty_book(),
        "cooldown_until": -1,
        "rng": 0,
        "impulse_block": "",
        "diag": {
            "bars": 0,
            "warmup": 0,
            "gate_no_trend": 0,
            "gate_dist_near": 0,
            "gate_dist_far": 0,
            "fractals": 0,
            "gate_impulse": 0,
            "gate_impulse_not_ready": 0,
            "gate_impulse_used": 0,
            "gate_sr_distance": 0,
            "gate_pullback": 0,
            "armed_long": 0,
            "armed_short": 0,
            "arm_expired": 0,
            "arm_invalidated": 0,
            "confirmed": 0,
            "entries": 0,
            "stop_rejected_wide": 0,
            "stop_rejected_tight": 0,
            "cooldown_blocked": 0,
            "binding_risk": 0,
            "binding_cap": 0,
            "binding_heat": 0,
            "binding_vol": 0,
            "days_dropped": 0,
        },
    }


# --------------------------------------------------------------------- helpers
def _empty_book():
    return {
        "side": "",
        "entry": 0.0,
        "atr": 0.0,
        "stop": 0.0,
        "highest": 0.0,
        "lowest": 0.0,
        "lowest_close": 0.0,
        "idx": 0,
        "pending_bars": 0,
        "trailed": False,      # set once the chandelier has moved the stop
    }


def _reset_book(book):
    book.update(_empty_book())


def _atr(values, period):
    if len(values) < period:
        return 0.0
    window = values[-period:]
    return sum(window) / float(period)


def _rand_frac(st):
    st["rng"] = (st["rng"] * 1103515245 + 12345) % 2147483648
    return st["rng"] / float(2147483648)


def _resolve_stop(st, close, raw_stop, atr, is_long, mode, lo_mult, hi_mult):
    """Return the stop distance, or None when the structure is unusable."""
    dist = (close - raw_stop) if is_long else (raw_stop - close)
    lo = lo_mult * atr
    hi = hi_mult * atr
    if mode == "clamp":
        return min(max(dist, lo), hi)
    if dist < lo:
        st["diag"]["stop_rejected_tight"] += 1
        return None
    if dist > hi:
        st["diag"]["stop_rejected_wide"] += 1
        return None
    return dist


def _size_frac(st, close, stop_dist, atr, zone_mult, p):
    """Position size as a fraction of equity (the equity term cancels out)."""
    if p["sizing_model"] == "vol_target":
        vols = _realised_vol(st, p["vol_lookback_d"])
        if vols is None or vols <= 0.0:
            return 0.0
        vol_frac = p["target_vol_annual"] / vols
        if vol_frac > p["max_gross_frac"]:
            vol_frac = p["max_gross_frac"]
        budget = p["max_portfolio_heat"] / float(max(1, p["concurrent_symbols"]))
        heat_frac = (budget * close / stop_dist) if stop_dist > 0 else 0.0
        if heat_frac <= vol_frac:
            st["diag"]["binding_heat"] += 1
            frac = max(0.0, heat_frac)
        else:
            st["diag"]["binding_vol"] += 1
            frac = max(0.0, vol_frac)
        return min(frac, p["max_gross_frac"])

    denom = max(stop_dist, p["init_stop_atr"] * atr)
    if denom <= 0 or close <= 0:
        return 0.0
    risk_frac = p["risk_pct"] * zone_mult * (close / denom)
    cap = p["max_notional_frac"] * zone_mult
    if cap <= risk_frac:
        st["diag"]["binding_cap"] += 1
        return cap
    st["diag"]["binding_risk"] += 1
    return risk_frac


def _realised_vol(st, window):
    closes = st["d_closes"][-(int(window) + 1):]
    if len(closes) < int(window) + 1:
        return None
    rets = []
    for i in range(1, len(closes)):
        prev = closes[i - 1]
        if prev <= 0 or closes[i] <= 0:
            return None
        rets.append((closes[i] / prev) - 1.0)
    n = len(rets)
    mean = sum(rets) / float(n)
    var = sum((r - mean) * (r - mean) for r in rets) / float(n - 1) if n > 1 else 0.0
    if var <= 0.0:
        return None
    return (var ** 0.5) * (365.0 ** 0.5)


def _close_day(st, p):
    """Turn the pending 1H bars of one UTC day into a single daily candle."""
    day = st["day"]
    if not day:
        return
    if len(day) < int(p["min_day_bars"]):
        st["diag"]["days_dropped"] += 1
        st["day"] = []
        return
    d_hi = max(row[0] for row in day)
    d_lo = min(row[1] for row in day)
    d_cl = day[-1][2]
    closes = st["d_closes"]
    if not closes:
        d_tr = d_hi - d_lo
    else:
        prev = closes[-1]
        d_tr = max(d_hi - d_lo, abs(d_hi - prev), abs(d_lo - prev))
    closes.append(d_cl)
    st["d_trs"].append(d_tr)
    st["ema20_d"] = d_cl if not st["ema20_d"] else EMA20_ALPHA * d_cl + (1 - EMA20_ALPHA) * st["ema20_d"]
    st["ema50_d"] = d_cl if not st["ema50_d"] else EMA50_ALPHA * d_cl + (1 - EMA50_ALPHA) * st["ema50_d"]
    st["ema20_hist"].append(st["ema20_d"])
    st["ema50_hist"].append(st["ema50_d"])
    st["day"] = []


def _roll_day(st, bar_ts, high, low, close, p):
    day_key = int(bar_ts) // DAY_MS
    if not p["utc_day_roll"]:
        st["day"].append((high, low, close))
        if len(st["day"]) >= 24:
            _close_day(st, p)
        return
    if st["day_key"] is None:
        st["day_key"] = day_key
    elif day_key != st["day_key"]:
        _close_day(st, p)
        st["day_key"] = day_key
    st["day"].append((high, low, close))


def _chanlun(st, highs, lows, closes, idx, tf_bars):
    """Inclusion-merged Chanlun candles; returns a confirmed fractal or None."""
    st["tf_buf"].append((highs[-1], lows[-1], closes[-1]))
    if len(st["tf_buf"]) < int(tf_bars):
        return None
    buf = st["tf_buf"]
    st["tf_buf"] = []
    thi = max(row[0] for row in buf)
    tlo = min(row[1] for row in buf)
    tcl = buf[-1][2]
    merged = st["merged"]
    if not merged:
        merged.append([thi, tlo, tcl, idx])
        return None
    ph, pl, _pc, _pidx = merged[-1]
    if (thi <= ph and tlo >= pl) or (thi >= ph and tlo <= pl):
        up_dir = True if len(merged) < 2 else (ph >= merged[-2][0])
        if up_dir:
            merged[-1] = [max(thi, ph), max(tlo, pl), tcl, idx]
        else:
            merged[-1] = [min(thi, ph), min(tlo, pl), tcl, idx]
        return None
    merged.append([thi, tlo, tcl, idx])
    if len(merged) > LUT_CAP:
        merged.pop(0)
    if len(merged) >= 3:
        k1, k2, k3 = merged[-3], merged[-2], merged[-1]
        if k2[1] < k1[1] and k2[1] < k3[1] and k2[0] < k1[0] and k2[0] < k3[0]:
            return ("BOT", k2[0], k2[1])
        if k2[0] > k1[0] and k2[0] > k3[0] and k2[1] > k1[1] and k2[1] > k3[1]:
            return ("TOP", k2[0], k2[1])
    return None


def _update_impulse(st, idx, close, h_ch, l_ch, allow_long, allow_short, p):
    if not allow_long:
        st["bull_ready"] = False
        st["bull_used"] = False
        st["bull_stamp"] = None
        st["bull_neck"] = None
    else:
        if st["bull_neck"] is not None and close < st["bull_neck"]:
            st["bull_ready"] = False
            st["bull_used"] = False
            st["bull_stamp"] = None
        if close > h_ch:
            st["bull_neck"] = h_ch
            st["bull_ready"] = True
            fresh = (
                (not p["impulse_dedupe"])
                or st["bull_stamp"] is None
                or (idx - st["bull_stamp"]) >= int(p["impulse_rearm_bars"])
            )
            if fresh:
                st["bull_used"] = False
                st["bull_stamp"] = idx
    if not allow_short:
        st["bear_ready"] = False
        st["bear_used"] = False
        st["bear_stamp"] = None
        st["bear_neck"] = None
    else:
        if st["bear_neck"] is not None and close > st["bear_neck"]:
            st["bear_ready"] = False
            st["bear_used"] = False
            st["bear_stamp"] = None
        if close < l_ch:
            st["bear_neck"] = l_ch
            st["bear_ready"] = True
            fresh = (
                (not p["impulse_dedupe"])
                or st["bear_stamp"] is None
                or (idx - st["bear_stamp"]) >= int(p["impulse_rearm_bars"])
            )
            if fresh:
                st["bear_used"] = False
                st["bear_stamp"] = idx


def _impulse_allows(st, is_long, p):
    """Can a fractal in this direction be armed on this bar?

    Two requirements that the audit needs apart, because they have different
    causes and different fixes:

    * ``require_fresh_impulse`` - the current trend phase must have broken a 48H
      extreme and not fallen back through it. This is "only buy pullbacks that
      follow a breakout"; it is the structural half.
    * ``one_pb_per_impulse``   - that impulse may be spent once. This is the
      bookkeeping half.

    ``st["impulse_block"]`` records which one refused, so the diagnostic funnel
    can say "no breakout" or "already used" instead of one undifferentiated
    count. v5.0 required both, and this box shipped with both on.
    """
    if is_long:
        if p["require_fresh_impulse"] and not st["bull_ready"]:
            st["impulse_block"] = "not_ready"
            return False
        if p["one_pb_per_impulse"] and p["impulse_dedupe"] and st["bull_used"]:
            st["impulse_block"] = "used"
            return False
        return True
    if p["require_fresh_impulse"] and not st["bear_ready"]:
        st["impulse_block"] = "not_ready"
        return False
    if p["one_pb_per_impulse"] and p["impulse_dedupe"] and st["bear_used"]:
        st["impulse_block"] = "used"
        return False
    return True


def _count_impulse_block(st):
    """Attribute an impulse refusal to its cause, not just to "impulse"."""
    st["diag"]["gate_impulse"] += 1
    if st.get("impulse_block") == "used":
        st["diag"]["gate_impulse_used"] += 1
    else:
        st["diag"]["gate_impulse_not_ready"] += 1


def _read_params(context):
    get = context.params.get
    return {
        "min_dist_atr_d": float(get("min_dist_atr_d", 0.20)),
        "soft_dist_atr_d": float(get("soft_dist_atr_d", 2.8)),
        "max_dist_atr_d": float(get("max_dist_atr_d", 5.5)),
        "short_max_dist_atr_d": float(get("short_max_dist_atr_d", 3.4)),
        "extended_size_mult": float(get("extended_size_mult", 0.55)),
        "short_size_mult": float(get("short_size_mult", 0.50)),
        "channel_lookback": int(get("channel_lookback", 48)),
        "channel_atr_mult": float(get("channel_atr_mult", 0.10)),
        "require_close_breakout": bool(get("require_close_breakout", True)),
        "require_ema50_slope": bool(get("require_ema50_slope", True)),
        "enable_sr_fractal_entry": bool(get("enable_sr_fractal_entry", True)),
        "enable_breakout_entry": bool(get("enable_breakout_entry", False)),
        "fractal_tf_bars": int(get("fractal_tf_bars", 3)),
        "sr_touch_atr": float(get("sr_touch_atr", 1.2)),
        "min_pullback_atr": float(get("min_pullback_atr", 2.5)),
        "sr_stop_n_atr": float(get("sr_stop_n_atr", 2.5)),
        "sr_min_stop_atr": float(get("sr_min_stop_atr", 3.5)),
        "sr_max_stop_atr": float(get("sr_max_stop_atr", 6.0)),
        "stop_mode": str(get("stop_mode", "gate") or "gate"),
        "require_fresh_impulse": bool(get("require_fresh_impulse", True)),
        "one_pb_per_impulse": bool(get("one_pb_per_impulse", True)),
        "impulse_dedupe": bool(get("impulse_dedupe", True)),
        "impulse_rearm_bars": int(get("impulse_rearm_bars", 48)),
        "fractal_arm_bars": int(get("fractal_arm_bars", 36)),
        "init_stop_atr": float(get("init_stop_atr", 5.0)),
        "trail_activate_atr": float(get("trail_activate_atr", 3.5)),
        "long_trail_atr": float(get("long_trail_atr", 8.0)),
        "short_trail_atr": float(get("short_trail_atr", 5.4)),
        "short_trail_activate_atr": float(get("short_trail_activate_atr", 4.0)),
        "short_close_anchor": bool(get("short_close_anchor", True)),
        "lock_entry_atr": bool(get("lock_entry_atr", True)),
        "enable_reversal_exit": bool(get("enable_reversal_exit", True)),
        "cooldown_bars": int(get("cooldown_bars", 24)),
        "utc_day_roll": bool(get("utc_day_roll", True)),
        "min_day_bars": int(get("min_day_bars", 18)),
        "sizing_model": str(get("sizing_model", "risk") or "risk"),
        "risk_pct": float(get("risk_pct", 0.045)),
        "max_notional_frac": float(get("max_notional_frac", 0.90)),
        "target_vol_annual": float(get("target_vol_annual", 0.35)),
        "vol_lookback_d": int(get("vol_lookback_d", 20)),
        "max_gross_frac": float(get("max_gross_frac", 1.00)),
        "max_portfolio_heat": float(get("max_portfolio_heat", 0.06)),
        "concurrent_symbols": int(get("concurrent_symbols", 3)),
        "entry_mode": str(get("entry_mode", "signal") or "signal"),
        "random_entry_prob": float(get("random_entry_prob", 0.02)),
        "random_seed": int(get("random_seed", 7)),
        "trade_start": str(get("trade_start", "2024-01-01") or "2024-01-01"),
        "diag": int(get("diag", 0)),
    }


def _parse_trade_start(ms_epoch):
    """2024-01-01 UTC as an epoch in milliseconds (no datetime import needed)."""
    return int(ms_epoch)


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

    # numpy views: converting 240 rows per bar through Python floats dominates
    # the runtime on multi-year 1H series
    highs = bars["high"].to_numpy(dtype=float, copy=False)
    lows = bars["low"].to_numpy(dtype=float, copy=False)
    closes = bars["close"].to_numpy(dtype=float, copy=False)
    high, low, close = highs[-1], lows[-1], closes[-1]
    if close <= 0:
        return

    idx = st["idx"]
    st["idx"] = idx + 1

    prev_close = closes[-2]
    tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
    st["trs"].append(tr)
    if len(st["trs"]) > 64:
        st["trs"] = st["trs"][-64:]
    st["ema20_1h"] = (
        close if not st["ema20_1h"] else EMA20_ALPHA * close + (1 - EMA20_ALPHA) * st["ema20_1h"]
    )

    new_fractal = None
    if p["enable_sr_fractal_entry"]:
        new_fractal = _chanlun(st, highs, lows, closes, idx, p["fractal_tf_bars"])

    _roll_day(st, ts, high, low, close, p)

    if len(st["d_closes"]) < 55 or len(st["trs"]) < ATR_PERIOD_1H:
        st["diag"]["warmup"] += 1
        return

    trade_start_ms = 1704067200000
    if p["trade_start"] != "2024-01-01":
        # Accept any 2024+ date without importing datetime: only the year matters
        # for a warm-up boundary, so parse the leading 4 digits.
        try:
            trade_start_ms = _year_start_ms(int(str(p["trade_start"])[:4]))
        except (TypeError, ValueError):
            trade_start_ms = 1704067200000
    if ts < trade_start_ms:
        st["diag"]["warmup"] += 1
        return

    atr_d = _atr(st["d_trs"], ATR_PERIOD_D)
    atr_1h = _atr(st["trs"], ATR_PERIOD_1H)
    if atr_d <= 0 or atr_1h <= 0:
        return

    ema20_d, ema50_d = st["ema20_d"], st["ema50_d"]
    last_d_close = st["d_closes"][-1]
    if len(st["ema50_hist"]) >= 4:
        slope_up = (not p["require_ema50_slope"]) or (ema50_d > st["ema50_hist"][-4])
        slope_dn = (not p["require_ema50_slope"]) or (
            ema50_d < st["ema50_hist"][-4] and ema20_d < st["ema20_hist"][-4]
        )
    else:
        slope_up = not p["require_ema50_slope"]
        slope_dn = not p["require_ema50_slope"]
    allow_long = last_d_close > ema50_d and ema20_d > ema50_d and slope_up
    allow_short = last_d_close < ema50_d and ema20_d < ema50_d and slope_dn

    lb = int(p["channel_lookback"])
    prev_highs = highs[-(lb + 1):-1]
    prev_lows = lows[-(lb + 1):-1]
    h_ch = max(prev_highs)
    l_ch = min(prev_lows)

    _update_impulse(st, idx, close, h_ch, l_ch, allow_long, allow_short, p)

    amount = float(get_position(symbol).amount or 0.0)
    book = st["book"]

    # ------------------------------------------------------- manage position
    if amount != 0.0:
        is_long = amount > 0
        side = "long" if is_long else "short"
        if book["side"] != side:
            book.update(_empty_book())
            book["side"] = side
            book["entry"] = close
            book["atr"] = atr_1h
            book["stop"] = close - p["init_stop_atr"] * atr_1h if is_long else close + p["init_stop_atr"] * atr_1h
            book["highest"] = high
            book["lowest"] = low
            book["lowest_close"] = close
            book["idx"] = idx
        book["pending_bars"] = 0
        st["arm_long"] = None
        st["arm_short"] = None
        trail_atr = book["atr"] if p["lock_entry_atr"] else atr_1h

        if is_long and low <= book["stop"]:
            st["cooldown_until"] = idx + int(p["cooldown_bars"])
            # A trail exit and a hard stop are different events with the same
            # price check; the reason string is the only place the difference
            # survives into the trade log.
            order_target_percent(
                symbol, 0.0,
                reason="delphi_long_trail_stop" if book["trailed"] else "delphi_long_stop_triggered",
            )
            _reset_book(book)
            log.info("delphi long stop %.4f" % book["stop"])
            return
        if (not is_long) and high >= book["stop"]:
            st["cooldown_until"] = idx + int(p["cooldown_bars"])
            order_target_percent(
                symbol, 0.0,
                reason="delphi_short_trail_stop" if book["trailed"] else "delphi_short_stop_triggered",
            )
            _reset_book(book)
            return

        if high > book["highest"]:
            book["highest"] = high
        if low < book["lowest"]:
            book["lowest"] = low
        if close < book["lowest_close"]:
            book["lowest_close"] = close

        if p["enable_reversal_exit"]:
            reversal = (is_long and last_d_close < ema50_d and ema20_d < ema50_d) or (
                (not is_long) and last_d_close > ema50_d and ema20_d > ema50_d
            )
            if reversal:
                order_target_percent(symbol, 0.0, reason="delphi_daily_reversal_exit")
                _reset_book(book)
                return

        if is_long:
            gain_atr = (book["highest"] - book["entry"]) / book["atr"]
            if gain_atr >= p["trail_activate_atr"]:
                cand = book["highest"] - p["long_trail_atr"] * trail_atr
                if cand > book["stop"]:
                    book["stop"] = cand
                    book["trailed"] = True
        else:
            s_act = p["short_trail_activate_atr"] if p["short_trail_activate_atr"] > 0 else p["trail_activate_atr"]
            ref_low = book["lowest_close"] if p["short_close_anchor"] else book["lowest"]
            gain_atr = (book["entry"] - ref_low) / book["atr"]
            if gain_atr >= s_act:
                cand = ref_low + p["short_trail_atr"] * trail_atr
                if cand < book["stop"]:
                    book["stop"] = cand
                    book["trailed"] = True
        return

    # a fill may still be in flight: orders execute on the next bar's open
    if book["side"]:
        book["pending_bars"] += 1
        if book["pending_bars"] <= 2:
            return
        _reset_book(book)

    # ------------------------------------------------------ flat: exits of arms
    if st["arm_long"] is not None and (
        low < st["arm_long"]["f_lo"] or idx > st["arm_long"]["exp"] or not allow_long
    ):
        if idx > st["arm_long"]["exp"]:
            st["diag"]["arm_expired"] += 1
        else:
            st["diag"]["arm_invalidated"] += 1
        st["arm_long"] = None
    if st["arm_short"] is not None and (
        high > st["arm_short"]["f_hi"] or idx > st["arm_short"]["exp"] or not allow_short
    ):
        if idx > st["arm_short"]["exp"]:
            st["diag"]["arm_expired"] += 1
        else:
            st["diag"]["arm_invalidated"] += 1
        st["arm_short"] = None

    if not allow_long and not allow_short:
        st["diag"]["gate_no_trend"] += 1
        return

    if p["enable_sr_fractal_entry"] and new_fractal is not None:
        st["diag"]["fractals"] += 1
        ftype, f_hi, f_lo = new_fractal
        win_hi = highs[-97:-1]
        win_lo = lows[-97:-1]
        if len(win_hi) and len(win_lo):
            hi_96, lo_96 = max(win_hi), min(win_lo)
            if allow_long and ftype == "BOT":
                impulse_ok = _impulse_allows(st, True, p)
                if not impulse_ok:
                    _count_impulse_block(st)
                    hits = []
                else:
                    levels = [ema20_d, ema50_d]
                    if st["bull_neck"] is not None:
                        levels.append(st["bull_neck"])
                    hits = [lv for lv in levels if abs(f_lo - lv) <= p["sr_touch_atr"] * atr_1h]
                if hits and (hi_96 - f_lo) >= p["min_pullback_atr"] * atr_1h:
                    st["arm_long"] = {
                        "f_hi": f_hi,
                        "f_lo": f_lo,
                        "sup": min(min(hits), f_lo),
                        "exp": idx + int(p["fractal_arm_bars"]),
                    }
                    st["diag"]["armed_long"] += 1
                elif impulse_ok and hits:
                    st["diag"]["gate_pullback"] += 1
                elif impulse_ok:
                    st["diag"]["gate_sr_distance"] += 1
            elif allow_short and ftype == "TOP":
                impulse_ok = _impulse_allows(st, False, p)
                if not impulse_ok:
                    _count_impulse_block(st)
                    hits = []
                else:
                    levels = [ema20_d, ema50_d]
                    if st["bear_neck"] is not None:
                        levels.append(st["bear_neck"])
                    hits = [lv for lv in levels if abs(f_hi - lv) <= p["sr_touch_atr"] * atr_1h]
                if hits and (f_hi - lo_96) >= p["min_pullback_atr"] * atr_1h:
                    st["arm_short"] = {
                        "f_hi": f_hi,
                        "f_lo": f_lo,
                        "res": max(max(hits), f_hi),
                        "exp": idx + int(p["fractal_arm_bars"]),
                    }
                    st["diag"]["armed_short"] += 1
                elif impulse_ok and hits:
                    st["diag"]["gate_pullback"] += 1
                elif impulse_ok:
                    st["diag"]["gate_sr_distance"] += 1

    dist_atr_d = abs(close - ema50_d) / atr_d
    eff_max = p["max_dist_atr_d"] if allow_long else p["short_max_dist_atr_d"]
    if dist_atr_d <= p["min_dist_atr_d"]:
        st["diag"]["gate_dist_near"] += 1
        return
    if dist_atr_d >= eff_max:
        st["diag"]["gate_dist_far"] += 1
        return

    if p["sizing_model"] == "risk":
        zone = p["extended_size_mult"] if dist_atr_d >= p["soft_dist_atr_d"] else 1.0
        if allow_short:
            zone *= p["short_size_mult"]
    else:
        zone = 1.0

    if idx <= st["cooldown_until"]:
        st["diag"]["cooldown_blocked"] += 1
        return

    # ------------------------------------------- random-entry null hypothesis
    if p["entry_mode"] == "random":
        if st["rng"] == 0:
            st["rng"] = int(p["random_seed"])
        if (allow_long or allow_short) and _rand_frac(st) < p["random_entry_prob"]:
            stop_dist = (p["sr_min_stop_atr"] + p["sr_max_stop_atr"]) / 2.0 * atr_1h
            frac = _size_frac(st, close, stop_dist, atr_1h, 1.0, p)
            if frac > 0:
                is_long = bool(allow_long)
                _enter(st, symbol, book, idx, close, atr_1h, stop_dist, frac, is_long,
                       "delphi_random_control_entry")
        return

    # ------------------------------------------ 2A) S/R pullback + fractal
    if p["enable_sr_fractal_entry"]:
        arm = st["arm_long"]
        if allow_long and arm is not None and close > arm["f_hi"] and close > st["ema20_1h"] and close > closes[-2]:
            st["diag"]["confirmed"] += 1
            raw_stop = arm["sup"] - p["sr_stop_n_atr"] * atr_1h
            stop_dist = _resolve_stop(st, close, raw_stop, atr_1h, True, p["stop_mode"],
                                      p["sr_min_stop_atr"], p["sr_max_stop_atr"])
            st["arm_long"] = None
            if stop_dist is not None:
                frac = _size_frac(st, close, stop_dist, atr_1h, zone, p)
                if frac > 0:
                    _enter(st, symbol, book, idx, close, atr_1h, stop_dist, frac, True,
                           "delphi_long_sr_bottom_fractal")
                    st["bull_used"] = True
                    return

        arm = st["arm_short"]
        if allow_short and arm is not None and close < arm["f_lo"] and close < st["ema20_1h"] and close < closes[-2]:
            st["diag"]["confirmed"] += 1
            raw_stop = arm["res"] + p["sr_stop_n_atr"] * atr_1h
            stop_dist = _resolve_stop(st, close, raw_stop, atr_1h, False, p["stop_mode"],
                                      p["sr_min_stop_atr"], p["sr_max_stop_atr"])
            st["arm_short"] = None
            if stop_dist is not None:
                frac = _size_frac(st, close, stop_dist, atr_1h, zone, p)
                if frac > 0:
                    _enter(st, symbol, book, idx, close, atr_1h, stop_dist, frac, False,
                           "delphi_short_sr_top_fractal")
                    st["bear_used"] = True
                    return

    if not p["enable_breakout_entry"]:
        return

    # ------------------------------------------ 2B) Donchian breakout engine
    prev_atr_1h = _atr(st["trs"][:-1], ATR_PERIOD_1H)
    upper_ch = h_ch + p["channel_atr_mult"] * prev_atr_1h
    lower_ch = l_ch - p["channel_atr_mult"] * prev_atr_1h
    rec6_lo = min(lows[-6:])
    pri6_lo = min(lows[-12:-6])
    rec6_hi = max(highs[-6:])
    pri6_hi = max(highs[-12:-6])
    brk_long = close > upper_ch if p["require_close_breakout"] else high > upper_ch
    brk_short = close < lower_ch if p["require_close_breakout"] else low < lower_ch

    if allow_long and brk_long and rec6_lo >= pri6_lo and close > closes[-2] and close > st["ema20_1h"]:
        stop_dist = p["init_stop_atr"] * atr_1h
        frac = _size_frac(st, close, stop_dist, atr_1h, zone, p)
        if frac > 0:
            _enter(st, symbol, book, idx, close, atr_1h, stop_dist, frac, True,
                   "delphi_long_extended_tier" if dist_atr_d >= p["soft_dist_atr_d"] else "delphi_long_core_corridor")
            st["bull_used"] = True
            return

    if allow_short and brk_short and rec6_hi <= pri6_hi and close < closes[-2] and close < st["ema20_1h"]:
        stop_dist = p["init_stop_atr"] * atr_1h
        frac = _size_frac(st, close, stop_dist, atr_1h, zone, p)
        if frac > 0:
            _enter(st, symbol, book, idx, close, atr_1h, stop_dist, frac, False,
                   "delphi_short_extended_tier" if dist_atr_d >= p["soft_dist_atr_d"] else "delphi_short_core_corridor")
            st["bear_used"] = True


def after_trading_end(context, data):
    """Say why the run was quiet, in numbers, when `diag` is on.

    A strategy that fires four times in two years is indistinguishable from one
    that is broken: the return column is the same kind of noise either way. The
    counters below say which gate was responsible, so the next change is a
    measurement rather than a guess.

    This hook runs at the end of *every* bar, not once per backtest, so it emits
    a cumulative line every DIAG_EVERY bars: the last line is the funnel, the
    intermediate ones show it filling. Off by default, and it costs one modulo
    per bar when on.
    """
    p = _read_params(context)
    if not p["diag"]:
        return
    diag = g.st["diag"]
    if diag["bars"] == 0 or diag["bars"] % DIAG_EVERY:
        return
    log.info("[diag] " + " ".join("%s=%d" % (key, diag[key]) for key in diag.keys()))


def _year_start_ms(year):
    """Epoch ms of 00:00 UTC on Jan 1 of ``year`` (leap-year aware)."""
    days = 0
    for y in range(1970, int(year)):
        days += 366 if (y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)) else 365
    return days * DAY_MS


def _enter(st, symbol, book, idx, close, atr, stop_dist, frac, is_long, reason):
    target = frac if is_long else -frac
    order_target_percent(symbol, target, reason=reason)
    book.update(_empty_book())
    book["side"] = "long" if is_long else "short"
    book["entry"] = close
    book["atr"] = atr
    book["stop"] = close - stop_dist if is_long else close + stop_dist
    book["highest"] = close
    book["lowest"] = close
    book["lowest_close"] = close
    book["idx"] = idx
    st["diag"]["entries"] += 1
    st["arm_long"] = None
    st["arm_short"] = None
