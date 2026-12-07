"""Behavioural tests for the two Delphi II rebuilds.

``docs/strategies/delphi/delphi_v5_1_fixed.py`` fixes eight defects without
touching the entry logic, and ``delphi_v6_vol_target.py`` replaces the
hand-tuned notional corridor with volatility targeting. Both are meant to be
uploaded to QuantPlatform, so nothing in this repo imports them at runtime --
the tests therefore stub the ``quant_platform`` SDK and drive ``on_bar``
directly.

Every assertion here maps to one line of the review:

F1  daily candle rolls on the UTC boundary, and gap days are dropped
F2  the structural stop is a gate, not a silent clamp
F3  trail activation and trail distance share one ATR definition
F4  a stop-out starts a cooldown
F5  "one pullback per impulse" really is one
F6  sizing reports which constraint bound it (and the 90% cap usually wins)
F8  the random-entry control is deterministic
"""

from __future__ import annotations

import importlib.util
import sys
import types
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import pytest

DELPHI_DIR = Path(__file__).resolve().parents[2] / "docs" / "strategies" / "delphi"
V51 = DELPHI_DIR / "delphi_v5_1_fixed.py"
V6 = DELPHI_DIR / "delphi_v6_vol_target.py"

DAY_MS = 86_400_000

# the 36 parameters v5.0 shipped with; v5.1 must keep every one of them
V50_PARAMS = [
    "bars_per_day",
    "min_dist_atr_d",
    "soft_dist_atr_d",
    "max_dist_atr_d",
    "short_max_dist_atr_d",
    "extended_size_mult",
    "short_size_mult",
    "channel_lookback",
    "channel_atr_mult",
    "require_close_breakout",
    "require_ema50_slope",
    "enable_breakout_entry",
    "enable_sr_fractal_entry",
    "fractal_tf_bars",
    "sr_touch_atr",
    "min_pullback_atr",
    "sr_stop_n_atr",
    "sr_min_stop_atr",
    "sr_max_stop_atr",
    "one_pb_per_impulse",
    "fractal_arm_bars",
    "init_stop_atr",
    "trail_activate_atr",
    "long_trail_atr",
    "short_trail_atr",
    "short_trail_activate_atr",
    "short_close_anchor",
    "short_close_confirm_trail",
    "short_tp1_enable",
    "short_tp1_atr",
    "short_tp1_fraction",
    "lock_entry_atr",
    "enable_reversal_exit",
    "enable_stagnation_exit",
    "use_atr_risk_sizing",
    "risk_pct",
]


# --------------------------------------------------------------------- stubs
def _install_stubs() -> None:
    if "quant_platform" in sys.modules:
        return

    class OrderType:
        MARKET = "MARKET"
        LIMIT = "LIMIT"
        STOP_MARKET = "STOP_MARKET"

    class SignalAction:
        BUY = "BUY"
        SELL = "SELL"
        CLOSE = "CLOSE"

    class Strategy:
        ParamModel = None

    @dataclass
    class Bar:
        high: Decimal
        low: Decimal
        close: Decimal
        open_time_ms: int
        exchange: str = "binance"
        symbol: str = "BTC/USDT:USDT"
        interval: str = "1h"
        open: Decimal = Decimal("0")
        volume: Decimal = Decimal("0")

    @dataclass
    class Signal:
        strategy_id: str = ""
        exchange: str = ""
        symbol: str = ""
        action: str = ""
        order_type: str = ""
        quantity: Decimal = Decimal("0")
        reason: str = ""
        ts_ms: int = 0
        stop_price: Decimal | None = None
        reduce_only: bool = False

    class _Mod(types.ModuleType):
        pass

    mods = {
        "quant_platform": _Mod("quant_platform"),
        "quant_platform.core": _Mod("quant_platform.core"),
        "quant_platform.core.enums": _Mod("quant_platform.core.enums"),
        "quant_platform.core.interfaces": _Mod("quant_platform.core.interfaces"),
        "quant_platform.core.models": _Mod("quant_platform.core.models"),
        "quant_platform.strategy": _Mod("quant_platform.strategy"),
        "quant_platform.strategy.ui_meta": _Mod("quant_platform.strategy.ui_meta"),
    }
    mods["quant_platform.core.enums"].OrderType = OrderType
    mods["quant_platform.core.enums"].SignalAction = SignalAction
    mods["quant_platform.core.interfaces"].Strategy = Strategy
    mods["quant_platform.core.models"].Bar = Bar
    mods["quant_platform.core.models"].Signal = Signal

    def ui_param(default=None, **_kwargs):
        return default

    mods["quant_platform.strategy.ui_meta"].ui_param = ui_param
    sys.modules.update(mods)


_install_stubs()


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def v51():
    return _load(V51, "delphi_v5_1_fixed")


@pytest.fixture(scope="module")
def v6():
    return _load(V6, "delphi_v6_vol_target")


# --------------------------------------------------------------- fake broker
class _Spec:
    tick_size = Decimal("0.01")
    step_size = Decimal("0.001")
    min_qty = Decimal("0.001")


class _Pos:
    def __init__(self, quantity=Decimal("0")):
        self.quantity = quantity


class _Bal:
    def __init__(self, total=Decimal("10000")):
        self.total = total


class _Cfg:
    strategy_id = "delphi-test"


class _Data:
    def get_symbol_spec(self, _exchange, _symbol):
        return _Spec()


class FakeCtx:
    """Minimal StrategyContext: one instrument, one USDT balance."""

    def __init__(self, equity=Decimal("10000")):
        self.now_ms = 0
        self.config = _Cfg()
        self.data = _Data()
        self.position = _Pos()
        self.equity = equity

    def get_position(self, _exchange, _symbol):
        return self.position if self.position.quantity != 0 else None

    def get_balance(self, _exchange, _asset):
        return _Bal(self.equity)


def _strategy(module, **overrides):
    params = module.DelphiParams(**overrides)
    strat = module.DelphiStrategy()
    strat.params = params
    strat.ctx = FakeCtx()
    strat.on_start()
    return strat


def _bar(ts_ms, close, high=None, low=None, interval="1h"):
    close = Decimal(str(close))
    high = Decimal(str(high)) if high is not None else close * Decimal("1.002")
    low = Decimal(str(low)) if low is not None else close * Decimal("0.998")
    return types.SimpleNamespace(
        high=Decimal(high),
        low=Decimal(low),
        close=close,
        open=close,
        volume=Decimal("1"),
        open_time_ms=int(ts_ms),
        exchange="binance",
        symbol="BTC/USDT:USDT",
        interval=interval,
    )


# ------------------------------------------------- F1 daily aggregation on UTC
def test_daily_candle_closes_on_utc_boundary_not_bar_count(v51):
    """A 3-bar data gap must not shift the daily series by 3 bars."""
    strat = _strategy(v51, utc_day_roll=True, min_day_bars=18)
    day0 = 20000
    closes = []
    for hour in range(24):
        if hour in (20, 21, 22):
            continue  # simulated feed gap
        close = 100 + hour
        closes.append(close)
        strat._roll_day(_bar(day0 * DAY_MS + hour * 3_600_000, close))
    # 21 bars of day 0 are now pending; the first bar of day 1 closes them
    assert strat._daily_closes == []
    strat._roll_day(_bar((day0 + 1) * DAY_MS, 90))
    assert len(strat._daily_closes) == 1
    # the daily close is the last bar that actually existed in day 0
    assert strat._daily_closes[0] == Decimal(str(closes[-1]))


def test_legacy_bar_count_roll_drifts_with_gaps(v51):
    """utc_day_roll=False keeps v5.0 behaviour: 24 bars, gaps and all."""
    strat = _strategy(v51, utc_day_roll=False, bars_per_day=24, min_day_bars=18)
    day0 = 20000
    fed = 0
    for hour in range(24):
        if hour in (20, 21, 22):
            continue
        fed += 1
        strat._roll_day(_bar(day0 * DAY_MS + hour * 3_600_000, 100 + hour))
    strat._roll_day(_bar((day0 + 1) * DAY_MS, 90))
    strat._roll_day(_bar((day0 + 1) * DAY_MS + 3_600_000, 90))
    # 23 bars total, still short of the 24-bar block -> no daily candle yet
    assert fed == 21
    assert strat._daily_closes == []


def test_short_days_are_dropped_instead_of_polluting_the_ema(v51):
    strat = _strategy(v51, utc_day_roll=True, min_day_bars=18)
    day0 = 20000
    # 5 bars only (exchange maintenance), then a full next day
    for hour in range(5):
        strat._roll_day(_bar(day0 * DAY_MS + hour * 3_600_000, 100 + hour))
    for hour in range(24):
        strat._roll_day(_bar((day0 + 1) * DAY_MS + hour * 3_600_000, 120 + hour))
    # day 1 is still pending: a daily candle only exists once the next day starts
    assert strat.diagnostics()["days_dropped"] == 1
    assert strat._daily_closes == []
    strat._roll_day(_bar((day0 + 2) * DAY_MS, 140))
    assert len(strat._daily_closes) == 1
    assert strat._daily_closes[0] == Decimal("143")
    assert strat.diagnostics()["days_dropped"] == 1


# ------------------------------------------------------- F2 structural stop
def test_structural_stop_wider_than_band_rejects_the_trade(v51):
    strat = _strategy(v51, sr_stop_mode="gate")
    close, atr = Decimal("100"), Decimal("1")
    # support 10 ATR below price: v5.0 would clamp to 6 ATR and put the stop
    # *inside* the structure
    assert strat._resolve_struct_stop(close, Decimal("90"), atr, True) is None
    assert strat.diagnostics()["stop_rejected_wide"] == 1


def test_structural_stop_tighter_than_band_rejects_the_trade(v51):
    strat = _strategy(v51, sr_stop_mode="gate")
    assert strat._resolve_struct_stop(Decimal("100"), Decimal("98"), Decimal("1"), True) is None
    assert strat.diagnostics()["stop_rejected_tight"] == 1


def test_structural_stop_inside_band_is_used_verbatim(v51):
    strat = _strategy(v51, sr_stop_mode="gate")
    assert strat._resolve_struct_stop(Decimal("100"), Decimal("95"), Decimal("1"), True) == 5
    # short mirror: stop above price
    assert strat._resolve_struct_stop(Decimal("100"), Decimal("104.5"), Decimal("1"), False) == Decimal("4.5")


def test_clamp_mode_reproduces_v50(v51):
    strat = _strategy(v51, sr_stop_mode="clamp")
    assert strat._resolve_struct_stop(Decimal("100"), Decimal("90"), Decimal("1"), True) == Decimal("6.0")
    assert strat._resolve_struct_stop(Decimal("100"), Decimal("99"), Decimal("1"), True) == Decimal("3.5")


# ----------------------------------------------------------- F3 single ATR
def test_trail_activation_and_distance_share_one_atr(v51):
    strat = _strategy(v51, lock_entry_atr=True)
    strat._entry_atr = Decimal("1")
    assert strat._trail_atr(Decimal("3")) == Decimal("1")
    unlocked = _strategy(v51, lock_entry_atr=False)
    unlocked._entry_atr = Decimal("1")
    assert unlocked._trail_atr(Decimal("3")) == Decimal("3")


# ------------------------------------------------------------- F4 cooldown
def test_stop_out_starts_a_cooldown(v51):
    strat = _strategy(v51, cooldown_bars=24)
    stop_idx = 100
    strat._cooldown_until = stop_idx + int(strat.params.cooldown_bars)  # 124
    assert strat._in_cooldown(stop_idx) is True
    assert strat._in_cooldown(124) is True
    assert strat._in_cooldown(125) is False
    assert strat.diagnostics()["cooldown_blocked"] == 2


def test_cooldown_zero_reproduces_v50(v51):
    strat = _strategy(v51, cooldown_bars=0)
    assert strat._cooldown_until == -1
    assert strat._in_cooldown(0) is False


# ------------------------------------------------------ F5 impulse identity
def test_second_breakout_does_not_rearm_the_impulse(v51):
    strat = _strategy(v51, enable_sr_fractal_entry=True, impulse_rearm_bars=48)
    up = types.SimpleNamespace(close=Decimal("110"))
    strat._update_impulse(0, up, Decimal("105"), Decimal("90"), True, False)
    assert strat._impulse_allows(True) is True
    strat._bull_impulse_used = True  # first pullback entry consumed it
    # price keeps making new 48H highs, which is exactly what v5.0 treated as
    # a brand new impulse
    for idx in range(1, 20):
        strat._update_impulse(idx, up, Decimal("105"), Decimal("90"), True, False)
    assert strat._impulse_allows(True) is False


def test_impulse_rearms_after_invalidation_or_timeout(v51):
    strat = _strategy(v51, enable_sr_fractal_entry=True, impulse_rearm_bars=48)
    up = types.SimpleNamespace(close=Decimal("110"))
    strat._update_impulse(0, up, Decimal("105"), Decimal("90"), True, False)
    strat._bull_impulse_used = True
    # close back below the neckline kills the impulse ...
    down = types.SimpleNamespace(close=Decimal("100"))
    strat._update_impulse(10, down, Decimal("105"), Decimal("90"), True, False)
    assert strat._impulse_allows(True) is False
    # ... and the next breakout is a genuinely new impulse
    strat._update_impulse(11, up, Decimal("105"), Decimal("90"), True, False)
    assert strat._impulse_allows(True) is True

    # timeout path: no invalidation, just 48 quiet bars
    strat._bull_impulse_used = True
    strat._update_impulse(60, types.SimpleNamespace(close=Decimal("104")), Decimal("103"), Decimal("90"), True, False)
    strat._update_impulse(61, up, Decimal("105"), Decimal("90"), True, False)
    assert strat._impulse_allows(True) is True


def test_dedupe_off_reproduces_v50_behaviour(v51):
    strat = _strategy(v51, enable_sr_fractal_entry=True, impulse_dedupe=False)
    up = types.SimpleNamespace(close=Decimal("110"))
    strat._update_impulse(0, up, Decimal("105"), Decimal("90"), True, False)
    strat._bull_impulse_used = True
    strat._update_impulse(1, up, Decimal("105"), Decimal("90"), True, False)
    assert strat._impulse_allows(True) is True


# ------------------------------------------------------- F6 sizing telemetry
def test_notional_cap_binds_and_realised_risk_is_below_risk_pct(v51):
    """The review claim: on 1H crypto data 90% notional always wins."""
    strat = _strategy(v51, risk_pct=Decimal("0.045"), max_notional_frac=Decimal("0.90"))
    eq, close, atr = Decimal("10000"), Decimal("100"), Decimal("0.5")
    stop_dist = Decimal("5") * atr  # 2.5% of price
    qty = strat._size_qty(eq, close, stop_dist, atr, Decimal("1.0"), Decimal("0.001"), Decimal("0.001"))
    diag = strat.diagnostics()
    assert diag["binding_cap"] == 1
    assert diag["binding_risk"] == 0
    assert qty == Decimal("90")  # 0.90 * equity / price
    # 90 * 2.5 / 10000 = 2.25%: the 4.5% budget never happened
    assert diag["last_planned_risk_pct"] == Decimal("0.0225")


def test_raising_the_cap_lets_risk_pct_actually_bind(v51):
    strat = _strategy(v51, risk_pct=Decimal("0.045"), max_notional_frac=Decimal("3.0"))
    eq, close, atr = Decimal("10000"), Decimal("100"), Decimal("0.5")
    stop_dist = Decimal("5") * atr
    qty = strat._size_qty(eq, close, stop_dist, atr, Decimal("1.0"), Decimal("0.001"), Decimal("0.001"))
    diag = strat.diagnostics()
    assert diag["binding_risk"] == 1
    assert qty == Decimal("180")
    assert diag["last_planned_risk_pct"] == Decimal("0.045")


# ------------------------------------------------------------ F8 random mode
def test_random_control_is_deterministic(v51):
    a = _strategy(v51, random_seed=7)
    b = _strategy(v51, random_seed=7)
    c = _strategy(v51, random_seed=8)
    seq_a = [a._rand_frac() for _ in range(8)]
    seq_b = [b._rand_frac() for _ in range(8)]
    seq_c = [c._rand_frac() for _ in range(8)]
    assert seq_a == seq_b
    assert seq_a != seq_c
    assert all(Decimal("0") <= x < Decimal("1") for x in seq_a)


# ------------------------------------------------------- interface stability
def test_v51_keeps_every_v50_parameter(v51):
    fields = set(v51.DelphiParams.model_fields)
    missing = [name for name in V50_PARAMS if name not in fields]
    assert missing == []


def test_v51_defaults_match_the_shipped_v50_payload(v51):
    """v5.0's BaseModel defaults were stale v4.x values (review F7)."""
    p = v51.DelphiParams()
    assert p.enable_sr_fractal_entry is True
    assert p.enable_breakout_entry is False
    assert p.max_dist_atr_d == Decimal("5.5")
    assert p.short_max_dist_atr_d == Decimal("3.4")
    assert p.short_trail_atr == Decimal("5.4")
    assert p.short_trail_activate_atr == Decimal("4.0")
    assert p.short_close_confirm_trail is True
    assert p.short_close_anchor is True


def test_v6_drops_the_dead_corridor_parameters(v6):
    fields = set(v6.DelphiParams.model_fields)
    for gone in (
        "soft_dist_atr_d",
        "short_max_dist_atr_d",
        "extended_size_mult",
        "short_size_mult",
        "short_max_dist_atr_d",
        "use_atr_risk_sizing",
        "risk_pct",
        "enable_breakout_entry",
        "short_tp1_enable",
        "enable_stagnation_exit",
        "sr_stop_mode",
    ):
        assert gone not in fields
    for kept in ("target_vol_annual", "vol_lookback_d", "max_portfolio_heat", "max_gross_frac"):
        assert kept in fields


# ------------------------------------------------------------- v6 sizing math
def _seed_daily(strat, daily_vol: Decimal, days: int = 40):
    """Daily closes with a known *stdev* of log returns (+-vol alternating)."""
    closes = []
    price = Decimal("100")
    for i in range(days):
        closes.append(price)
        step = daily_vol if i % 2 == 0 else -daily_vol
        price = price * (Decimal("1") + step)
    strat._daily_closes = closes


def test_vol_target_shrinks_position_when_realised_vol_is_high(v6):
    eq, close = Decimal("10000"), Decimal("100")
    stop_dist = Decimal("2.5")  # 4.75xATR with atr=0.5 -> 2.5% of price

    calm = _strategy(v6, max_gross_frac=Decimal("1.0"), max_portfolio_heat=Decimal("0.06"),
                     assumed_concurrent_symbols=3)
    _seed_daily(calm, Decimal("0.001"))  # ~1.9% annualised
    qty_calm = calm._size_qty(eq, close, stop_dist, Decimal("0.001"), Decimal("0.001"))

    wild = _strategy(v6, max_gross_frac=Decimal("1.0"), max_portfolio_heat=Decimal("0.06"),
                     assumed_concurrent_symbols=3)
    _seed_daily(wild, Decimal("0.03"))  # ~57% annualised
    qty_wild = wild._size_qty(eq, close, stop_dist, Decimal("0.001"), Decimal("0.001"))

    assert qty_calm > qty_wild
    # calm vol -> the 6%/3 heat budget binds, not the vol target
    assert calm.diagnostics()["binding_heat"] == 1
    # wild vol -> the vol target binds
    assert wild.diagnostics()["binding_vol"] == 1


def test_v6_planned_risk_never_exceeds_the_heat_budget(v6):
    strat = _strategy(v6, max_portfolio_heat=Decimal("0.06"), assumed_concurrent_symbols=3)
    _seed_daily(strat, Decimal("0.02"))
    strat._size_qty(Decimal("10000"), Decimal("100"), Decimal("2.5"), Decimal("0.001"), Decimal("0.001"))
    budget = Decimal("0.06") / Decimal("3")
    assert strat.diagnostics()["last_planned_risk_pct"] <= budget


# ------------------------------------------------------------ smoke / no crash
def _synthetic_trend(bars: int = 1900):
    """1H series with three regimes, starting at 00:00 UTC.

    * 0..1400    uptrend that keeps the daily EMA stack bullish
    * 1400..1560 a -40% markdown: stops must fire
    * 1560..1750 a recovery that flips the daily stack back to long
    * 1750..     drift

    Two periodic components are superimposed so individual hours move >0.6%
    and 48H channel breakouts actually happen (a pure slow sine that moves
    0.3%/bar never clears the bar's own 0.6% range).
    """
    import math

    out = []
    logp = 0.0
    for i in range(bars):
        if 1400 <= i < 1560:
            drift = -0.0035
        elif 1560 <= i < 1750:
            drift = 0.004
        else:
            drift = 0.0015
        logp += drift
        base = 100.0 * math.exp(logp)
        close = base * (1.0 + 0.012 * math.sin(i / 9.0) + 0.012 * math.sin(i / 3.1))
        ts = 20_000 * DAY_MS + i * 3_600_000
        out.append(_bar(ts, close, close * 1.006, close * 0.994))
    return out


def _run(module, **overrides):
    params = dict(
        trade_start_ms=0,
        min_day_bars=1,
        enable_sr_fractal_entry=True,
        enable_breakout_entry=False,
        # the distance gate is a *conviction* filter; a smooth synthetic trend
        # sits on the EMA50, so relax it to exercise the entry/exit paths
        min_dist_atr_d=Decimal("0"),
        max_dist_atr_d=Decimal("100"),
        entry_mode="signal",
    )
    params.update(overrides)
    strat = _strategy(module, **params)
    entries = 0
    closes = 0
    position = Decimal("0")
    for bar in _synthetic_trend():
        strat.ctx.now_ms = bar.open_time_ms
        signals = strat.on_bar(bar) or []
        for sig in signals:
            if getattr(sig, "reduce_only", False):
                position = Decimal("0")
                closes += 1
            elif sig.action == "BUY":
                position = sig.quantity
                entries += 1
                assert strat._stop_px < bar.close
            elif sig.action == "SELL":
                position = -sig.quantity
                entries += 1
                assert strat._stop_px > bar.close
        strat.ctx.position.quantity = position
    return strat, entries, closes


@pytest.mark.parametrize("module_name", ["v51", "v6"])
def test_full_loop_runs_without_crashing(module_name, request):
    module = request.getfixturevalue(module_name)
    strat, entries, closes = _run(module)
    diag = strat.diagnostics()
    assert "entries" in diag
    assert len(strat._bars) == 1900
    # daily aggregation only starts once the run crosses a UTC midnight
    assert len(strat._daily_closes) >= 55
    # the S/R fractal engine must fire at least once on this series
    assert entries >= 1
    assert diag["entries"] == entries


@pytest.mark.parametrize("module_name", ["v51", "v6"])
def test_random_control_produces_entries_on_the_same_trend(module_name, request):
    module = request.getfixturevalue(module_name)
    strat, entries, closes = _run(module, entry_mode="random", random_entry_prob=Decimal("0.05"))
    # the markdown regime must stop positions out and the cooldown must allow
    # fresh random entries afterwards
    assert entries >= 3
    assert closes >= 2


@pytest.mark.parametrize("module_name", ["v51", "v6"])
def test_stop_out_sets_a_cooldown_end_to_end(module_name, request):
    """F4 must be wired into on_bar, not just present as a helper."""
    module = request.getfixturevalue(module_name)
    params = dict(
        trade_start_ms=0,
        min_day_bars=1,
        min_dist_atr_d=Decimal("0"),
        max_dist_atr_d=Decimal("100"),
        entry_mode="random",
        random_entry_prob=Decimal("1"),
        cooldown_bars=24,
    )
    strat = _strategy(module, **params)
    bars = _synthetic_trend()
    position = Decimal("0")
    entry_idx = None
    for i, bar in enumerate(bars):
        strat.ctx.now_ms = bar.open_time_ms
        if entry_idx is not None and strat._cooldown_until == -1:
            # crash straight through the stop on the next bar
            crash = _bar(bar.open_time_ms, bar.close * Decimal("0.85"))
            strat.ctx.position.quantity = position
            signals = strat.on_bar(crash) or []
            reasons = [s.reason for s in signals]
            if reasons:
                assert reasons[0] in (
                    "delphi_long_stop_triggered",
                    "delphi_short_stop_triggered",
                    "delphi_short_close_trail_exit",
                    "delphi_daily_reversal_exit",
                )
                strat.ctx.position.quantity = Decimal("0")
                break
            strat.ctx.position.quantity = position
            continue
        strat.ctx.position.quantity = position
        signals = strat.on_bar(bar) or []
        for sig in signals:
            if getattr(sig, "reduce_only", False):
                position = Decimal("0")
            elif sig.action in ("BUY", "SELL"):
                position = sig.quantity if sig.action == "BUY" else -sig.quantity
                entry_idx = i
    assert entry_idx is not None, "random control never entered"
    assert strat._cooldown_until > entry_idx
    blocked = strat._cooldown_until
    assert strat._in_cooldown(blocked) is True
    assert strat._in_cooldown(blocked + 1) is False


# ------------------------------------------------- ablation matrix integrity
def test_ablation_variants_only_send_known_parameters(v51, v6):
    """A typo in a variant would be silently swallowed by pydantic."""
    pytest.importorskip("httpx")
    sys.path.insert(0, str(DELPHI_DIR))
    import run_ablation

    models = {run_ablation.V51_CODE: v51.DelphiParams, run_ablation.V6_CODE: v6.DelphiParams}
    variants = run_ablation.build_variants()
    assert len(variants) == 15
    ids = [v["id"] for v in variants]
    assert len(ids) == len(set(ids))
    for variant in variants:
        model = models[variant["code"]]
        unknown = set(variant["params"]) - set(model.model_fields)
        assert not unknown, f"{variant['id']} sends unknown parameters: {sorted(unknown)}"
        model(**variant["params"])  # must coerce


def test_ablation_has_a_random_entry_control_and_a_reference():
    pytest.importorskip("httpx")
    sys.path.insert(0, str(DELPHI_DIR))
    import run_ablation

    variants = {v["id"]: v for v in run_ablation.build_variants()}
    assert variants["abl_fixed"]["params"].get("entry_mode") in (None, "signal")
    assert variants["abl_random_entry"]["params"]["entry_mode"] == "random"
    # the control must keep every other rule identical
    diff = {
        k
        for k in set(variants["abl_fixed"]["params"]) | set(variants["abl_random_entry"]["params"])
        if variants["abl_fixed"]["params"].get(k) != variants["abl_random_entry"]["params"].get(k)
    }
    assert diff <= {"entry_mode"}
