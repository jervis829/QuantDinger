"""Delphi II v6.0 -- volatility-targeted rebuild of the v5.1 structure build.

Why a separate file
-------------------
v5.0's position size is decided by

    qty = min(risk_pct * eq / max(stop_dist, 5*ATR),  0.90 * eq * zone_mult / price)

On crypto 1H data the second term always wins (1H ATR is ~0.3-0.6% of price,
so 5*ATR is ~1.5-3% of price, i.e. the sizing denominator is far below
``risk_pct = 4.5%``).  The strategy therefore ran at ~90% notional per symbol
scaled by a *hand-tuned distance corridor*:

    zone_mult = 0.55 if |close - EMA50| >= 2.8*ATR_D else 1.0
    zone_mult *= 0.50 for shorts

That corridor is a crude volatility proxy implemented with four parameters
(``soft_dist_atr_d``, ``max_dist_atr_d``, ``short_max_dist_atr_d``,
``extended_size_mult``) plus ``short_size_mult``.  v6.0 replaces all five with
one explicit, measured quantity: realised volatility.

    notional_frac = clamp(target_vol / realised_vol_20d, 0, max_gross_frac)
    qty           = min(notional_frac * eq, risk_budget * eq * price / stop_dist) / price

Consequences:

*   BTC / ETH / SOL runs become comparable: 35% vol is 35% vol on every symbol,
    instead of "90% notional" meaning three different risk levels.
*   "Do not chase extended price" is now handled by *risk*, not by a distance
    threshold: a blow-off top has high realised vol and therefore a small
    position.  A single hard veto (``max_dist_atr_d``) remains as a circuit
    breaker, but it no longer scales size.
*   ``risk_pct`` is gone.  Risk per trade is the *output* of the model:
    ``risk_budget / concurrent_symbols`` with the binding stop distance.
*   Portfolio heat is enforceable per symbol without platform support: the
    run is per-symbol, so the strategy divides the heat budget by the number
    of symbols it assumes will be held at the same time
    (``assumed_concurrent_symbols``).  Three correlated crypto majors at 90%
    notional each was ~270% gross for one account; at a 6% heat budget and a
    ~5xATR stop the same book is ~15-20% gross.

Removed on purpose (all were either dead or dominated)
------------------------------------------------------
*   1H Donchian breakout engine (``enable_breakout_entry``) -- disabled in the
    v5.0 payload; shipping a second, unvalidated entry path behind a flag is
    a live risk, not an option.
*   Short TP1 scale-out -- disabled in the payload, hardcoded 0.15/2.0 ATR
    magic numbers, never measured.
*   Stagnation exit -- disabled in the payload.
*   ``sr_stop_mode="clamp"`` -- the clamp was the defect, not a feature.

Kept identical to v5.1 (so an A/B isolates sizing)
--------------------------------------------------
Trend gates, Chanlun inclusion merging + 3-bar fractals, S/R touch + pullback
depth filters, impulse dedupe, structural stop *gate*, stop cooldown,
chandelier trails with a single ATR definition, daily reversal exit,
UTC daily aggregation, deterministic random-entry control.
"""

from decimal import Decimal, ROUND_DOWN, ROUND_UP

from pydantic import BaseModel

from quant_platform.core.enums import OrderType, SignalAction
from quant_platform.core.interfaces import Strategy
from quant_platform.core.models import Bar, Signal
from quant_platform.strategy.ui_meta import ui_param

DAY_MS = 86_400_000


class DelphiParams(BaseModel):
    # ---------------------------------------------------------------- signal
    min_day_bars: int = ui_param(
        18, ge=1, le=24, ui_group="signal", unit="Bars",
        description="单日最少1H根数，不足则丢弃该日（防止数据缺口污染日线EMA/ATR）",
    )
    min_dist_atr_d: Decimal = ui_param(
        Decimal("0.20"), ui_group="signal", unit="ATR_D",
        description="价格距日线EMA50最小偏离倍数（贴均线震荡不入场）",
    )
    max_dist_atr_d: Decimal = ui_param(
        Decimal("5.5"), ui_group="signal", unit="ATR_D",
        description="极端偏离熔断线：超过则不入场（仅熔断，不再缩放仓位）",
    )
    channel_lookback: int = ui_param(
        48, ge=10, le=96, ui_group="signal", unit="Bars",
        description="1H突破通道回看K线根数（用于构造顶底转换颈线）",
    )
    require_ema50_slope: bool = ui_param(
        True, ui_group="signal",
        description="要求日线EMA50斜率与开仓方向一致（过滤震荡期均线横盘假信号）",
    )
    entry_mode: str = ui_param(
        "signal", ui_group="signal",
        description="signal=真实信号；random=随机入场对照（同趋势门/同止损/同仓位）",
    )
    random_entry_prob: Decimal = ui_param(
        Decimal("0.02"), ui_group="signal", unit="Prob/Bar",
        description="随机对照模式每根K线入场概率",
    )
    random_seed: int = ui_param(
        7, ui_group="signal", description="随机对照模式种子（确定性LCG）",
    )
    fractal_tf_bars: int = ui_param(
        3, ge=1, le=8, ui_group="signal", unit="Bars",
        description="分型K线聚合周期（3根1H=3H级别分型，执行缠论包含合并）",
    )
    sr_touch_atr: Decimal = ui_param(
        Decimal("1.2"), ui_group="signal", unit="ATR_1H",
        description="分型极值触及日线EMA20/EMA50或颈线的最大容差倍数",
    )
    min_pullback_atr: Decimal = ui_param(
        Decimal("2.5"), ui_group="signal", unit="ATR_1H",
        description="距近96H波段极值的最小有效回调/反抽幅度",
    )
    # ------------------------------------------------------------ structure
    sr_stop_n_atr: Decimal = ui_param(
        Decimal("2.5"), ui_group="risk_sizing", unit="ATR_1H",
        description="结构止损置于支撑/阻力位外侧 n × 1H_ATR 的缓冲倍数",
    )
    sr_min_stop_atr: Decimal = ui_param(
        Decimal("3.5"), ui_group="risk_sizing", unit="ATR_1H",
        description="结构止损最小呼吸空间（低于此值放弃交易）",
    )
    sr_max_stop_atr: Decimal = ui_param(
        Decimal("6.0"), ui_group="risk_sizing", unit="ATR_1H",
        description="结构止损最大风险宽度（高于此值放弃交易）",
    )
    one_pb_per_impulse: bool = ui_param(
        True, ui_group="signal", description="单轮脉冲仅允许首次有效回踩分型入场",
    )
    impulse_dedupe: bool = ui_param(
        True, ui_group="signal", description="脉冲去重：入场后需新脉冲才可再次入场",
    )
    impulse_rearm_bars: int = ui_param(
        48, ge=0, le=240, ui_group="signal", unit="Bars",
        description="旧脉冲失效后需等待的根数才允许重新计为新脉冲",
    )
    fractal_arm_bars: int = ui_param(
        36, ge=6, le=96, ui_group="signal", unit="Bars",
        description="分型确立后等待1H实体突破颈线的最大有效根数",
    )
    # -------------------------------------------------------------- sizing
    target_vol_annual: Decimal = ui_param(
        Decimal("0.35"), ui_group="risk_sizing", unit="Ann.Vol",
        description="目标年化波动率（仓位按 target/realised 缩放；0.35=35%）",
    )
    vol_lookback_d: int = ui_param(
        20, ge=5, le=90, ui_group="risk_sizing", unit="Days",
        description="已实现波动率回看日数（基于日线收盘对数收益）",
    )
    max_gross_frac: Decimal = ui_param(
        Decimal("1.00"), ui_group="risk_sizing", unit="Ratio",
        description="单标的名义敞口上限（相对净值）",
    )
    max_portfolio_heat: Decimal = ui_param(
        Decimal("0.06"), ui_group="risk_sizing", unit="Ratio",
        description="组合总止损风险预算（各标的到止损位同时亏损之和占净值比例）",
    )
    assumed_concurrent_symbols: int = ui_param(
        3, ge=1, le=10, ui_group="risk_sizing",
        description="假设同时持仓标的数，用于把组合热预算拆成单标的上限",
    )
    min_notional_frac: Decimal = ui_param(
        Decimal("0.02"), ui_group="risk_sizing", unit="Ratio",
        description="最小名义敞口，低于此值不下单（避免碎单被手续费吃掉）",
    )
    cooldown_bars: int = ui_param(
        24, ge=0, le=240, ui_group="risk_sizing", unit="Bars",
        description="止损离场后的冷却根数，冷却期内禁止新开仓",
    )
    # ------------------------------------------------------------ execution
    init_stop_atr: Decimal = ui_param(
        Decimal("5.0"), ui_group="risk_sizing", unit="ATR_1H",
        description="初始硬止损距离上限参考（1H ATR倍数）",
    )
    trail_activate_atr: Decimal = ui_param(
        Decimal("3.5"), ui_group="risk_sizing", unit="ATR_1H",
        description="移动止损激活浮盈阈值（1H ATR倍数）",
    )
    long_trail_atr: Decimal = ui_param(
        Decimal("8.0"), ui_group="risk_sizing", unit="ATR_1H",
        description="多单吊灯移动止损回撤距离",
    )
    short_trail_atr: Decimal = ui_param(
        Decimal("5.4"), ui_group="risk_sizing", unit="ATR_1H",
        description="空单吊灯移动止损回撤距离",
    )
    short_trail_activate_atr: Decimal = ui_param(
        Decimal("4.0"), ui_group="risk_sizing", unit="ATR_1H",
        description="空单独立跟踪激活阈值（0=沿用trail_activate_atr）",
    )
    short_close_anchor: bool = ui_param(
        True, ui_group="execution", description="空单以1H收盘最低价锚定浮盈",
    )
    short_close_confirm_trail: bool = ui_param(
        True, ui_group="execution", description="空单跟踪止盈要求1H实体收盘确认",
    )
    lock_entry_atr: bool = ui_param(
        True, ui_group="execution", description="全程锁定开仓ATR（激活与距离同一ATR定义）",
    )
    enable_reversal_exit: bool = ui_param(
        True, ui_group="execution", description="日线EMA20/EMA50共振趋势反转主动平仓",
    )
    trade_start_ms: int = ui_param(
        1704067200000, ui_group="execution",
        description="信号生效起始时间戳(ms)，此前仅做指标预热",
    )
    sizing_telemetry: bool = ui_param(
        True, ui_group="execution", description="记录定仓约束与实际止损风险",
    )


class DelphiStrategy(Strategy):
    ParamModel = DelphiParams

    def on_start(self):
        self._bars = []
        self._trs_1h = []
        self._daily_closes = []
        self._daily_trs = []
        self._ema20_d = None
        self._ema50_d = None
        self._ema20_d_hist = []
        self._ema50_d_hist = []
        self._ema20_1h = None
        self._cur_day_bars = []
        self._day_key = None
        self._entry_px = Decimal("0")
        self._entry_atr = Decimal("0")
        self._entry_bar_idx = 0
        self._stop_px = Decimal("0")
        self._trail_px = Decimal("0")
        self._highest = Decimal("0")
        self._lowest = Decimal("0")
        self._lowest_close = Decimal("0")
        self._fractal_tf_buf = []
        self._cl_merged = []
        self._armed_long = None
        self._armed_short = None
        self._bull_impulse_ready = False
        self._bull_impulse_used = False
        self._bull_impulse_stamp = None
        self._bull_neck_px = None
        self._bear_impulse_ready = False
        self._bear_impulse_used = False
        self._bear_impulse_stamp = None
        self._bear_neck_px = None
        self._cooldown_until = -1
        # params may be injected after on_start() by the runtime: stay defensive
        _p = getattr(self, "params", None)
        self._rng = int(_p.random_seed) if _p is not None else 7
        self._diag = {
            "entries": 0,
            "stop_rejected_wide": 0,
            "stop_rejected_tight": 0,
            "binding_vol": 0,
            "binding_heat": 0,
            "cooldown_blocked": 0,
            "days_dropped": 0,
            "below_min_notional": 0,
            "last_notional_frac": Decimal("0"),
            "last_planned_risk_pct": Decimal("0"),
        }
        return None

    def diagnostics(self):
        return dict(self._diag)

    # -------------------------------------------------------------- helpers
    def _calc_atr(self, trs, window):
        if not trs:
            return Decimal("0")
        sub = trs[-window:]
        return sum(sub, Decimal("0")) / Decimal(len(sub))

    def _close_daily_candle(self):
        bars = self._cur_day_bars
        if len(bars) < self.params.min_day_bars:
            self._diag["days_dropped"] += 1
            self._cur_day_bars = []
            return
        alpha20 = Decimal("2") / Decimal("21")
        alpha50 = Decimal("2") / Decimal("51")
        d_hi = max(x.high for x in bars)
        d_lo = min(x.low for x in bars)
        d_cl = bars[-1].close
        if not self._daily_closes:
            d_tr = d_hi - d_lo
        else:
            prev_dc = self._daily_closes[-1]
            d_tr = max(d_hi - d_lo, abs(d_hi - prev_dc), abs(d_lo - prev_dc))
        self._daily_closes.append(d_cl)
        self._daily_trs.append(d_tr)
        self._ema20_d = (
            d_cl if self._ema20_d is None else (alpha20 * d_cl + (Decimal("1") - alpha20) * self._ema20_d)
        )
        self._ema50_d = (
            d_cl if self._ema50_d is None else (alpha50 * d_cl + (Decimal("1") - alpha50) * self._ema50_d)
        )
        self._ema20_d_hist.append(self._ema20_d)
        self._ema50_d_hist.append(self._ema50_d)
        self._cur_day_bars = []

    def _roll_day(self, bar):
        key = int(bar.open_time_ms) // DAY_MS
        if self._day_key is None:
            self._day_key = key
            self._cur_day_bars = [bar]
            return
        if key == self._day_key:
            self._cur_day_bars.append(bar)
            return
        self._close_daily_candle()
        self._day_key = key
        self._cur_day_bars = [bar]

    def _update_impulse(self, idx, bar, h_ch, l_ch, allow_long, allow_short):
        if not allow_long:
            self._bull_impulse_ready = False
            self._bull_impulse_used = False
            self._bull_impulse_stamp = None
            self._bull_neck_px = None
        else:
            if self._bull_neck_px is not None and bar.close < self._bull_neck_px:
                self._bull_impulse_ready = False
                self._bull_impulse_used = False
                self._bull_impulse_stamp = None
            if bar.close > h_ch:
                self._bull_neck_px = h_ch
                self._bull_impulse_ready = True
                can_rearm = (
                    (not self.params.impulse_dedupe)
                    or self._bull_impulse_stamp is None
                    or (idx - self._bull_impulse_stamp) >= self.params.impulse_rearm_bars
                )
                if can_rearm:
                    self._bull_impulse_used = False
                    self._bull_impulse_stamp = idx
        if not allow_short:
            self._bear_impulse_ready = False
            self._bear_impulse_used = False
            self._bear_impulse_stamp = None
            self._bear_neck_px = None
        else:
            if self._bear_neck_px is not None and bar.close > self._bear_neck_px:
                self._bear_impulse_ready = False
                self._bear_impulse_used = False
                self._bear_impulse_stamp = None
            if bar.close < l_ch:
                self._bear_neck_px = l_ch
                self._bear_impulse_ready = True
                can_rearm = (
                    (not self.params.impulse_dedupe)
                    or self._bear_impulse_stamp is None
                    or (idx - self._bear_impulse_stamp) >= self.params.impulse_rearm_bars
                )
                if can_rearm:
                    self._bear_impulse_used = False
                    self._bear_impulse_stamp = idx

    def _impulse_allows(self, is_long):
        if not self.params.one_pb_per_impulse:
            return True
        if is_long:
            if not self._bull_impulse_ready:
                return False
            return not (self.params.impulse_dedupe and self._bull_impulse_used)
        if not self._bear_impulse_ready:
            return False
        return not (self.params.impulse_dedupe and self._bear_impulse_used)

    def _resolve_struct_stop(self, close, raw_stop, atr, is_long):
        dist = (close - raw_stop) if is_long else (raw_stop - close)
        if dist < self.params.sr_min_stop_atr * atr:
            self._diag["stop_rejected_tight"] += 1
            return None
        if dist > self.params.sr_max_stop_atr * atr:
            self._diag["stop_rejected_wide"] += 1
            return None
        return dist

    def _in_cooldown(self, idx):
        if idx <= self._cooldown_until:
            self._diag["cooldown_blocked"] += 1
            return True
        return False

    def _trail_atr(self, cur_atr_1h):
        return self._entry_atr if self.params.lock_entry_atr else cur_atr_1h

    def _rand_frac(self):
        self._rng = (self._rng * 1103515245 + 12345) % 2147483648
        return Decimal(self._rng) / Decimal(2147483648)

    def _realised_vol_annual(self):
        """Annualised stdev of daily log returns over vol_lookback_d days."""
        window = int(self.params.vol_lookback_d)
        closes = self._daily_closes[-(window + 1):]
        if len(closes) < window + 1:
            return None
        rets = []
        for i in range(1, len(closes)):
            prev = closes[i - 1]
            cur = closes[i]
            if prev <= Decimal("0") or cur <= Decimal("0"):
                return None
            rets.append((cur / prev).ln())
        n = len(rets)
        mean = sum(rets, Decimal("0")) / Decimal(n)
        var = sum(((r - mean) * (r - mean) for r in rets), Decimal("0")) / Decimal(n - 1)
        if var <= Decimal("0"):
            return None
        return var.sqrt() * Decimal(365).sqrt()

    def _size_qty(self, eq_usdt, close, stop_dist, step_q, min_qty):
        """[v6] Vol-targeted size, capped by the per-symbol heat budget."""
        rv = self._realised_vol_annual()
        if rv is None or rv <= Decimal("0"):
            # not enough daily history: stay out rather than guess a size
            return Decimal("0")
        vol_frac = self.params.target_vol_annual / rv
        if vol_frac > self.params.max_gross_frac:
            vol_frac = self.params.max_gross_frac
        if vol_frac < Decimal("0"):
            vol_frac = Decimal("0")
        risk_budget = self.params.max_portfolio_heat / Decimal(
            max(1, int(self.params.assumed_concurrent_symbols))
        )
        # loss at the stop for notional N is N * stop_dist / close, so a heat
        # budget of risk_budget*eq allows N/eq = risk_budget * close / stop_dist
        heat_frac = (
            risk_budget * close / stop_dist if stop_dist > Decimal("0") else Decimal("0")
        )
        if heat_frac <= vol_frac:
            frac = heat_frac
            self._diag["binding_heat"] += 1
        else:
            frac = vol_frac
            self._diag["binding_vol"] += 1
        if self.params.sizing_telemetry:
            self._diag["last_notional_frac"] = frac
            self._diag["last_planned_risk_pct"] = (frac * stop_dist) / close
        if frac < self.params.min_notional_frac:
            self._diag["below_min_notional"] += 1
            return Decimal("0")
        qty = ((eq_usdt * frac) / close).quantize(step_q, rounding=ROUND_DOWN)
        if qty < min_qty:
            return Decimal("0")
        return qty

    def _mark_entry(self, bar, idx, atr, stop_px):
        self._entry_px = bar.close
        self._entry_atr = atr
        self._entry_bar_idx = idx
        self._highest = bar.high
        self._lowest = bar.low
        self._lowest_close = bar.close
        self._stop_px = stop_px
        self._trail_px = stop_px
        self._diag["entries"] += 1

    # ------------------------------------------------------------- main loop
    def on_bar(self, bar: Bar):
        idx = len(self._bars)
        if idx == 0:
            tr_1h = bar.high - bar.low
        else:
            prev_c = self._bars[-1].close
            tr_1h = max(bar.high - bar.low, abs(bar.high - prev_c), abs(bar.low - prev_c))
        self._bars.append(bar)
        self._trs_1h.append(tr_1h)

        alpha20 = Decimal("2") / Decimal("21")
        if self._ema20_1h is None:
            self._ema20_1h = bar.close
        else:
            self._ema20_1h = alpha20 * bar.close + (Decimal("1") - alpha20) * self._ema20_1h

        new_fractal = None
        self._fractal_tf_buf.append((bar.high, bar.low, bar.close, idx))
        if len(self._fractal_tf_buf) >= self.params.fractal_tf_bars:
            thi = max(x[0] for x in self._fractal_tf_buf)
            tlo = min(x[1] for x in self._fractal_tf_buf)
            tcl = self._fractal_tf_buf[-1][2]
            tidx = self._fractal_tf_buf[-1][3]
            self._fractal_tf_buf = []
            if not self._cl_merged:
                self._cl_merged.append([thi, tlo, tcl, tidx])
            else:
                ph, pl, pc, pidx = self._cl_merged[-1]
                if (thi <= ph and tlo >= pl) or (thi >= ph and tlo <= pl):
                    up_dir = True if len(self._cl_merged) < 2 else (ph >= self._cl_merged[-2][0])
                    if up_dir:
                        self._cl_merged[-1] = [max(thi, ph), max(tlo, pl), tcl, tidx]
                    else:
                        self._cl_merged[-1] = [min(thi, ph), min(tlo, pl), tcl, tidx]
                else:
                    self._cl_merged.append([thi, tlo, tcl, tidx])
                    if len(self._cl_merged) > 32:
                        self._cl_merged.pop(0)
                    if len(self._cl_merged) >= 3:
                        k1 = self._cl_merged[-3]
                        k2 = self._cl_merged[-2]
                        k3 = self._cl_merged[-1]
                        if k2[1] < k1[1] and k2[1] < k3[1] and k2[0] < k1[0] and k2[0] < k3[0]:
                            new_fractal = ("BOT", k2[0], k2[1], k2[3])
                        elif k2[0] > k1[0] and k2[0] > k3[0] and k2[1] > k1[1] and k2[1] > k3[1]:
                            new_fractal = ("TOP", k2[0], k2[1], k2[3])

        self._roll_day(bar)

        lb = self.params.channel_lookback
        if len(self._daily_closes) < 55 or len(self._bars) < max(241, lb + 5):
            return None

        ema20_d = self._ema20_d
        ema50_d = self._ema50_d
        last_d_close = self._daily_closes[-1]
        slope_up = (not self.params.require_ema50_slope) or (ema50_d > self._ema50_d_hist[-4])
        slope_dn = (not self.params.require_ema50_slope) or (
            ema50_d < self._ema50_d_hist[-4] and ema20_d < self._ema20_d_hist[-4]
        )
        allow_long = last_d_close > ema50_d and ema20_d > ema50_d and slope_up
        allow_short = last_d_close < ema50_d and ema20_d < ema50_d and slope_dn

        prev_win = self._bars[-(lb + 1): -1]
        h_ch = max(x.high for x in prev_win)
        l_ch = min(x.low for x in prev_win)

        self._update_impulse(idx, bar, h_ch, l_ch, allow_long, allow_short)

        if bar.open_time_ms < self.params.trade_start_ms and bar.interval == "1h":
            return None

        atr_d = self._calc_atr(self._daily_trs, 14)
        cur_atr_1h = self._calc_atr(self._trs_1h, 14)
        if atr_d <= Decimal("0") or cur_atr_1h <= Decimal("0"):
            return None

        spec = self.ctx.data.get_symbol_spec(bar.exchange, bar.symbol)
        tick = spec.tick_size
        step_q = spec.step_size
        pos = self.ctx.get_position(bar.exchange, bar.symbol)
        pos_qty = pos.quantity if pos is not None else Decimal("0")

        # ------------------------------------------------ 1) manage position
        if pos_qty != Decimal("0"):
            self._armed_long = None
            self._armed_short = None
            is_long = pos_qty > Decimal("0")
            trail_atr = self._trail_atr(cur_atr_1h)

            if is_long and bar.low <= self._stop_px:
                self._cooldown_until = idx + int(self.params.cooldown_bars)
                q_stop = max(tick, self._stop_px.quantize(tick, rounding=ROUND_DOWN))
                return [
                    Signal(
                        strategy_id=self.ctx.config.strategy_id,
                        exchange=bar.exchange,
                        symbol=bar.symbol,
                        action=SignalAction.CLOSE,
                        order_type=OrderType.STOP_MARKET,
                        stop_price=q_stop,
                        quantity=abs(pos_qty),
                        reduce_only=True,
                        reason="delphi_long_stop_triggered",
                        ts_ms=self.ctx.now_ms,
                    )
                ]
            if (not is_long) and bar.high >= self._stop_px:
                self._cooldown_until = idx + int(self.params.cooldown_bars)
                q_stop = max(tick, self._stop_px.quantize(tick, rounding=ROUND_UP))
                return [
                    Signal(
                        strategy_id=self.ctx.config.strategy_id,
                        exchange=bar.exchange,
                        symbol=bar.symbol,
                        action=SignalAction.CLOSE,
                        order_type=OrderType.STOP_MARKET,
                        stop_price=q_stop,
                        quantity=abs(pos_qty),
                        reduce_only=True,
                        reason="delphi_short_stop_triggered",
                        ts_ms=self.ctx.now_ms,
                    )
                ]
            if (not is_long) and self.params.short_close_confirm_trail and bar.close >= self._trail_px:
                self._cooldown_until = idx + int(self.params.cooldown_bars)
                return [
                    Signal(
                        strategy_id=self.ctx.config.strategy_id,
                        exchange=bar.exchange,
                        symbol=bar.symbol,
                        action=SignalAction.CLOSE,
                        order_type=OrderType.MARKET,
                        quantity=abs(pos_qty),
                        reduce_only=True,
                        reason="delphi_short_close_trail_exit",
                        ts_ms=self.ctx.now_ms,
                    )
                ]

            if bar.high > self._highest:
                self._highest = bar.high
            if bar.low < self._lowest:
                self._lowest = bar.low
            if bar.close < self._lowest_close:
                self._lowest_close = bar.close

            if self.params.enable_reversal_exit:
                reversal = (is_long and last_d_close < ema50_d and ema20_d < ema50_d) or (
                    (not is_long) and last_d_close > ema50_d and ema20_d > ema50_d
                )
                if reversal:
                    return [
                        Signal(
                            strategy_id=self.ctx.config.strategy_id,
                            exchange=bar.exchange,
                            symbol=bar.symbol,
                            action=SignalAction.CLOSE,
                            order_type=OrderType.MARKET,
                            quantity=abs(pos_qty),
                            reduce_only=True,
                            reason="delphi_daily_reversal_exit",
                            ts_ms=self.ctx.now_ms,
                        )
                    ]

            if is_long:
                gain_atr = (self._highest - self._entry_px) / trail_atr
                if gain_atr >= self.params.trail_activate_atr:
                    cand = self._highest - self.params.long_trail_atr * trail_atr
                    if cand > self._stop_px:
                        self._stop_px = cand
            else:
                s_act = (
                    self.params.short_trail_activate_atr
                    if self.params.short_trail_activate_atr > Decimal("0")
                    else self.params.trail_activate_atr
                )
                ref_low = self._lowest_close if self.params.short_close_anchor else self._lowest
                gain_atr = (self._entry_px - ref_low) / trail_atr
                if gain_atr >= s_act:
                    cand = ref_low + self.params.short_trail_atr * trail_atr
                    if self.params.short_close_confirm_trail:
                        if cand < self._trail_px:
                            self._trail_px = cand
                    else:
                        if cand < self._stop_px:
                            self._stop_px = cand
            return None

        # ------------------------------------------- 2) flat: entry evaluation
        if self._armed_long is not None and (
            bar.low < self._armed_long["f_lo"] or idx > self._armed_long["exp_idx"] or not allow_long
        ):
            self._armed_long = None
        if self._armed_short is not None and (
            bar.high > self._armed_short["f_hi"] or idx > self._armed_short["exp_idx"] or not allow_short
        ):
            self._armed_short = None

        if not allow_long and not allow_short:
            return None

        if new_fractal is not None:
            ftype, f_hi, f_lo, fidx = new_fractal
            pb_win = self._bars[-97:-1]
            hi_96 = max(x.high for x in pb_win)
            lo_96 = min(x.low for x in pb_win)
            if allow_long and ftype == "BOT" and self._impulse_allows(True):
                sup_levels = [ema20_d, ema50_d] + (
                    [self._bull_neck_px] if self._bull_neck_px is not None else []
                )
                hits = [lv for lv in sup_levels if abs(f_lo - lv) <= self.params.sr_touch_atr * cur_atr_1h]
                if hits and (hi_96 - f_lo) >= self.params.min_pullback_atr * cur_atr_1h:
                    self._armed_long = {
                        "f_hi": f_hi,
                        "f_lo": f_lo,
                        "sup_px": min(min(hits), f_lo),
                        "exp_idx": idx + self.params.fractal_arm_bars,
                    }
            elif allow_short and ftype == "TOP" and self._impulse_allows(False):
                res_levels = [ema20_d, ema50_d] + (
                    [self._bear_neck_px] if self._bear_neck_px is not None else []
                )
                hits = [lv for lv in res_levels if abs(f_hi - lv) <= self.params.sr_touch_atr * cur_atr_1h]
                if hits and (f_hi - lo_96) >= self.params.min_pullback_atr * cur_atr_1h:
                    self._armed_short = {
                        "f_hi": f_hi,
                        "f_lo": f_lo,
                        "res_px": max(max(hits), f_hi),
                        "exp_idx": idx + self.params.fractal_arm_bars,
                    }

        # single hard veto on extreme extension (no size scaling any more)
        dist_atr_d = abs(bar.close - ema50_d) / atr_d
        if dist_atr_d <= self.params.min_dist_atr_d or dist_atr_d >= self.params.max_dist_atr_d:
            return None

        bal = self.ctx.get_balance(bar.exchange, "USDT")
        eq_usdt = bal.total if bal is not None and bal.total > Decimal("0") else Decimal("10000")

        if self._in_cooldown(idx):
            return None

        if self.params.entry_mode == "random":
            if (allow_long or allow_short) and self._rand_frac() < self.params.random_entry_prob:
                stop_dist = (self.params.sr_min_stop_atr + self.params.sr_max_stop_atr) / Decimal("2") * cur_atr_1h
                qty = self._size_qty(eq_usdt, bar.close, stop_dist, step_q, spec.min_qty)
                if qty <= Decimal("0"):
                    return None
                is_long = bool(allow_long)
                self._mark_entry(
                    bar, idx, cur_atr_1h,
                    bar.close - stop_dist if is_long else bar.close + stop_dist,
                )
                return [
                    Signal(
                        strategy_id=self.ctx.config.strategy_id,
                        exchange=bar.exchange,
                        symbol=bar.symbol,
                        action=SignalAction.BUY if is_long else SignalAction.SELL,
                        order_type=OrderType.MARKET,
                        quantity=qty,
                        reason="delphi_random_control_entry",
                        ts_ms=self.ctx.now_ms,
                    )
                ]
            return None

        if allow_long and self._armed_long is not None:
            if (
                bar.close > self._armed_long["f_hi"]
                and bar.close > self._ema20_1h
                and bar.close > self._bars[-2].close
            ):
                raw_stop = self._armed_long["sup_px"] - self.params.sr_stop_n_atr * cur_atr_1h
                stop_dist = self._resolve_struct_stop(bar.close, raw_stop, cur_atr_1h, True)
                if stop_dist is None:
                    self._armed_long = None
                else:
                    qty = self._size_qty(eq_usdt, bar.close, stop_dist, step_q, spec.min_qty)
                    self._armed_long = None
                    if qty > Decimal("0"):
                        self._mark_entry(bar, idx, cur_atr_1h, bar.close - stop_dist)
                        self._bull_impulse_used = True
                        return [
                            Signal(
                                strategy_id=self.ctx.config.strategy_id,
                                exchange=bar.exchange,
                                symbol=bar.symbol,
                                action=SignalAction.BUY,
                                order_type=OrderType.MARKET,
                                quantity=qty,
                                reason="delphi_v6_long_sr_bottom_fractal",
                                ts_ms=self.ctx.now_ms,
                            )
                        ]

        if allow_short and self._armed_short is not None:
            if (
                bar.close < self._armed_short["f_lo"]
                and bar.close < self._ema20_1h
                and bar.close < self._bars[-2].close
            ):
                raw_stop = self._armed_short["res_px"] + self.params.sr_stop_n_atr * cur_atr_1h
                stop_dist = self._resolve_struct_stop(bar.close, raw_stop, cur_atr_1h, False)
                if stop_dist is None:
                    self._armed_short = None
                else:
                    qty = self._size_qty(eq_usdt, bar.close, stop_dist, step_q, spec.min_qty)
                    self._armed_short = None
                    if qty > Decimal("0"):
                        self._mark_entry(bar, idx, cur_atr_1h, bar.close + stop_dist)
                        self._bear_impulse_used = True
                        return [
                            Signal(
                                strategy_id=self.ctx.config.strategy_id,
                                exchange=bar.exchange,
                                symbol=bar.symbol,
                                action=SignalAction.SELL,
                                order_type=OrderType.MARKET,
                                quantity=qty,
                                reason="delphi_v6_short_sr_top_fractal",
                                ts_ms=self.ctx.now_ms,
                            )
                        ]
        return None
