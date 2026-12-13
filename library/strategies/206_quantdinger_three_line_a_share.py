"""
Three-Line Dingqiankun — A-share daily trend (long only)

三线定乾坤：以价格均线为主线，配合 5/60 日量能均线确认，趋势跟踪、只做多。
Default config is the tuned variant (ma_len=40, volume confirmation off) — the
parameter sweep showed the volume filter hurts and a slower MA is more robust.
Four run modes via parameters:
  - tuned    : use_slope_filter=0, stop_pct=0.0, use_volume=0, ma_len=40 (DEFAULT)
  - literal  : use_slope_filter=0, stop_pct=0.0, use_volume=1, ma_len=25
  - hardened : use_slope_filter=1, stop_pct=0.08, use_volume=1, ma_len=25
  - random   : entry_mode=1 (null control — random entry timing, same exits)

Indicators: MA(ma_len) price line, VMA5 / VMA60 volume lines.
Edit `g.symbol` below to point at the instrument you want to backtest.
Defaults to 贵州茅台 600519.SH on the CNStock daily feed.
"""

# @param target_pct float 0.95 range=0.05:1:0.05
# @param ma_len int 40 range=5:120:1
# @param below_days int 5 range=0:30:1
# @param vol_mult_lo float 1.5 range=1.0:4.0:0.1
# @param vol_mult_hi float 2.5 range=1.0:6.0:0.1
# @param recent_cross_window int 5 range=1:20:1
# @param pullback_window int 10 range=2:40:1
# @param touch_pct float 0.03 range=0.005:0.15:0.005
# @param near_pct float 0.15 range=0.02:0.60:0.02
# @param exit_buffer float 0.0 range=0.0:0.10:0.005
# @param stop_pct float 0.0 range=0.0:0.50:0.01
# @param use_slope_filter int 0 range=0:1:1
# @param use_volume int 0 range=0:1:1
# @param entry_mode int 0 range=0:1:1
# @param random_prob float 0.02 range=0.0:0.5:0.001


def initialize(context):
    g.symbol = "CNStock:600519.SH"
    context.set_universe([g.symbol])
    context.set_benchmark(g.symbol)
    context.subscribe(frequency="1d", fields=["open", "high", "low", "close", "volume"])
    context.set_warmup(180)
    context.set_metadata(direction_mode="long_only", strategy_family="trend")
    context.allow_leverage(max_leverage=1)
    g.entry_price = 0.0
    g.was_long = False


def _sma_ending(values, n, end):
    start = end - n
    if start < 0:
        return None
    return sum(values[start:end]) / float(n)


def _ma_rising(closes, n, look):
    now = _sma_ending(closes, n, len(closes))
    past = _sma_ending(closes, n, len(closes) - look)
    if now is None or past is None:
        return False
    return now > past


def _recent_vma_cross_up(vols, window):
    for k in range(window):
        end = len(vols) - k
        a5 = _sma_ending(vols, 5, end)
        a60 = _sma_ending(vols, 60, end)
        b5 = _sma_ending(vols, 5, end - 1)
        b60 = _sma_ending(vols, 60, end - 1)
        if None in (a5, a60, b5, b60):
            continue
        if a5 > a60 and b5 <= b60:
            return True
    return False


def _touched_ma_recently(closes, n, window, touch_pct):
    for k in range(window):
        end = len(closes) - k
        ma = _sma_ending(closes, n, end)
        if ma is None or ma <= 0:
            continue
        if abs(closes[end - 1] - ma) / ma <= touch_pct:
            return True
    return False


def _vma_converged_recently(vols, window, near_pct):
    for k in range(window):
        end = len(vols) - k
        a5 = _sma_ending(vols, 5, end)
        a60 = _sma_ending(vols, 60, end)
        if a5 is None or a60 is None or a60 <= 0:
            continue
        if abs(a5 - a60) / a60 <= near_pct:
            return True
    return False


def handle_data(context, data):
    p = context.params
    target_pct = float(p.get("target_pct", 0.95))
    ma_len = int(p.get("ma_len", 40))
    below_days = int(p.get("below_days", 5))
    vol_mult_lo = float(p.get("vol_mult_lo", 1.5))
    vol_mult_hi = float(p.get("vol_mult_hi", 2.5))
    cross_window = int(p.get("recent_cross_window", 5))
    pullback_window = int(p.get("pullback_window", 10))
    touch_pct = float(p.get("touch_pct", 0.03))
    near_pct = float(p.get("near_pct", 0.15))
    exit_buffer = float(p.get("exit_buffer", 0.0))
    stop_pct = float(p.get("stop_pct", 0.0))
    use_slope = int(p.get("use_slope_filter", 0)) == 1
    use_volume = int(p.get("use_volume", 0)) == 1
    entry_mode = int(p.get("entry_mode", 0))
    random_prob = float(p.get("random_prob", 0.02))

    need = ma_len + 60 + max(below_days, cross_window, pullback_window) + 5
    bars = get_history(need, "1d", ["close", "volume"], g.symbol)
    if bars is None or len(bars) < ma_len + 61:
        return

    closes = [float(x) for x in bars["close"].tolist()]
    vols = [float(x) for x in bars["volume"].tolist()]
    n = len(closes)
    close = closes[-1]
    prev_close = closes[-2]
    vol = vols[-1]
    prev_vol = vols[-2]

    ma = _sma_ending(closes, ma_len, n)
    ma_prev = _sma_ending(closes, ma_len, n - 1)
    vma5 = _sma_ending(vols, 5, n)
    vma60 = _sma_ending(vols, 60, n)
    if None in (ma, ma_prev, vma5, vma60) or ma <= 0 or vma60 <= 0:
        return

    amount = float(get_position(g.symbol).amount or 0.0)
    in_pos = amount > 0
    if in_pos and not g.was_long:
        g.entry_price = close
    if not in_pos:
        g.entry_price = 0.0
    g.was_long = in_pos

    vma_up = vma5 > vma60

    if in_pos:
        ma_break = close < ma * (1.0 - exit_buffer)
        washout = use_volume and vma_up and vol < vma60 and abs(close - ma) / ma <= touch_pct
        if washout:
            ma_break = False
        vol_dead = use_volume and vma5 < vma60
        hard_stop = stop_pct > 0.0 and g.entry_price > 0.0 and close < g.entry_price * (1.0 - stop_pct)
        if ma_break or vol_dead or hard_stop:
            order_target_percent(g.symbol, 0.0, reason="three_line_exit")
        return

    if entry_mode == 1:
        t = bars.index[-1]
        seed = int(t.year) * 10000 + int(t.month) * 100 + int(t.day)
        rnd = ((seed * 2654435761) % 10000) / 10000.0
        if rnd < random_prob:
            order_target_percent(g.symbol, target_pct, reason="random_entry")
        return

    suppressed = True
    for k in range(1, below_days + 1):
        end = n - k
        m = _sma_ending(closes, ma_len, end)
        if m is None or closes[end - 1] >= m:
            suppressed = False
            break

    price_cross_up = prev_close <= ma_prev and close > ma
    vol_mult = (vol / prev_vol) if prev_vol > 0 else 0.0
    vol_band = vol_mult_lo <= vol_mult <= vol_mult_hi

    entry_a = price_cross_up and suppressed and vol_band
    if use_volume:
        entry_a = entry_a and vma_up and _recent_vma_cross_up(vols, cross_window)
    if use_slope:
        entry_a = entry_a and _ma_rising(closes, ma_len, 5)

    touched = _touched_ma_recently(closes, ma_len, pullback_window, touch_pct)
    reclaim = close > ma and close > prev_close
    vma_near = abs(vma5 - vma60) / vma60 <= near_pct
    entry_b = touched and reclaim
    if use_volume:
        entry_b = entry_b and vma_up and (vma_near or _vma_converged_recently(vols, pullback_window, near_pct))
    if use_slope:
        entry_b = entry_b and _ma_rising(closes, ma_len, 5)

    if entry_a or entry_b:
        order_target_percent(g.symbol, target_pct,
                             reason="three_line_entry_a" if entry_a else "three_line_entry_b")
