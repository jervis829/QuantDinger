from __future__ import annotations
import json
import time
from pathlib import Path
from typing import Optional
import pandas as pd
import requests

# Unified crypto kline data directory (shared with the delphi strategy package).
DATA_DIR = Path("/Users/apple/quantdinger-src/docs/strategies/delphi/data")

BINANCE_KLINES = "https://api.binance.com/api/v3/klines"
BINANCE_FAPI_KLINES = "https://fapi.binance.com/fapi/v1/klines"

# Columns stored in DATA_DIR (same convention as the delphi 1h files).
STORE_COLUMNS = ["timestamp", "open", "high", "low", "close", "volume"]


def _endpoint(market: str) -> str:
    return BINANCE_FAPI_KLINES if market == "futures" else BINANCE_KLINES


def _to_epoch_seconds(ts: pd.Series) -> pd.Series:
    return (pd.to_datetime(ts, utc=True).astype("int64") // 10 ** 9)


def read_stored_csv(path: str | Path) -> pd.DataFrame:
    """Read a kline CSV from DATA_DIR (unix-second timestamps)."""
    df = pd.read_csv(path)
    if "timestamp" not in df.columns:
        raise ValueError(f"missing timestamp column: {path}")
    ts = pd.to_numeric(df["timestamp"], errors="coerce")
    if ts.dropna().max() > 1e11:  # milliseconds
        df["timestamp"] = pd.to_datetime(ts, unit="ms", utc=True)
    else:
        df["timestamp"] = pd.to_datetime(ts, unit="s", utc=True)
    for c in ("open", "high", "low", "close", "volume"):
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    extra = [c for c in ("taker_base", "taker_quote", "trades") if c in df.columns]
    df = df[["timestamp"] + [c for c in STORE_COLUMNS if c != "timestamp"] + extra].dropna(subset=["timestamp", "close"])
    return df.sort_values("timestamp").reset_index(drop=True)


def write_stored_csv(df: pd.DataFrame, path: str | Path, meta: Optional[dict] = None) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    out = pd.DataFrame({
        "timestamp": _to_epoch_seconds(df["timestamp"]),
        "open": df["open"].round(8), "high": df["high"].round(8),
        "low": df["low"].round(8), "close": df["close"].round(8),
        "volume": df["volume"].round(8),
    })
    # keep signed-taker flow when available (used for the imbalance signal)
    for extra in ("taker_base", "taker_quote", "trades"):
        if extra in df.columns:
            out[extra] = pd.to_numeric(df[extra], errors="coerce").fillna(0.0).round(8)
    out.to_csv(path, index=False)
    if meta is not None:
        Path(str(path).replace(".csv", ".meta.json")).write_text(json.dumps(meta, indent=2))
    return path


def fetch_binance_klines(symbol: str = "BTCUSDT", interval: str = "1m", start_ms: Optional[int] = None,
                         end_ms: Optional[int] = None, limit: int = 1000, max_bars: int = 5000,
                         market: str = "spot") -> pd.DataFrame:
    """Fetch klines. If end_ms is provided (or neither provided), pages backward from end/latest."""
    rows = []
    url = _endpoint(market)
    cur_end = end_ms
    cur_start = start_ms
    forward = start_ms is not None and end_ms is None
    while len(rows) < max_bars:
        params = {"symbol": symbol, "interval": interval, "limit": min(limit, max_bars - len(rows)) if forward else limit}
        if forward:
            params["startTime"] = cur_start
        else:
            if cur_end is not None:
                params["endTime"] = cur_end
            if cur_start is not None:
                params["startTime"] = cur_start
        r = requests.get(url, params=params, timeout=20)
        r.raise_for_status()
        batch = r.json()
        if not batch:
            break
        if forward:
            rows.extend(batch)
            cur_start = batch[-1][0] + 1
            if len(batch) < params["limit"]:
                break
        else:
            rows = batch + rows
            cur_end = batch[0][0] - 1
            if cur_start is not None and cur_end < cur_start:
                break
            if len(batch) < limit:
                break
        time.sleep(0.12)
    cols = ["open_time","open","high","low","close","volume","close_time","qav","trades","taker_base","taker_quote","ignore"]
    df = pd.DataFrame(rows, columns=cols)
    if df.empty:
        return df
    for c in ["open","high","low","close","volume","taker_base","taker_quote"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df["timestamp"] = pd.to_datetime(df["open_time"], unit="ms", utc=True)
    df = df[["timestamp","open","high","low","close","volume","taker_base","taker_quote","trades"]].dropna()
    df = df.drop_duplicates("timestamp").sort_values("timestamp").reset_index(drop=True)
    if len(df) > max_bars:
        df = df.iloc[-max_bars:].reset_index(drop=True)
    return df


def fetch_and_store(symbol: str, interval: str, max_bars: int, market: str = "spot") -> pd.DataFrame:
    """Fetch klines and persist them in the shared DATA_DIR (delphi format)."""
    path = data_path(symbol, interval)
    df = fetch_binance_klines(symbol=symbol, interval=interval, max_bars=max_bars, market=market)
    if df.empty:
        return df
    ts = df["timestamp"]
    write_stored_csv(df, path, meta={
        "requested_start": str(ts.min()), "requested_end": str(ts.max()),
        "provided_start": str(ts.min()), "provided_end": str(ts.max()),
        "source": f"binance {market} klines {interval}", "rows": int(len(df)),
    })
    return read_stored_csv(path)


def load_or_fetch_csv(path: str | Path, **kwargs) -> pd.DataFrame:
    """Load klines from DATA_DIR; fetch and persist in delphi format when missing."""
    path = Path(path)
    if path.exists():
        return read_stored_csv(path)
    df = fetch_binance_klines(**kwargs)
    if df.empty:
        return df
    ts = df["timestamp"]
    write_stored_csv(df, path, meta={
        "requested_start": str(ts.min()), "requested_end": str(ts.max()),
        "provided_start": str(ts.min()), "provided_end": str(ts.max()),
        "source": f"binance {kwargs.get('market','spot')} klines {kwargs.get('interval','1m')}",
        "rows": int(len(df)),
    })
    return read_stored_csv(path)


def data_path(symbol: str, interval: str) -> Path:
    return DATA_DIR / f"{symbol.upper()}_{interval}.csv"


def list_symbols(interval: str = "1h") -> list[str]:
    if not DATA_DIR.exists():
        return []
    syms = []
    for p in sorted(DATA_DIR.glob(f"*_{interval}.csv")):
        syms.append(p.stem.rsplit(f"_{interval}", 1)[0])
    return syms
