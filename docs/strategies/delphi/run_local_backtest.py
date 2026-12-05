#!/usr/bin/env python3
"""Run the Delphi II ablation locally, on this instance's own backtest engine.

Why this file exists
--------------------
``run_ablation.py`` talks to a separate QuantPlatform service because the
original strategy was written against that SDK. This script does the same job
with nothing but this repo: it loads 1H candles, runs
``StrategyV2BacktestRunner`` in-process, and prints the same comparison table.
No second API, no admin key, no upload step.

    # 1) see the matrix
    python3 docs/strategies/delphi/run_local_backtest.py --list-variants

    # 2) fetch candles once (Binance public REST, no key), then run everything
    python3 docs/strategies/delphi/run_local_backtest.py --fetch --start 2023-10-15 --end 2026-07-01

    # 3) re-run from cache, one axis at a time
    python3 docs/strategies/delphi/run_local_backtest.py --variants baseline,random_entry

Data
----
``--data-dir`` holds ``<BASE>USDT_1h.csv`` files with columns
``timestamp,open,high,low,close,volume`` (timestamp in ms or ISO). Missing
files are downloaded with ``--fetch``; nothing is fetched otherwise.

Execution model (read before comparing with the old numbers)
------------------------------------------------------------
This engine queues an order at bar close and fills it at the *next* bar's open.
The original fired STOP_MARKET orders that filled at the stop price, so exits
here are slightly worse. Absolute returns are therefore not comparable with the
QuantPlatform runs; comparisons *between variants in this file* are apples to
apples, because every variant shares the same execution model.

Environment
-----------
Strategy API V2 only loads handler functions when ``QD_STRATEGY_RUNTIME_WORKER=1``
and it refuses to execute user code without Landlock. On macOS (no Landlock)
the script sets ``SAFE_EXEC_ALLOW_NO_LANDLOCK=1`` for you and says so. Pass
``--confined`` to forbid that: then it will only run where Landlock works
(Linux), which is the right choice on a shared machine.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import platform
import sys
import time
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
BACKEND = REPO / "backend_api_python"

STRATEGY = HERE / "delphi_v5_qd.py"
DEFAULT_SYMBOLS = ["BTC", "ETH", "SOL"]
QUOTE = "USDT"

# Every variant is the same code with different parameters: one axis at a time.
BASE = {
    "min_dist_atr_d": 0.20,
    "soft_dist_atr_d": 2.8,
    "max_dist_atr_d": 5.5,
    "short_max_dist_atr_d": 3.4,
    "extended_size_mult": 0.55,
    "short_size_mult": 0.50,
    "channel_lookback": 48,
    "channel_atr_mult": 0.10,
    "require_close_breakout": True,
    "require_ema50_slope": True,
    "enable_sr_fractal_entry": True,
    "enable_breakout_entry": False,
    "fractal_tf_bars": 3,
    "sr_touch_atr": 1.2,
    "min_pullback_atr": 2.5,
    "sr_stop_n_atr": 2.5,
    "sr_min_stop_atr": 3.5,
    "sr_max_stop_atr": 6.0,
    "stop_mode": "gate",
    "one_pb_per_impulse": True,
    "impulse_dedupe": True,
    "impulse_rearm_bars": 48,
    "fractal_arm_bars": 36,
    "init_stop_atr": 5.0,
    "trail_activate_atr": 3.5,
    "long_trail_atr": 8.0,
    "short_trail_atr": 5.4,
    "short_trail_activate_atr": 4.0,
    "short_close_anchor": True,
    "lock_entry_atr": True,
    "enable_reversal_exit": True,
    "cooldown_bars": 24,
    "utc_day_roll": True,
    "min_day_bars": 18,
    "sizing_model": "risk",
    "risk_pct": 0.045,
    "max_notional_frac": 0.90,
    "target_vol_annual": 0.35,
    "vol_lookback_d": 20,
    "max_gross_frac": 1.00,
    "max_portfolio_heat": 0.06,
    "concurrent_symbols": 3,
    "entry_mode": "signal",
    "random_entry_prob": 0.02,
    "random_seed": 7,
    "trade_start": "2024-01-01",
}


def build_variants() -> list[dict]:
    def variant(vid: str, title: str, why: str, **overrides) -> dict:
        params = dict(BASE)
        params.update(overrides)
        return {"id": vid, "title": title, "why": why, "params": params}

    return [
        variant("baseline", "v5.1 全部修复（基准）",
                "reference row; every other row differs by one switch"),
        variant("v50_literal", "v5.0 原样（关掉全部修复）",
                "all eight fixes off at once: this is what the old numbers came from",
                utc_day_roll=False, stop_mode="clamp", cooldown_bars=0, impulse_dedupe=False),
        variant("dayroll_off", "关闭UTC日界",
                "daily EMA/ATR_D rolled every 24 bars instead of on the UTC boundary",
                utc_day_roll=False),
        variant("stop_clamp", "结构止损改回夹取",
                "v5.0 silently moved stops inside the structure",
                stop_mode="clamp"),
        variant("cooldown_off", "关闭止损冷却",
                "stop -> re-enter -> stop chains in chop", cooldown_bars=0),
        variant("impulse_v50", "关闭脉冲去重",
                "v5.0 re-armed the impulse on every new 48H high", impulse_dedupe=False),
        variant("risk_live", "放开名义上限至3.0",
                "lets risk_pct actually bind instead of the 90% cap", max_notional_frac=3.0),
        variant("breakout_only", "仅1H箱体突破引擎",
                "the v4.x engine on its own; is the S/R fractal engine better?",
                enable_sr_fractal_entry=False, enable_breakout_entry=True),
        variant("both_engines", "双引擎共振",
                "does adding breakouts to the S/R engine help or add noise?",
                enable_breakout_entry=True),
        variant("no_sr_touch", "关闭支撑阻力邻近距离过滤",
                "if the S/R proximity filter is decoration, results barely move",
                sr_touch_atr=100.0),
        variant("no_pullback", "关闭回撤深度过滤",
                "same question for min_pullback_atr", min_pullback_atr=0.0),
        variant("no_slope", "关闭日线EMA50斜率过滤",
                "how much of the trend filter is the slope test alone?",
                require_ema50_slope=False),
        variant("no_reversal_exit", "关闭日线反转离场",
                "daily reversal exit vs stops alone", enable_reversal_exit=False),
        variant("random_entry", "随机入场对照（同趋势门/同止损/同仓位）",
                "the decisive row: random entry timing, everything else identical",
                entry_mode="random"),
        # --- the ladder the 2023-10..2026-07 BTC funnel pointed at -------------
        # 887 of 945 same-direction fractals died on the impulse test, so that is
        # where the first two rows aim; 9 of the 14 that survived were then killed
        # by the stop-width band, which the third addresses.
        variant("no_break_required", "不要求48H突破（纯S/R回撤入场）",
                "drops require_fresh_impulse: does the breakout half of the impulse rule earn its keep?",
                require_fresh_impulse=False),
        variant("multi_pb", "一个脉冲允许多次回撤",
                "drops one_pb_per_impulse: how much of the 887 was bookkeeping rather than structure?",
                one_pb_per_impulse=False),
        variant("rearm_12", "脉冲重装窗口24H→12H",
                "shortens impulse_rearm_bars: the same question with the structure kept intact",
                impulse_rearm_bars=12),
        variant("wider_stop", "结构止损上限放宽到9ATR",
                "9 of 14 confirmed setups were rejected for being wider than sr_max_stop_atr",
                sr_max_stop_atr=9.0, sr_min_stop_atr=2.5),
        variant("wide_accept", "接受任意宽度的结构止损",
                "n, not another knob. Sizing is already risk-normalised "
                "(notional = risk_pct * close / stop_dist), so a 20 ATR stop risks the same 1% as a "
                "3 ATR one -- rejecting wide setups buys nothing but a smaller sample. This variant "
                "accepts them all, which is the only way the pooled t-statistic can move.",
                sr_max_stop_atr=30.0, sr_min_stop_atr=1.0),
        variant("arm_96", "分型确认窗口36H→96H",
                "buying time for the right-side confirmation instead of loosening a rule",
                fractal_arm_bars=96),
        variant("random_wide_stop", "随机入场 + 同样的宽止损带",
                "controls the exit as well as the entry: random_sparse sizes its stop from the "
                "default band, so part of wider_stop's advantage could be the stop geometry "
                "rather than the entry. This one uses the wide band for both.",
                entry_mode="random", random_entry_prob=0.002,
                sr_min_stop_atr=2.5, sr_max_stop_atr=9.0),
        variant("random_sparse", "随机入场对照（频率接近真实引擎）",
                "the same null at a fifth of the frequency: is the S/R entry better than random at a "
                "comparable trade count, or did the dense control only win by being in the market more?",
                entry_mode="random", random_entry_prob=0.002),
        variant("v6_voltarget", "v6 波动率目标 + 组合热预算",
                "corridor replaced by target_vol / realised_vol", sizing_model="vol_target"),
        variant("v6_heat_3", "v6 热预算收紧至3%",
                "does half the heat keep most of the return?",
                sizing_model="vol_target", max_portfolio_heat=0.03),
    ]


# ---------------------------------------------------------------- bootstrap
_APP_READY = False


def bootstrap_app() -> None:
    """Make ``import app.<anything>`` work without building the Flask app.

    ``backend_api_python/app/__init__.py`` creates the Flask application: CORS,
    blueprints, config, the lot. None of that is needed to read candles or to
    run the v2 engine, and on a plain source checkout it fails outright with
    ``ModuleNotFoundError: No module named 'flask_cors'`` -- which is a very
    confusing way for a backtest to die, since the actual dependency
    (numpy/pandas) is installed.

    So: put the backend on ``sys.path`` and, if the real package will not
    import, register a namespace-style stub whose ``__path__`` points at
    ``app/``. Submodules then import normally and nothing else changes.
    """
    global _APP_READY
    if _APP_READY:
        return
    backend = str(BACKEND)
    if backend not in sys.path:
        sys.path.insert(0, backend)
    try:
        import app  # noqa: F401
    except Exception as exc:  # Flask deps missing, bad config, whatever
        for name in [key for key in sys.modules if key == "app" or key.startswith("app.")]:
            del sys.modules[name]
        stub = types.ModuleType("app")
        stub.__path__ = [str(BACKEND / "app")]
        stub.__package__ = "app"
        sys.modules["app"] = stub
        print(
            f"[env   ] app/__init__.py is not importable here ({type(exc).__name__}: {exc}).\n"
            "         Using a bare package stub: data loading and the v2 engine work,\n"
            "         the Flask app is simply not built. This is expected outside the\n"
            "         backend container."
        )
    _APP_READY = True


def preflight() -> None:
    """Fail once, clearly, on the two things that actually break first.

    Both failures are misleading at the point where they surface:
    ``ModuleNotFoundError: flask_cors`` names a package backtesting never uses,
    and ``TypeError: unsupported operand type(s) for |`` comes from a repo
    module the reader has no reason to open. So check here instead.
    """
    if sys.version_info < (3, 10):
        on = ".".join(str(part) for part in tuple(sys.version_info)[:3])
        raise SystemExit(
            f"this repo needs Python 3.10 or newer; you are on {on}.\n"
            "Xcode's /usr/bin/python3 is 3.9, and the v2 engine uses PEP 604 unions\n"
            "(`int | None`) that 3.9 evaluates at import time.\n\n"
            "Option A - run it in the backend image you already built (nothing to install):\n"
            "  docker run --rm -v \"$PWD:/repo\" -w /repo --entrypoint python \\\n"
            "    quantdinger-backend:local \\\n"
            "    docs/strategies/delphi/run_local_backtest.py --variants baseline --symbols BTC\n"
            "  (image name: `docker images | grep quantdinger`; it has python 3.12 + pandas)\n\n"
            "Option B - install a modern interpreter:\n"
            "  brew install python@3.12\n"
            "  python3.12 -m venv .venv-backtest\n"
            "  .venv-backtest/bin/pip install -r docs/strategies/delphi/requirements-local.txt\n"
            "  .venv-backtest/bin/python docs/strategies/delphi/run_local_backtest.py --list-variants\n"
        )

    missing = []
    for name in ("numpy", "pandas"):
        try:
            __import__(name)
        except ImportError:
            missing.append(name)
    if not missing:
        return
    raise SystemExit(
        "missing python packages: " + ", ".join(missing) + "\n\n"
        "This runner needs only numpy + pandas -- no Flask, no database, no\n"
        "backend container. Install them into a throwaway environment:\n\n"
        "  python3 -m venv .venv-backtest\n"
        "  .venv-backtest/bin/pip install -r docs/strategies/delphi/requirements-local.txt\n"
        "  .venv-backtest/bin/python docs/strategies/delphi/run_local_backtest.py --list-variants\n"
    )


# --------------------------------------------------------------------- data
def _frame_path(data_dir: Path, base: str, frequency: str = "1h") -> Path:
    return data_dir / f"{base}{QUOTE}_{frequency}.csv"


def _epoch_unit(raw_ns: int) -> str:
    """Guess the unit of an epoch column from its magnitude.

    Observed in the wild, all three from this project: milliseconds (written by
    the fetcher), seconds (written by an earlier version of the writer that
    divided a datetime64[s] by 1e6), and nanoseconds. Guessing beats assuming:
    a unit mistake shifts every date and produces an *empty* window rather than
    an error, which is the worst possible failure mode for a backtest.
    """
    magnitude = abs(int(raw_ns))
    if magnitude < 10 ** 11:
        return "s"
    if magnitude < 10 ** 14:
        return "ms"
    if magnitude < 10 ** 17:
        return "us"
    return "ns"


def _parse_frame(frame, pd):
    """CSV -> DatetimeIndex frame with the five OHLCV columns as floats."""
    if "timestamp" in frame.columns:
        stamps = frame["timestamp"]
        if pd.api.types.is_numeric_dtype(stamps) and not pd.api.types.is_datetime64_any_dtype(stamps):
            raw = stamps.astype("int64")
            unit = _epoch_unit(int(raw.iloc[-1]) if len(raw) else 0)
            index = pd.to_datetime(raw, unit=unit)
        else:
            # ISO strings (a hand-supplied CSV) or an already-parsed column.
            # pandas 3 reads such a column as `str`, not `object`, so testing
            # `dtype == object` sent it down the numeric branch and crashed.
            index = pd.to_datetime(stamps)
    else:
        index = pd.to_datetime(frame.iloc[:, 0])
    frame = frame.set_index(index)
    frame = frame[["open", "high", "low", "close", "volume"]].astype(float)
    if getattr(frame.index, "tz", None) is not None:
        frame.index = frame.index.tz_convert(None)
    return frame.sort_index()


def _meta_path(path: Path) -> Path:
    return path.with_suffix(".meta.json")


def load_frame(data_dir: Path, base: str, *, fetch: bool, start: str, end: str, exchange: str):
    """Load one symbol's 1H candles, sliced to the requested window.

    The cache holds one file per symbol, and ``--start/--end`` used to affect
    *fetching only*: asking for a different window silently re-ran the same
    cached bars, which would turn a sample-out check into a rerun of the sample.
    The window is now applied to the frame, and a fetch is triggered when the
    cached file does not cover it.
    """
    import pandas as pd

    path = _frame_path(data_dir, base)
    want_start = pd.Timestamp(start)
    want_end = pd.Timestamp(end) + pd.Timedelta(days=1) - pd.Timedelta(seconds=1)

    frame = None
    if path.exists():
        frame = _parse_frame(pd.read_csv(path), pd)

    # "Covered" means the exchange has been asked for this window already, not
    # that the window exists: SOL trades from 2020-08, so a request starting in
    # 2019 can never be satisfied and would otherwise re-download on every run.
    meta = {}
    meta_file = _meta_path(path)
    if meta_file.exists():
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8")) or {}
        except (ValueError, OSError):
            meta = {}
    provided_start = meta.get("provided_start")
    provided_start = pd.Timestamp(provided_start) if provided_start else None
    if provided_start is None and frame is not None and len(frame):
        provided_start = frame.index[0]

    # Coverage means "the exchange has already been asked for this window".
    # Judging it by the bars that came back is wrong for two reasons: a symbol
    # listed later (SOL in 2020) can never satisfy a 2019 start, so every run
    # would re-download; and a range the exchange has no data for is a fact, not
    # a gap to be filled on each invocation.
    requested_start = meta.get("requested_start")
    requested_end = meta.get("requested_end")
    covered = (
        frame is not None
        and len(frame) > 1
        and requested_start is not None
        and requested_end is not None
        and pd.Timestamp(requested_start) <= want_start
        and pd.Timestamp(requested_end) >= want_end - pd.Timedelta(days=1)
    )
    if not covered and frame is not None and provided_start is not None and len(frame) > 1:
        # No sidecar (a hand-placed CSV, say): fall back to the bars themselves.
        covered = (
            provided_start <= want_start
            and frame.index[-1] >= want_end - pd.Timedelta(days=1)
        )

    if not covered:
        if not fetch:
            if frame is None:
                raise SystemExit(
                    f"missing {path}\n"
                    f"run once with --fetch, or drop a CSV with columns "
                    f"timestamp,open,high,low,close,volume there."
                )
            print(
                f"[data  ] {base}: cache covers {frame.index[0]} .. {frame.index[-1]}, "
                f"requested {start} .. {end}; using what is there (pass --fetch to download)"
            )
            if frame.index[-1] < want_start or frame.index[0] > want_end:
                raise SystemExit(
                    f"{base}: the cache does not overlap {start} .. {end} at all.\n"
                    f"Add --fetch to download it:\n"
                    f"  ... --fetch --start {start} --end {end}"
                )
        else:
            cache_start = frame.index[0] if frame is not None and len(frame) else None
            cache_end = frame.index[-1] if frame is not None and len(frame) else None
            fetch_start = min(want_start, cache_start) if cache_start is not None else want_start
            fetch_end = max(want_end, cache_end) if cache_end is not None else want_end
            fetched = _download(
                base, fetch_start.strftime("%Y-%m-%d"), fetch_end.strftime("%Y-%m-%d"), exchange
            )
            fetched = _parse_frame(fetched, pd)
            if cache_start is not None:
                # Union, not replace: a partial download of an older range must
                # not throw away the newer bars already on disk.
                frame = pd.concat([frame, fetched])
                frame = frame[~frame.index.duplicated(keep="last")].sort_index()
                print(f"[data  ] {base}: merged download with cache -> {len(frame)} bars")
            else:
                frame = fetched
            data_dir.mkdir(parents=True, exist_ok=True)
            # Write milliseconds, the format the cache is documented to hold: a
            # datetime column read back as int64 would silently be re-read as
            # microseconds, i.e. every date wrong by a factor of 1000.
            out = frame.reset_index()
            out.columns = ["timestamp", *list(out.columns[1:])]
            # Resolution-independent ms: pandas 3 may hold the index as
            # datetime64[s] or [us], so `.astype("int64")` is seconds or
            # microseconds depending on how the frame was built -- dividing by
            # 1e6 then wrote seconds and every date came back 1000x early.
            out["timestamp"] = out["timestamp"].astype("datetime64[ms]").astype("int64")
            out.to_csv(path, index=False)
            meta_file.write_text(
                json.dumps({
                    "requested_start": min(
                        fetch_start, pd.Timestamp(meta["requested_start"])
                    ).strftime("%Y-%m-%d") if meta.get("requested_start") else fetch_start.strftime("%Y-%m-%d"),
                    "requested_end": max(
                        fetch_end, pd.Timestamp(meta["requested_end"])
                    ).strftime("%Y-%m-%d") if meta.get("requested_end") else fetch_end.strftime("%Y-%m-%d"),
                    "provided_start": frame.index[0].isoformat(),
                    "provided_end": frame.index[-1].isoformat(),
                }, indent=2),
                encoding="utf-8",
            )
            print(f"[data  ] {base}: {len(frame)} bars -> {path}")

    window = frame.loc[want_start:want_end]
    if len(window) < 2:
        raise SystemExit(
            f"{base}: only {len(window)} bars between {start} and {end}; "
            f"the strategy needs ~1400 bars of warm-up before it trades"
        )
    return window


def _fetch_native(base: str, start_ms: int, end_ms: int, exchange: str) -> list[list]:
    """Repo client: handles every supported exchange, honours rate limits."""
    from app.data_sources.native_crypto import create_native_crypto_client

    client = create_native_crypto_client(exchange, "swap")
    pair = f"{base}/{QUOTE}"
    page = client.ohlcv_page_limit(historical=True)
    rows: list[list] = []
    cursor = start_ms
    while cursor < end_ms:
        batch = client.fetch_ohlcv(pair, "1h", since=cursor, limit=page, until=end_ms)
        if not batch:
            break
        rows.extend(batch)
        next_cursor = int(batch[-1][0]) + 3_600_000
        if next_cursor <= cursor:
            break
        cursor = next_cursor
        if len(rows) % (page * 5) < page:
            print(f"[fetch ] {base}: {len(rows)} bars ...")
        time.sleep(0.12)  # stay well inside the public rate limit
    return rows


def _fetch_binance_stdlib(base: str, start_ms: int, end_ms: int) -> list[list]:
    """Binance public REST, straight from the standard library.

    Fallback for when the repo's data client cannot be imported. USDT-M futures
    first (that is what ``@swap`` means), spot second for symbols with no
    perpetual. No key, no dependency beyond urllib.

    A seven-year history is ~65 pages, and public REST drops connections in the
    middle of long runs. Three things therefore matter more than speed:

    * each page is retried with backoff before giving up;
    * rows already downloaded are kept -- the first version cleared them on any
      error and started the whole range again on the next endpoint, so a single
      SSL EOF at page 20 discarded 20 000 good bars;
    * a run that ends early returns what it has, and the caller merges it into
      the cache, so the next run resumes from a higher cursor instead of zero.
    """
    import json as _json
    import urllib.error
    import urllib.request

    symbol = f"{base}{QUOTE}"
    endpoints = (
        ("https://fapi.binance.com/fapi/v1/klines", "USDT-M futures"),
        ("https://api.binance.com/api/v3/klines", "spot"),
    )
    problem = "no endpoint answered"
    for url, label in endpoints:
        rows: list[list] = []
        cursor = start_ms
        while cursor < end_ms:
            query = f"{url}?symbol={symbol}&interval=1h&startTime={cursor}&endTime={end_ms}&limit=1000"
            batch = None
            for attempt in range(3):
                request = urllib.request.Request(
                    query, headers={"User-Agent": "quantdinger-backtest/1.0"}
                )
                try:
                    with urllib.request.urlopen(request, timeout=30) as response:
                        batch = _json.loads(response.read().decode("utf-8"))
                    break
                except urllib.error.HTTPError as exc:
                    problem = f"{label}: HTTP {exc.code} {exc.reason}"
                    if exc.code in (418, 429) or 500 <= exc.code < 600:
                        time.sleep(2.0 * (attempt + 1))
                        continue
                    break
                except Exception as exc:
                    problem = f"{label}: {type(exc).__name__}: {exc}"
                    time.sleep(1.5 * (attempt + 1))
                    continue
            if batch is None:
                break
            if not batch:
                problem = f"{label}: empty response for {symbol}"
                break
            rows.extend(
                [int(item[0]), float(item[1]), float(item[2]), float(item[3]), float(item[4]), float(item[5])]
                for item in batch
            )
            cursor = int(batch[-1][0]) + 3_600_000
            print(f"[fetch ] {base}: {len(rows)} bars ({label}) ...")
            time.sleep(0.15)
        if rows:
            if cursor < end_ms:
                print(
                    f"[fetch ] {base}: stopped early at {len(rows)} bars ({problem}); "
                    f"keeping them and resuming next run"
                )
            return rows
    raise SystemExit(
        f"could not download {symbol} 1h candles: {problem}\n"
        f"Nothing was kept, so the cache is unchanged. Retry, or drop a CSV at "
        f"{_frame_path(Path('data'), base)} (columns timestamp,open,high,low,close,volume)."
    )


def _download(base: str, start: str, end: str, exchange: str):
    import pandas as pd

    start_ms = int(pd.Timestamp(start).timestamp() * 1000)
    end_ms = int(pd.Timestamp(end).timestamp() * 1000)

    bootstrap_app()
    rows: list[list] = []
    try:
        rows = _fetch_native(base, start_ms, end_ms, exchange)
    except SystemExit:
        raise
    except Exception as exc:
        print(f"[fetch ] repo data client unavailable ({type(exc).__name__}: {exc})")
        if exchange != "binance":
            raise SystemExit(
                f"could not load {base}/{QUOTE} from {exchange}: {exc}\n"
                f"Only the Binance path has a dependency-free fallback; pass --exchange binance,\n"
                f"or drop a CSV at {_frame_path(Path('data'), base)}."
            ) from exc

    if not rows:
        if exchange != "binance":
            raise SystemExit(f"no candles returned for {base}/{QUOTE} on {exchange}")
        print("[fetch ] falling back to Binance public REST (stdlib only)")
        rows = _fetch_binance_stdlib(base, start_ms, end_ms)

    if not rows:
        raise SystemExit(f"no candles returned for {base}/{QUOTE} on {exchange}")
    return pd.DataFrame(
        [{"timestamp": int(r[0]), "open": r[1], "high": r[2], "low": r[3], "close": r[4], "volume": r[5]} for r in rows]
    )


# -------------------------------------------------------------------- engine
def _prepare_runtime(confined: bool) -> None:
    os.environ["QD_STRATEGY_RUNTIME_WORKER"] = "1"
    if not confined:
        os.environ.setdefault("SAFE_EXEC_ALLOW_NO_LANDLOCK", "1")
        print(
            "[env   ] SAFE_EXEC_ALLOW_NO_LANDLOCK=1: strategy code runs without filesystem\n"
            "         confinement. Fine on a machine you control; use --confined on Linux."
        )
        if sys.platform == "darwin":
            # macOS provides none of the three kernel boundaries the sandbox
            # wants: Landlock and seccomp are Linux facilities, and RLIMIT_AS is
            # present in the resource module but not honoured for mmap -- which
            # is how numpy and pandas allocate. Each is a separate opt-out
            # because each is a separate capability, and the worker refuses to
            # start without one, so they are set together and the cost is stated
            # once, here, instead of in three tracebacks.
            os.environ.setdefault("SAFE_EXEC_ALLOW_NO_MEMORY_LIMIT", "1")
            os.environ.setdefault("SAFE_EXEC_ALLOW_NO_SECCOMP", "1")
            print(
                "[env   ] macOS has no kernel sandbox, so two more opt-outs are set:\n"
                "           SAFE_EXEC_ALLOW_NO_MEMORY_LIMIT=1  no address-space ceiling\n"
                "           SAFE_EXEC_ALLOW_NO_SECCOMP=1       no syscall filter\n"
                "         Still true: separate process, clean environment, restricted\n"
                "         builtins, wall-clock timeout, output cap, Python-level socket\n"
                "         block (native code can bypass that last one).\n"
                "         Not true: strategy code can read any file this process can\n"
                "         read, and can exhaust this machine's memory.\n"
                "         Right for a single-user laptop. Never for a shared host."
            )
    bootstrap_app()


def _code_for(instrument: str) -> str:
    source = STRATEGY.read_text(encoding="utf-8")
    marker = 'INSTRUMENT = "Crypto:BTC/USDT@swap"'
    if marker not in source:
        raise SystemExit(f"{STRATEGY} no longer declares {marker}")
    return source.replace(marker, f'INSTRUMENT = "{instrument}"')


def runner_class():
    """Import the engine, and turn a missing package into an instruction.

    ``app.services.strategy_v2.runtime`` pulls in tenancy context (Flask),
    metrics (prometheus_client) and crypto helpers (cryptography) on the way.
    None of that is used by a backtest, but all of it must be importable, and
    a bare ModuleNotFoundError here reads like the script is broken.
    """
    try:
        from app.services.strategy_v2.runtime import StrategyV2BacktestRunner
    except ModuleNotFoundError as exc:
        name = getattr(exc, "name", "") or ""
        if name.split(".")[0] in {"numpy", "pandas"}:
            raise  # preflight() already explained this one
        raise SystemExit(
            f"the v2 engine needs a package that is not installed here: {name or exc}\n"
            "The runner needs six packages, not the whole backend (no database, no Celery):\n"
            "  pip install -r docs/strategies/delphi/requirements-local.txt\n"
        ) from exc
    return StrategyV2BacktestRunner


def run_one(code: str, instrument: str, frame, params: dict, args):
    StrategyV2BacktestRunner = runner_class()

    runner = StrategyV2BacktestRunner(
        code=code,
        frames={instrument: frame},
        initial_capital=float(args.initial_capital),
        params=params,
        commission=float(args.commission),
        slippage=float(args.slippage),
        leverage_enabled=True,
        leverage=float(args.leverage),
    )
    return runner.run()


def _stdev(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    variance = sum((value - mean) ** 2 for value in values) / (len(values) - 1)
    return variance ** 0.5


def _t_stat(values: list[float]) -> float:
    """Mean trade profit over its standard error.

    The column that says whether a 15-trade curve means anything. Below ~2 the
    mean is inside the noise of its own dispersion, and the right response is
    "collect more trades", not "tune a parameter".
    """
    if len(values) < 3:
        return 0.0
    deviation = _stdev(values)
    if deviation <= 0:
        return 0.0
    return (sum(values) / len(values)) / (deviation / (len(values) ** 0.5))


def _buy_and_hold(frame, curve) -> float:
    """Return of simply holding the asset over the window the engine traded.

    Sliced to the equity curve's own timestamps so the comparison covers the
    same bars: a strategy that could only start after 1400 bars of warm-up must
    not be compared with a buy-and-hold that started on day one.
    """
    import pandas as pd

    if frame is None or not len(curve):
        return 0.0
    try:
        start = frame.index[0]
        end = frame.index[-1]
        first = curve[0].get("time")
        last = curve[-1].get("time")
        if first and last:
            window = frame.loc[pd.Timestamp(first):pd.Timestamp(last)]
            if len(window) > 1:
                return float(window["close"].iloc[-1] / window["close"].iloc[0] - 1.0)
    except Exception:
        pass
    follow = 0
    return float(frame["close"].iloc[-1] / frame["close"].iloc[follow] - 1.0) if len(frame) > 1 else 0.0


def _benchmark(frame, curve) -> dict:
    """Buy & hold over the same bars, with its own drawdown and Calmar.

    The report already showed the benchmark's *return* next to every strategy
    row, which let a 0.3x-exposure book that returns half as much look worse
    than a 1x book that returns twice as much and loses 77% doing it. Return
    without the benchmark's own drawdown is not a comparison, it is a number
    sitting in the same table as another number.

    Sliced to the equity curve's timestamps, exactly like ``_buy_and_hold``, so
    the warm-up bars are excluded from both sides.
    """
    import pandas as pd

    empty = {"return": 0.0, "max_dd": 0.0, "calmar": 0.0}
    if frame is None or not len(curve):
        return empty
    window = frame
    try:
        first = curve[0].get("time")
        last = curve[-1].get("time")
        if first and last:
            sliced = frame.loc[pd.Timestamp(first):pd.Timestamp(last)]
            if len(sliced) > 1:
                window = sliced
    except Exception:
        pass
    if len(window) < 2:
        return empty
    closes = [float(value) for value in window["close"].tolist()]
    if closes[0] <= 0:
        return empty

    peak = closes[0]
    drawdown = 0.0
    for value in closes:
        peak = max(peak, value)
        drawdown = min(drawdown, value / peak - 1.0)

    total = closes[-1] / closes[0] - 1.0
    try:
        span = (window.index[-1] - window.index[0]).total_seconds() / 86400.0 / 365.25
    except Exception:
        span = 0.0
    calmar = 0.0
    if span > 0 and drawdown < 0 and total > -1.0:
        annual = (1.0 + total) ** (1.0 / span) - 1.0
        calmar = annual / abs(drawdown)
    return {"return": total, "max_dd": drawdown, "calmar": calmar}


def _metrics(result: dict, frame=None) -> dict:
    """Equity-curve metrics, computed here so the units are unambiguous.

    The engine's ``totalReturn`` / ``maxDrawdown`` fields are reported in
    different units across versions (percent vs fraction), which is exactly the
    kind of thing that turns a table into nonsense. Recomputing from the curve
    keeps every row comparable.
    """
    import pandas as pd

    curve = result.get("equityCurve") or []
    values = [float(point.get("value") or 0.0) for point in curve if isinstance(point, dict)]
    initial = float(result.get("initialCapital") or (values[0] if values else 0.0) or 0.0)
    final = float(result.get("finalEquity") or (values[-1] if values else 0.0) or 0.0)
    total_return = (final / initial - 1.0) if initial > 0 else 0.0
    peak = 0.0
    max_dd = 0.0
    for value in values:
        peak = max(peak, value)
        if peak > 0:
            max_dd = min(max_dd, value / peak - 1.0)

    def num(key, default=0.0):
        value = result.get(key)
        return float(value) if isinstance(value, (int, float)) else default

    # Exposure is what makes cross-variant comparison honest here: the random
    # control takes 94 trades where the signal engine takes 4, so "more return"
    # can be nothing but "more time in the market". grossExposure is a fraction
    # of equity (0.9 = 90% notional, 2.7 = 3x).
    exposures = [
        abs(float(point.get("grossExposure") or 0.0))
        for point in curve
        if isinstance(point, dict)
    ]
    avg_exposure = sum(exposures) / len(exposures) if exposures else 0.0
    in_market = sum(1 for value in exposures if value > 1e-9) / len(exposures) if exposures else 0.0
    bake = _benchmark(frame, curve)
    buy_hold = bake["return"]

    # Trade anatomy: 13 trades at +75% and 13 trades at -20% look identical in
    # the return column, and differ completely in what you would do next.
    trades = [item for item in (result.get("trades") or []) if isinstance(item, dict)]
    profits = [float(item.get("profit") or 0.0) for item in trades]

    # A position that is rebalanced ten times is one decision, not ten. The
    # engine books every partial close as a closed trade, and those records all
    # carry the *original* entry time, so grouping by (side, entry_time)
    # recovers the episode the strategy actually took. Without this, a book
    # that trades continuously reports a per-trade t-statistic computed over
    # serially dependent fragments of the same bet.
    episode_totals: dict[tuple, float] = {}
    for item in trades:
        key = (str(item.get("side") or ""), str(item.get("entry_time") or ""))
        episode_totals[key] = episode_totals.get(key, 0.0) + float(item.get("profit") or 0.0)
    episode_profits = list(episode_totals.values())
    holds = []
    exits: dict[str, int] = {}
    for item in trades:
        try:
            holds.append(
                (pd.Timestamp(item["exit_time"]) - pd.Timestamp(item["entry_time"])).total_seconds() / 3600.0
            )
        except Exception:
            pass
        reason = str(item.get("close_reason") or "unknown")
        exits[reason] = exits.get(reason, 0) + 1

    return {
        "return": total_return,
        "buy_hold": buy_hold,
        "bh_dd": bake["max_dd"],
        "bh_calmar": bake["calmar"],
        # A 0.2x book that draws down 50% did not lose that to the asset: at
        # 0.2x, holding through the benchmark's worst drawdown costs 0.2 of it.
        # The difference is what the entries and exits cost on top of beta, and
        # it is the number that says whether a regime is avoiding crashes or
        # merely buying failed rallies.
        "beta_dd": bake["max_dd"] * avg_exposure,
        "timing_dd": max_dd - bake["max_dd"] * avg_exposure,
        "excess": total_return - buy_hold,
        "exposure": avg_exposure,
        "in_market": in_market,
        "ret_per_exposure": (total_return / avg_exposure) if avg_exposure > 1e-9 else 0.0,
        "avg_trade": (sum(profits) / len(profits) / initial) if profits and initial else 0.0,
        "std_trade": (_stdev(profits) / initial) if len(profits) > 1 and initial else 0.0,
        "t_stat": _t_stat(profits),
        # Raw per-trade returns, kept out of the CSV but used to pool symbols:
        # a variant's real sample size is every trade it took everywhere.
        "trade_returns": [(value / initial) for value in profits] if initial else [],
        "episode_returns": [(value / initial) for value in episode_profits] if initial else [],
        "episodes": len(episode_profits),
        "avg_episode": (sum(episode_profits) / len(episode_profits) / initial) if episode_profits and initial else 0.0,
        "t_episode": _t_stat(episode_profits),
        "median_trade": (sorted(profits)[len(profits) // 2] / initial) if profits and initial else 0.0,
        "hold_hours": (sum(holds) / len(holds)) if holds else 0.0,
        "exits": ", ".join(f"{name}x{count}" for name, count in sorted(exits.items(), key=lambda kv: -kv[1])),
        "max_dd": max_dd,
        "sharpe": num("sharpeRatio"),
        "calmar": num("calmarRatio"),
        "closed_trades": num("totalTrades"),
        "executions": num("totalExecutions"),
        # The engine reports winRate as a percentage (25.0 for 25%); the report
        # formats fractions, so normalise here rather than in every formatter.
        "win_rate": num("winRate") / 100.0,
        "fees": num("totalCommission"),
        "final_equity": final,
    }


def _explain_diag(payload: str) -> str:
    """Turn ``key=count`` pairs into a readable rejection funnel.

    The counters are cumulative and some overlap (a bar can be both trend-flat
    and far from the average), so this prints them in pipeline order with a
    one-line gloss rather than pretending they sum to anything.
    """
    counts = {}
    for token in payload.split():
        if "=" not in token:
            continue
        key, _, value = token.partition("=")
        try:
            counts[key] = int(value)
        except ValueError:
            pass
    gloss = [
        ("bars", "1H bars processed"),
        ("warmup", "skipped: warm-up / before trade_start"),
        ("gate_no_trend", "skipped: daily trend not established"),
        ("fractals", "fractals found"),
        ("gate_impulse", "fractals rejected: impulse test"),
        ("gate_impulse_not_ready", "  ... no fresh 48H break at that moment"),
        ("gate_impulse_used", "  ... impulse already spent (rearm window)"),
        ("gate_sr_distance", "fractals rejected: extreme not near EMA20/50/neck"),
        ("gate_pullback", "fractals rejected: pullback too shallow"),
        ("armed_long", "armed long"),
        ("armed_short", "armed short"),
        ("arm_expired", "arms expired before confirmation"),
        ("arm_invalidated", "arms invalidated (structure broken / trend lost)"),
        ("confirmed", "arms confirmed by a close beyond the neck"),
        ("gate_dist_near", "skipped: glued to EMA50_d (< min_dist_atr_d)"),
        ("gate_dist_far", "skipped: too extended (> max_dist_atr_d)"),
        ("cooldown_blocked", "skipped: post-stop cooldown"),
        ("stop_rejected_tight", "skipped: structural stop too tight"),
        ("stop_rejected_wide", "skipped: structural stop too wide"),
        ("entries", "entries taken"),
    ]
    lines = ["[diag  ] rejection funnel:"]
    widest = max((len(text) for _, text in gloss), default=10)
    for key, text in gloss:
        if key in counts:
            lines.append(f"         {counts[key]:>7}  {text:<{widest}}  ({key})")
    for key, value in counts.items():
        if key not in {k for k, _ in gloss}:
            lines.append(f"         {value:>7}  {key}")
    return "\n".join(lines)


def _pooled_table(pooled: dict) -> list[str]:
    """One row per variant, pooling every symbol's trades *and* episodes.

    Per-symbol rows answer "does this work on BTC". The pooled row answers the
    only question that decides anything: is the mean outcome different from
    zero, with the sample the whole run actually produced.

    Both statistics are shown because they answer different questions. A
    trailing-stop book that rebalances gets many "trades" out of few decisions,
    so the fragment t is computed over serially dependent observations and
    reads high; the episode t counts one decision once. For a strategy that
    enters and exits as a unit the two columns agree, and that agreement is
    itself the check that the grouping is right.
    """
    lines = [
        "",
        "## Pooled across symbols",
        "",
        "| variant | trades | mean trade | t | episodes | mean episode | std episode | t episode |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for variant, values in pooled.items():
        fragments = values.get("trades") or []
        episodes = values.get("episodes") or []
        if not fragments and not episodes:
            lines.append(f"| `{variant}` | 0 | - | - | 0 | - | - | - |")
            continue

        def mean(values):
            return sum(values) / len(values) if values else 0.0

        def t_stat(values):
            if len(values) < 3:
                return 0.0
            spread = _stdev(values)
            return (mean(values) / (spread / (len(values) ** 0.5))) if spread > 0 else 0.0

        lines.append(
            "| `{}` | {} | {:+.2%} | {:.1f} | {} | {:+.2%} | {:.2%} | {:.1f} |".format(
                variant, len(fragments), mean(fragments), t_stat(fragments),
                len(episodes), mean(episodes), _stdev(episodes), t_stat(episodes),
            )
        )
    lines += [
        "",
        "`trades` are position changes as the engine books them; a book that",
        "rebalances registers several per decision, so that column's t reads high.",
        "`episodes` group them back into one bet each -- that is the number to",
        "believe. |t| below 2 means the mean is inside the noise of its own spread.",
    ]
    return lines


def _render(rows: list[dict], symbols: list[str], pooled: dict | None = None) -> str:
    def fmt(v):
        return f"{v:.3f}" if isinstance(v, float) else str(v)

    lines = [
        "# Delphi II local ablation",
        "",
        "Execution model: signal at bar close, fill at the next bar's open.",
        "`trades` counts closed round trips; `fills` counts executions.",
        "Read `trades` first: under ~30 closed trades the return column is noise.",
        "",
        "| variant | " + " | ".join(f"{s} ret / dd / trades / fills" for s in symbols) + " |",
        "|---|" + "---|" * len(symbols),
    ]
    by_variant: dict[str, dict[str, dict]] = {}
    for row in rows:
        by_variant.setdefault(row["variant"], {})[row["symbol"]] = row
    for vid, per_symbol in by_variant.items():
        cells = []
        for sym in symbols:
            row = per_symbol.get(sym)
            if not row:
                cells.append("-")
                continue
            cells.append(
                f"{row['return']:.2%} / {row['max_dd']:.2%} / "
                f"{int(row['closed_trades'])} / {int(row['executions'])}"
            )
        lines.append(f"| `{vid}` | " + " | ".join(cells) + " |")

    lines += [
        "",
        "## Full metrics",
        "",
        "| variant | symbol | return | max dd | sharpe | calmar | trades | episodes | fills | win rate | fees | avg trade | median | std | t | t episode | hold (h) |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        lines.append(
            "| `{}` | {} | {:.2%} | {:.2%} | {:.2f} | {:.2f} | {} | {} | {} | {:.1%} | {:.2f} | "
            "{:+.2%} | {:+.2%} | {:.2%} | {:.1f} | {:.1f} | {:.0f} |".format(
                row["variant"], row["symbol"], row["return"], row["max_dd"], row["sharpe"],
                row["calmar"], int(row["closed_trades"]), int(row.get("episodes", 0)),
                int(row["executions"]), row["win_rate"], row["fees"], row["avg_trade"],
                row["median_trade"], row["std_trade"], row["t_stat"],
                row.get("t_episode", 0.0), row["hold_hours"],
            )
        )

    # Why the trades ended is what tells you whether the exits are doing the
    # work: a trend system whose wins are all "stop" is not a trend system.
    lines += [
        "",
        "## Exit anatomy",
        "",
        "| variant | symbol | exits |",
        "|---|---|---|",
    ]
    for row in rows:
        lines.append(f"| `{row['variant']}` | {row['symbol']} | {row['exits'] or '-'} |")

    # The table that decides whether any of the above means anything: how much
    # capital was deployed, and whether simply holding the asset did better.
    lines += [
        "",
        "## Exposure and the beta question",
        "",
        "`buy & hold` is the asset over the same bars the engine traded."
        "`excess` is the only column that answers \"did the strategy add anything\".",
        "`ret/exp` divides return by average gross exposure, so a variant that is"
        " simply in the market more often does not look clever; it is shown as"
        " n/a below 0.25x average exposure, where the division is meaningless.",
        "`b&h dd` and `b&h calmar` are the benchmark's own drawdown and Calmar over"
        " the same bars. A return column next to another return column is not a"
        " comparison; a Calmar column next to a Calmar column is.",
        "`beta dd` is what that average exposure would have lost simply holding"
        " through the benchmark's worst drawdown; `timing dd` is the rest -- what the"
        " entries and exits cost beyond beta. When timing dd is far more negative than"
        " beta dd, the drawdown came from buying failed rallies, not from the asset.",
        "",
        "| variant | symbol | ret | max dd | beta dd | timing dd | calmar | buy & hold | b&h dd |"
        " b&h calmar | excess | avg exposure | time in mkt | ret/exp | trades |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        # Return per unit of exposure is only meaningful when there is exposure
        # to divide by; a 1%-in-market variant produces a six-digit ratio that
        # says nothing except "divided by almost zero".
        ratio = f"{row['ret_per_exposure']:+.1%}" if row["exposure"] >= 0.25 else "n/a"
        lines.append(
            "| `{}` | {} | {:.2%} | {:.2%} | {:.2%} | {:.2%} | {:.2f} | {:.2%} | {:.2%} |"
            " {:.2f} | {:+.2%} | {:.2f}x | {:.0%} | {} | {} |".format(
                row["variant"], row["symbol"], row["return"], row["max_dd"],
                row.get("beta_dd", 0.0), row.get("timing_dd", 0.0), row["calmar"],
                row["buy_hold"], row.get("bh_dd", 0.0), row.get("bh_calmar", 0.0),
                row["excess"], row["exposure"], row["in_market"], ratio,
                int(row["closed_trades"]),
            )
        )

    if pooled:
        lines += _pooled_table(pooled)

    lines += [
        "",
        "## How to read this",
        "",
        "1. `random_entry` vs the rest, **at comparable exposure**: if random entry",
        "   is ahead, the S/R + fractal engine adds no information. Compare `excess`",
        "   and `ret/exp`, never raw `ret` alone: the control trades far more often.",
        "2. `v50_literal` vs `baseline`: how much of the original number came from",
        "   the bugs rather than from the design.",
        "3. Any row identical to `baseline` to the basis point is a dead switch: the",
        "   gate it removes never bound. That is a finding, not a failure.",
        "4. `v6_voltarget` vs `baseline`: the refactor should keep most of the return",
        "   and shrink the spread across symbols.",
        "",
        "Absolute numbers are not comparable with the QuantPlatform backtests:",
        "different fill model, and funding is not modelled here.",
    ]
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--variants", default=None, help="comma separated subset of variant ids")
    parser.add_argument("--list-variants", action="store_true")
    parser.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS), help="BTC,ETH,SOL")
    parser.add_argument("--data-dir", default=str(HERE / "data"))
    parser.add_argument("--out-dir", default=str(HERE / "out"))
    parser.add_argument("--fetch", action="store_true", help="download missing candles from the exchange")
    parser.add_argument("--exchange", default="binance")
    parser.add_argument("--start", default="2023-10-15")
    parser.add_argument("--end", default="2026-07-01")
    parser.add_argument("--initial-capital", type=float, default=10000.0)
    parser.add_argument("--commission", type=float, default=0.0005)
    parser.add_argument("--slippage", type=float, default=0.0002)
    parser.add_argument("--leverage", type=float, default=3.0)
    parser.add_argument("--confined", action="store_true", help="do not set SAFE_EXEC_ALLOW_NO_LANDLOCK")
    parser.add_argument("--dry-run", action="store_true", help="print the matrix and exit")
    parser.add_argument(
        "--diagnose", action="store_true",
        help="run one variant per symbol with gate-level rejection counters "
             "(implies diag=1 and, unless given, --variants baseline)",
    )
    args = parser.parse_args(argv)

    preflight()
    variants = build_variants()
    if args.diagnose:
        # A quiet run is the default failure mode here, and it looks exactly
        # like a losing one. Counters, not parameters, answer "why so few trades".
        args.variants = args.variants or "baseline"
        for item in variants:
            item["params"]["diag"] = 1

    if args.list_variants:
        for item in variants:
            print(f"{item['id']:<16} {item['title']}")
        return 0
    if args.variants:
        wanted = {name.strip() for name in args.variants.split(",") if name.strip()}
        known = {item["id"] for item in variants}
        if wanted - known:
            raise SystemExit(f"unknown variant(s): {sorted(wanted - known)}\nknown: {sorted(known)}")
        variants = [item for item in variants if item["id"] in wanted]

    bases = [item.strip().upper() for item in args.symbols.split(",") if item.strip()]
    print(f"{len(variants)} variants x {len(bases)} symbols = {len(variants) * len(bases)} backtests")
    if args.dry_run:
        print(json.dumps([{k: v for k, v in item.items() if k != 'params'} for item in variants],
                         ensure_ascii=False, indent=2))
        return 0

    _prepare_runtime(confined=args.confined)
    import pandas as pd  # noqa: F401  (import after sys.path setup)

    data_dir = Path(args.data_dir)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    frames = {}
    for base in bases:
        frame = load_frame(data_dir, base, fetch=args.fetch, start=args.start, end=args.end,
                           exchange=args.exchange)
        frames[base] = frame
        print(f"[data  ] {base}: {len(frame)} bars {frame.index[0]} .. {frame.index[-1]}")

    rows = []
    pooled: dict[str, dict] = {}
    for variant in variants:
        for base in bases:
            instrument = f"Crypto:{base}/{QUOTE}@swap"
            code = _code_for(instrument)
            started = time.time()
            result = run_one(code, instrument, frames[base], variant["params"], args)
            metrics = _metrics(result, frames[base])
            bucket = pooled.setdefault(variant["id"], {"trades": [], "episodes": []})
            bucket["trades"].extend(metrics.pop("trade_returns", []))
            bucket["episodes"].extend(metrics.pop("episode_returns", []))
            rows.append({"variant": variant["id"], "symbol": base, **metrics})
            print(
                f"[run   ] {variant['id']:<16} {base:<4} "
                f"ret={metrics['return']:>8.2%} dd={metrics['max_dd']:>8.2%} "
                f"trades={int(metrics['closed_trades']):>4} fills={int(metrics['executions']):>4} "
                f"({time.time() - started:.1f}s)"
            )
            # Log lines arrive as "[info] [diag] bars=...". The hook fires every
            # bar, so keep the last line: counters are cumulative.
            diag_lines = [
                line.split("[diag]", 1)[1]
                for line in (result.get("logs") or [])
                if isinstance(line, str) and "[diag]" in line
            ]
            if diag_lines:
                print(_explain_diag(diag_lines[-1]))

    csv_path = out_dir / "delphi_local_results.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    report = _render(rows, bases, pooled)
    md_path = out_dir / "delphi_local_summary.md"
    md_path.write_text(report, encoding="utf-8")
    print(f"\nwrote {csv_path}\nwrote {md_path}\n")
    print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
