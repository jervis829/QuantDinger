"""Delphi II v5.1 -- correctness-hardened drop-in build of v5.0.

This file is the strategy *code blob* that QuantPlatform uploads
(``POST /api/v1/strategies/upload`` -> ``code``).  It is intentionally a
single self-contained module: the platform executes one code string per
strategy version, so nothing is imported from the surrounding package.

Design contract
---------------
*   Entry / exit *logic* is unchanged from v5.0.  Every parameter that
    shaped v5.0's numbers keeps its meaning, so an A/B against v5.0 is a
    clean comparison: differences come only from the fixes below.
*   Parameter defaults are aligned with the values actually shipped in the
    v5.0 seeder payload.  The v4.x defaults baked into v5.0's ``BaseModel``
    (max_dist 6.0, short_max_dist 3.2, short_trail 5.0, activate 0.0,
    breakouts on, S/R fractures off, shorts without close-confirm) were
    stale and made the class behave like v4.7 when params were omitted.
*   Every fix is behind a switch whose default is the fixed behaviour, so
    the audit can measure each fix independently (see run_ablation.py).
    These switches are *control knobs for the audit*, not new degrees of
    freedom to optimise -- do not grid-search them.

Change log vs v5.0
------------------
F1  Daily candle rolls on the UTC day boundary, not every ``bars_per_day``
    bars.  A single missing 1H bar (exchange maintenance, data gap) used to
    shift every subsequent daily EMA / ATR_D by a whole bar offset, silently.
    Partial days shorter than ``min_day_bars`` are dropped instead of
    polluting the EMA.  ``utc_day_roll=False`` restores the v5.0 behaviour
    for measurement only.
F2  Structural stop is a *gate*, not a clamp.  When the structural stop is
    wider than ``sr_max_stop_atr`` the trade is skipped; when it is tighter
    than ``sr_min_stop_atr`` it is skipped as well.  v5.0 silently moved the
    stop inside the structure, which turned the "structural stop" into a
    noise stop and silently broke the risk model.  ``sr_stop_mode="clamp"``
    restores v5.0.
F3  One ATR definition per trade.  Trail activation and trail distance both
    use ``entry_atr`` when ``lock_entry_atr`` is on (v5.0 mixed entry ATR for
    activation with ``max(entry, current)`` for distance, so the give-back
    ratio drifted with volatility).
F4  ``cooldown_bars`` after a stop-out.  Stops used to be re-enterable on the
    very next bar, which produced stop -> re-enter -> stop chains in chop.
F5  ``impulse_dedupe``: "one pullback per impulse" really means one.  v5.0
    reset the flag whenever price closed above the refreshed 48H channel
    high, i.e. on almost every trending bar, so the guard was inert.
F6  Sizing telemetry (``self._diag``): which constraint bound the position
    (risk budget vs notional cap) and the resulting realised risk at stop.
    In v5.0 the 90% notional cap bound essentially always (1H ATR is
    ~0.3-0.6% of price, so 5xATR << 5% of price), which made ``risk_pct``
    inert and per-trade risk 1.4-2.7% instead of 4.5%.  ``max_notional_frac``
    is now explicit so that claim can be tested, e.g. 3.0 lets ``risk_pct``
    actually bind.
F7  Defaults aligned with the shipped v5.0 payload (see Design contract).
F8  Deterministic ``entry_mode="random"`` control: same trend gate, same
    stops, same sizing, random entry timing.  This is the null hypothesis the
    real signal must beat; it is not a trading mode.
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
    bars_per_day: int = ui_param(
        24, ge=4, le=24, ui_group="signal", unit="Bars",
        description="大周期聚合K线根数（仅当 utc_day_roll=False 时作为聚合长度；默认按UTC日界结算）",
    )
    utc_day_roll: bool = ui_param(
        True, ui_group="signal",
        description="[F1] 按UTC日界结算日线（推荐）。关闭=沿用v5.0每24根K线滚动，仅用于对照",
    )
    min_day_bars: int = ui_param(
        18, ge=1, le=24, ui_group="signal", unit="Bars",
        description="[F1] 单日最少1H根数，不足则丢弃该日（防止数据缺口污染日线EMA/ATR）",
    )
    min_dist_atr_d: Decimal = ui_param(
        Decimal("0.20"), ui_group="signal", unit="ATR_D",
        description="价格距日线EMA50最小偏离倍数（低于此值视为贴均线震荡，不入场）",
    )
    soft_dist_atr_d: Decimal = ui_param(
        Decimal("2.8"), ui_group="signal", unit="ATR_D",
        description="标准满额风险走廊上限（超过后进入强趋势延续段，自动降仓）",
    )
    max_dist_atr_d: Decimal = ui_param(
        Decimal("5.5"), ui_group="signal", unit="ATR_D",
        description="多头极端偏离硬上限（防止高潮顶接盘）",
    )
    short_max_dist_atr_d: Decimal = ui_param(
        Decimal("3.4"), ui_group="signal", unit="ATR_D",
        description="空头极端偏离硬上限（防止深跌超卖区追空被逼空）",
    )
    extended_size_mult: Decimal = ui_param(
        Decimal("0.55"), ui_group="risk_sizing", unit="Ratio",
        description="强趋势延续走廊[soft, max)仓位缩放系数",
    )
    short_size_mult: Decimal = ui_param(
        Decimal("0.50"), ui_group="risk_sizing", unit="Ratio",
        description="空头相对多头风险权重（适配加密市场长期正偏与逼空特征）",
    )
    channel_lookback: int = ui_param(
        48, ge=10, le=96, ui_group="signal", unit="Bars",
        description="1H突破通道回看K线根数（48H波段箱体）",
    )
    channel_atr_mult: Decimal = ui_param(
        Decimal("0.10"), ui_group="signal", unit="ATR",
        description="1H通道突破外扩ATR缓冲倍数",
    )
    require_close_breakout: bool = ui_param(
        True, ui_group="signal",
        description="要求1H实体收盘价站上突破通道（过滤盘中假突破插针诱多/诱空）",
    )
    require_ema50_slope: bool = ui_param(
        True, ui_group="signal",
        description="要求日线EMA50斜率与开仓方向一致（过滤震荡期均线横盘假信号）",
    )
    enable_breakout_entry: bool = ui_param(
        False, ui_group="signal",
        description="启用1H波段箱体突破入场（v4.4–v4.7主引擎；v5.0默认关闭）",
    )
    enable_sr_fractal_entry: bool = ui_param(
        True, ui_group="signal",
        description="启用大趋势支撑/阻力位回踩 + 缠论包含处理顶/底分型颈线右侧确认入场（v5.0主引擎）",
    )
    entry_mode: str = ui_param(
        "signal", ui_group="signal",
        description="[F8] signal=真实信号；random=随机入场对照（同趋势门/同止损/同仓位，用于零假设检验）",
    )
    random_entry_prob: Decimal = ui_param(
        Decimal("0.02"), ui_group="signal", unit="Prob/Bar",
        description="[F8] 随机对照模式每根K线入场概率",
    )
    random_seed: int = ui_param(
        7, ui_group="signal",
        description="[F8] 随机对照模式种子（确定性LCG，便于复现）",
    )
    fractal_tf_bars: int = ui_param(
        3, ge=1, le=8, ui_group="signal", unit="Bars",
        description="分型K线聚合周期（3根1H=3H级别分型，执行缠论包含关系合并）",
    )
    sr_touch_atr: Decimal = ui_param(
        Decimal("1.2"), ui_group="signal", unit="ATR_1H",
        description="分型极值触及日线EMA20/EMA50或48H破位顶底转换颈线的最大容差倍数",
    )
    min_pullback_atr: Decimal = ui_param(
        Decimal("2.5"), ui_group="signal", unit="ATR_1H",
        description="距近96H波段极值的最小有效回调/反抽幅度（过滤无深度横盘假分型）",
    )
    sr_stop_n_atr: Decimal = ui_param(
        Decimal("2.5"), ui_group="risk_sizing", unit="ATR_1H",
        description="结构止损置于支撑/阻力位（及分型极值）外侧 n × 1H_ATR 的缓冲倍数",
    )
    sr_min_stop_atr: Decimal = ui_param(
        Decimal("3.5"), ui_group="risk_sizing", unit="ATR_1H",
        description="结构止损最小呼吸空间下限（低于此值视为噪声位，放弃交易）",
    )
    sr_max_stop_atr: Decimal = ui_param(
        Decimal("6.0"), ui_group="risk_sizing", unit="ATR_1H",
        description="结构止损最大风险宽度上限（超过此值视为盈亏比劣化，放弃交易）",
    )
    sr_stop_mode: str = ui_param(
        "gate", ui_group="risk_sizing",
        description="[F2] gate=v5.1（结构止损超界则放弃交易）；clamp=v5.0（静默把止损夹进区间）",
    )
    one_pb_per_impulse: bool = ui_param(
        True, ui_group="signal",
        description="单轮48H趋势脉冲仅允许首次有效支撑/阻力分型入场（避免中枢震荡反复试错）",
    )
    impulse_dedupe: bool = ui_param(
        True, ui_group="signal",
        description="[F5] 脉冲去重：入场后必须等新脉冲（失效或超过rearm根数）才可再次入场；关闭=沿用v5.0失效逻辑",
    )
    impulse_rearm_bars: int = ui_param(
        48, ge=0, le=240, ui_group="signal", unit="Bars",
        description="[F5] 旧脉冲失效后，需等待的1H根数才允许重新计为一次新脉冲",
    )
    fractal_arm_bars: int = ui_param(
        36, ge=6, le=96, ui_group="signal", unit="Bars",
        description="顶/底分型确立后等待1H实体突破分型颈线的最大有效K线根数",
    )
    init_stop_atr: Decimal = ui_param(
        Decimal("5.0"), ui_group="risk_sizing", unit="ATR_1H",
        description="初始硬止损距离（1H ATR倍数）；同时也是定仓分母的下限",
    )
    cooldown_bars: int = ui_param(
        24, ge=0, le=240, ui_group="risk_sizing", unit="Bars",
        description="[F4] 止损离场后的冷却根数，冷却期内禁止新开仓（0=沿用v5.0）",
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
        description="空单吊灯移动止损回撤距离（v5.0 payload=5.4）",
    )
    short_trail_activate_atr: Decimal = ui_param(
        Decimal("4.0"), ui_group="risk_sizing", unit="ATR_1H",
        description="空单独立跟踪激活阈值（0表示沿用trail_activate_atr；v5.0 payload=4.0）",
    )
    short_close_anchor: bool = ui_param(
        True, ui_group="execution",
        description="空单以1H收盘最低价锚定浮盈（防止急跌长下影线针尖虚拉止损线；v5.0 payload=True）",
    )
    short_close_confirm_trail: bool = ui_param(
        True, ui_group="execution",
        description="空单跟踪止盈要求1H实体收盘确认（保留盘中硬防爆止损；v5.0 payload=True）",
    )
    short_tp1_enable: bool = ui_param(
        False, ui_group="execution",
        description="启用空单首档脉冲分批止盈（急跌达标先落袋部分仓位，底仓博二段主跌浪）",
    )
    short_tp1_atr: Decimal = ui_param(
        Decimal("4.5"), ui_group="execution", unit="ATR_1H",
        description="空单首档脉冲止盈触发距离（1H ATR倍数）",
    )
    short_tp1_fraction: Decimal = ui_param(
        Decimal("0.30"), ui_group="execution", unit="Ratio",
        description="空单首档脉冲分批止盈平仓比例",
    )
    lock_entry_atr: bool = ui_param(
        True, ui_group="execution",
        description="[F3] 全程锁定开仓ATR（跟踪激活阈值与跟踪距离使用同一ATR定义）",
    )
    enable_reversal_exit: bool = ui_param(
        True, ui_group="execution",
        description="启用日线EMA20/EMA50共振趋势反转主动平仓",
    )
    enable_stagnation_exit: bool = ui_param(
        False, ui_group="execution",
        description="启用30根K线动能停滞离场",
    )
    use_atr_risk_sizing: bool = ui_param(
        True, ui_group="risk_sizing", danger_level="high",
        danger_hint="开启后按单笔固定净值风险比例动态定仓；关闭则按固定65%名义仓位下单",
        description="启用ATR波动率风险平价定仓",
    )
    risk_pct: Decimal = ui_param(
        Decimal("0.045"), ui_group="risk_sizing", unit="Ratio", danger_level="high",
        danger_hint="单笔初始止损占账户净值比例，调高将放大单笔回撤",
        description="标准走廊单笔风险预算占比",
    )
    max_notional_frac: Decimal = ui_param(
        Decimal("0.90"), ui_group="risk_sizing", unit="Ratio", danger_level="high",
        danger_hint="调高将放大名义杠杆与爆仓风险",
        description="[F6] 单标的名义敞口上限（v5.0硬编码0.90，实际上限几乎总是它而非risk_pct）",
    )
    trade_start_ms: int = ui_param(
        1704067200000, ui_group="execution",
        description="信号生效起始时间戳(ms)，此前仅做指标预热（默认2024-01-01 UTC）",
    )
    sizing_telemetry: bool = ui_param(
        True, ui_group="execution",
        description="[F6] 记录定仓约束来源与实际止损风险，可通过 diagnostics() 读取",
    )


class DelphiStrategy(Strategy):
    ParamModel = DelphiParams

    # ------------------------------------------------------------- lifecycle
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
        self._tp1_done = False
        self._fractal_tf_buf = []
        self._cl_merged = []
        self._armed_long = None
        self._armed_short = None
        # impulse bookkeeping ([F5])
        self._bull_impulse_ready = False
        self._bull_impulse_used = False
        self._bull_impulse_stamp = None
        self._bull_neck_px = None
        self._bear_impulse_ready = False
        self._bear_impulse_used = False
        self._bear_impulse_stamp = None
        self._bear_neck_px = None
        # exits / cooldown ([F4])
        self._cooldown_until = -1
        # params may be injected after on_start() by the runtime: stay defensive
        _p = getattr(self, "params", None)
        self._rng = int(_p.random_seed) if _p is not None else 7
        self._diag = {
            "entries": 0,
            "stop_rejected_wide": 0,
            "stop_rejected_tight": 0,
            "binding_risk": 0,
            "binding_cap": 0,
            "cooldown_blocked": 0,
            "impulse_blocked": 0,
            "min_qty_clamped": 0,
            "days_dropped": 0,
            "last_planned_risk_pct": Decimal("0"),
        }
        return None

    def diagnostics(self):
        """Read-only snapshot of the audit counters (see F6)."""
        return dict(self._diag)

    # -------------------------------------------------------------- helpers
    def _calc_atr(self, trs, window):
        if not trs:
            return Decimal("0")
        sub = trs[-window:]
        return sum(sub, Decimal("0")) / Decimal(len(sub))

    def _parse_day_key(self, bar):
        ts = bar.open_time_ms
        return int(ts) // DAY_MS

    def _close_daily_candle(self):
        bars = self._cur_day_bars
        if len(bars) < self.params.min_day_bars:
            # [F1] data gap / partial day: do not fabricate a daily candle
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
        """[F1] Aggregate the daily candle on the UTC day boundary."""
        if not self.params.utc_day_roll:
            self._cur_day_bars.append(bar)
            if len(self._cur_day_bars) >= self.params.bars_per_day:
                self._close_daily_candle()
            return
        key = self._parse_day_key(bar)
        if self._day_key is None:
            self._day_key = key
            self._cur_day_bars = [bar]
            return
        if key == self._day_key:
            self._cur_day_bars.append(bar)
            return
        # boundary crossed: the accumulated bars form one closed daily candle
        self._close_daily_candle()
        self._day_key = key
        self._cur_day_bars = [bar]

    def _update_impulse(self, idx, bar, h_ch, l_ch, allow_long, allow_short):
        """[F5] Track impulse identity so "one pullback per impulse" is real."""
        if not self.params.enable_sr_fractal_entry:
            return
        if not allow_long:
            self._bull_impulse_ready = False
            self._bull_impulse_used = False
            self._bull_impulse_stamp = None
            self._bull_neck_px = None
        else:
            # closing back below the neckline kills the impulse; a later breakout
            # then counts as a genuinely new impulse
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
            if self.params.impulse_dedupe and self._bull_impulse_used:
                return False
            return True
        if not self._bear_impulse_ready:
            return False
        if self.params.impulse_dedupe and self._bear_impulse_used:
            return False
        return True

    def _resolve_struct_stop(self, close, raw_stop, atr, is_long):
        """[F2] Return the stop distance, or None when the structure is unusable."""
        dist = (close - raw_stop) if is_long else (raw_stop - close)
        lo = self.params.sr_min_stop_atr * atr
        hi = self.params.sr_max_stop_atr * atr
        if self.params.sr_stop_mode == "clamp":
            return min(max(dist, lo), hi)
        if dist < lo:
            self._diag["stop_rejected_tight"] += 1
            return None
        if dist > hi:
            self._diag["stop_rejected_wide"] += 1
            return None
        return dist

    def _in_cooldown(self, idx):
        if idx <= self._cooldown_until:
            self._diag["cooldown_blocked"] += 1
            return True
        return False

    def _trail_atr(self, cur_atr_1h):
        """[F3] One ATR definition for activation *and* distance."""
        return self._entry_atr if self.params.lock_entry_atr else cur_atr_1h

    def _rand_frac(self):
        self._rng = (self._rng * 1103515245 + 12345) % 2147483648
        return Decimal(self._rng) / Decimal(2147483648)

    def _size_qty(self, eq_usdt, close, stop_dist, atr, zone_mult, step_q, min_qty):
        """[F6] Position size + which constraint actually bound it."""
        if not self.params.use_atr_risk_sizing:
            qty = ((eq_usdt * Decimal("0.65") * zone_mult) / close).quantize(step_q, rounding=ROUND_DOWN)
            binding = "fixed_notional"
        else:
            risk_usdt = eq_usdt * self.params.risk_pct * zone_mult
            denom = max(stop_dist, self.params.init_stop_atr * atr)
            raw_qty = risk_usdt / denom
            max_qty = (eq_usdt * self.params.max_notional_frac * zone_mult) / close
            if max_qty <= raw_qty:
                qty = max_qty.quantize(step_q, rounding=ROUND_DOWN)
                binding = "notional_cap"
            else:
                qty = raw_qty.quantize(step_q, rounding=ROUND_DOWN)
                binding = "risk_budget"
        clamped = False
        if qty < min_qty:
            qty = min_qty
            clamped = True
        if self.params.sizing_telemetry:
            planned = (qty * stop_dist) / eq_usdt if eq_usdt > Decimal("0") else Decimal("0")
            self._diag["last_planned_risk_pct"] = planned
            if binding == "notional_cap":
                self._diag["binding_cap"] += 1
            elif binding == "risk_budget":
                self._diag["binding_risk"] += 1
            if clamped:
                self._diag["min_qty_clamped"] += 1
        return qty

    def _mark_entry(self, bar, idx, atr, stop_px, is_long):
        self._entry_px = bar.close
        self._entry_atr = atr
        self._entry_bar_idx = idx
        self._highest = bar.high
        self._lowest = bar.low
        self._lowest_close = bar.close
        self._tp1_done = False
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

        # Causal multi-hour aggregation + Chanlun inclusion merging
        new_fractal = None
        if self.params.enable_sr_fractal_entry:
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

        # [F1] daily aggregation strictly without lookahead
        self._roll_day(bar)

        lb = self.params.channel_lookback
        min_bars_req = max(241, lb + 5) if self.params.enable_sr_fractal_entry else max(72, lb + 5)
        if len(self._daily_closes) < 55 or len(self._bars) < min_bars_req:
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

            if self.params.enable_stagnation_exit and (idx - self._entry_bar_idx) >= 30:
                mfe = (self._highest - self._entry_px) if is_long else (self._entry_px - self._lowest)
                unreal = (bar.close - self._entry_px) if is_long else (self._entry_px - bar.close)
                if mfe < self._entry_atr and unreal < Decimal("0"):
                    return [
                        Signal(
                            strategy_id=self.ctx.config.strategy_id,
                            exchange=bar.exchange,
                            symbol=bar.symbol,
                            action=SignalAction.CLOSE,
                            order_type=OrderType.MARKET,
                            quantity=abs(pos_qty),
                            reduce_only=True,
                            reason="delphi_time_stagnation_exit",
                            ts_ms=self.ctx.now_ms,
                        )
                    ]

            # ratchet chandelier trailing stop ([F3] single ATR definition)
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

                if self.params.short_tp1_enable and (not self._tp1_done):
                    tp1_px = self._entry_px - self.params.short_tp1_atr * self._entry_atr
                    if bar.close <= tp1_px:
                        part_qty = (abs(pos_qty) * self.params.short_tp1_fraction).quantize(
                            step_q, rounding=ROUND_DOWN
                        )
                        rem_qty = abs(pos_qty) - part_qty
                        if part_qty >= spec.min_qty and rem_qty >= spec.min_qty:
                            self._tp1_done = True
                            be_px = self._entry_px - Decimal("0.15") * self._entry_atr
                            if self.params.short_close_confirm_trail:
                                if be_px < self._trail_px:
                                    self._trail_px = be_px
                                soft_hard = self._entry_px + Decimal("2.0") * self._entry_atr
                                if soft_hard < self._stop_px:
                                    self._stop_px = soft_hard
                            else:
                                if be_px < self._stop_px:
                                    self._stop_px = be_px
                            return [
                                Signal(
                                    strategy_id=self.ctx.config.strategy_id,
                                    exchange=bar.exchange,
                                    symbol=bar.symbol,
                                    action=SignalAction.BUY,
                                    order_type=OrderType.MARKET,
                                    quantity=part_qty,
                                    reduce_only=True,
                                    reason="delphi_short_tp1_scale_out",
                                    ts_ms=self.ctx.now_ms,
                                )
                            ]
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

        if self.params.enable_sr_fractal_entry and new_fractal is not None:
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
                    sup_px = min(min(hits), f_lo)
                    self._armed_long = {
                        "f_hi": f_hi,
                        "f_lo": f_lo,
                        "sup_px": sup_px,
                        "exp_idx": idx + self.params.fractal_arm_bars,
                    }
            elif allow_short and ftype == "TOP" and self._impulse_allows(False):
                res_levels = [ema20_d, ema50_d] + (
                    [self._bear_neck_px] if self._bear_neck_px is not None else []
                )
                hits = [lv for lv in res_levels if abs(f_hi - lv) <= self.params.sr_touch_atr * cur_atr_1h]
                if hits and (f_hi - lo_96) >= self.params.min_pullback_atr * cur_atr_1h:
                    res_px = max(max(hits), f_hi)
                    self._armed_short = {
                        "f_hi": f_hi,
                        "f_lo": f_lo,
                        "res_px": res_px,
                        "exp_idx": idx + self.params.fractal_arm_bars,
                    }

        dist_atr_d = abs(bar.close - ema50_d) / atr_d
        eff_max_dist = self.params.max_dist_atr_d if allow_long else self.params.short_max_dist_atr_d
        if dist_atr_d <= self.params.min_dist_atr_d or dist_atr_d >= eff_max_dist:
            return None

        in_extended = dist_atr_d >= self.params.soft_dist_atr_d
        zone_mult = self.params.extended_size_mult if in_extended else Decimal("1.0")
        if allow_short:
            zone_mult = zone_mult * self.params.short_size_mult

        bal = self.ctx.get_balance(bar.exchange, "USDT")
        eq_usdt = bal.total if bal is not None and bal.total > Decimal("0") else Decimal("10000")

        # [F4] cooldown gate sits after exits and before any entry path
        if self._in_cooldown(idx):
            return None

        # [F8] deterministic random-entry control (audit null hypothesis)
        if self.params.entry_mode == "random":
            trigger = self._rand_frac() < self.params.random_entry_prob
            if trigger and (allow_long or allow_short):
                stop_dist = (
                    (self.params.sr_min_stop_atr + self.params.sr_max_stop_atr) / Decimal("2") * cur_atr_1h
                )
                qty = self._size_qty(
                    eq_usdt, bar.close, stop_dist, cur_atr_1h, Decimal("1.0"), step_q, spec.min_qty
                )
                is_long = bool(allow_long)
                self._mark_entry(
                    bar, idx, cur_atr_1h,
                    bar.close - stop_dist if is_long else bar.close + stop_dist,
                    is_long,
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

        # 2A) S/R pullback + inclusion-merged fractal right-side entry
        if self.params.enable_sr_fractal_entry:
            if allow_long and self._armed_long is not None:
                if (
                    bar.close > self._armed_long["f_hi"]
                    and bar.close > self._ema20_1h
                    and bar.close > self._bars[-2].close
                ):
                    raw_stop = self._armed_long["sup_px"] - self.params.sr_stop_n_atr * cur_atr_1h
                    stop_dist = self._resolve_struct_stop(bar.close, raw_stop, cur_atr_1h, True)
                    if stop_dist is None:
                        self._armed_long = None  # [F2] structure unusable -> skip this setup
                    else:
                        qty = self._size_qty(
                            eq_usdt, bar.close, stop_dist, cur_atr_1h, zone_mult, step_q, spec.min_qty
                        )
                        self._mark_entry(bar, idx, cur_atr_1h, bar.close - stop_dist, True)
                        self._armed_long = None
                        self._bull_impulse_used = True
                        return [
                            Signal(
                                strategy_id=self.ctx.config.strategy_id,
                                exchange=bar.exchange,
                                symbol=bar.symbol,
                                action=SignalAction.BUY,
                                order_type=OrderType.MARKET,
                                quantity=qty,
                                reason="delphi_v5_long_sr_bottom_fractal",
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
                        qty = self._size_qty(
                            eq_usdt, bar.close, stop_dist, cur_atr_1h, zone_mult, step_q, spec.min_qty
                        )
                        self._mark_entry(bar, idx, cur_atr_1h, bar.close + stop_dist, False)
                        self._armed_short = None
                        self._bear_impulse_used = True
                        return [
                            Signal(
                                strategy_id=self.ctx.config.strategy_id,
                                exchange=bar.exchange,
                                symbol=bar.symbol,
                                action=SignalAction.SELL,
                                order_type=OrderType.MARKET,
                                quantity=qty,
                                reason="delphi_v5_short_sr_top_fractal",
                                ts_ms=self.ctx.now_ms,
                            )
                        ]

        if not self.params.enable_breakout_entry:
            return None

        # 2B) Donchian swing breakout entry (v4.4-v4.7 engine; optional in v5.x)
        prev_atr_1h = self._calc_atr(self._trs_1h[-15:-1], 14)
        upper_ch = h_ch + self.params.channel_atr_mult * prev_atr_1h
        lower_ch = l_ch - self.params.channel_atr_mult * prev_atr_1h

        rec6 = self._bars[-6:]
        pri6 = self._bars[-12:-6]

        brk_long = (bar.close > upper_ch) if self.params.require_close_breakout else (bar.high > upper_ch)
        brk_short = (bar.close < lower_ch) if self.params.require_close_breakout else (bar.low < lower_ch)

        if allow_long and brk_long:
            if (
                min(x.low for x in rec6) >= min(x.low for x in pri6)
                and bar.close > self._bars[-2].close
                and bar.close > self._ema20_1h
            ):
                stop_dist = self.params.init_stop_atr * cur_atr_1h
                qty = self._size_qty(
                    eq_usdt, bar.close, stop_dist, cur_atr_1h, zone_mult, step_q, spec.min_qty
                )
                self._mark_entry(bar, idx, cur_atr_1h, bar.close - stop_dist, True)
                self._bull_impulse_used = True
                return [
                    Signal(
                        strategy_id=self.ctx.config.strategy_id,
                        exchange=bar.exchange,
                        symbol=bar.symbol,
                        action=SignalAction.BUY,
                        order_type=OrderType.MARKET,
                        quantity=qty,
                        reason="delphi_long_extended_tier" if in_extended else "delphi_long_core_corridor",
                        ts_ms=self.ctx.now_ms,
                    )
                ]

        if allow_short and brk_short:
            if (
                max(x.high for x in rec6) <= max(x.high for x in pri6)
                and bar.close < self._bars[-2].close
                and bar.close < self._ema20_1h
            ):
                stop_dist = self.params.init_stop_atr * cur_atr_1h
                qty = self._size_qty(
                    eq_usdt, bar.close, stop_dist, cur_atr_1h, zone_mult, step_q, spec.min_qty
                )
                self._mark_entry(bar, idx, cur_atr_1h, bar.close + stop_dist, False)
                self._bear_impulse_used = True
                return [
                    Signal(
                        strategy_id=self.ctx.config.strategy_id,
                        exchange=bar.exchange,
                        symbol=bar.symbol,
                        action=SignalAction.SELL,
                        order_type=OrderType.MARKET,
                        quantity=qty,
                        reason="delphi_short_extended_tier" if in_extended else "delphi_short_core_corridor",
                        ts_ms=self.ctx.now_ms,
                    )
                ]
        return None
