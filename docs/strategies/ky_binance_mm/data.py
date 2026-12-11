from __future__ import annotations
import time
from pathlib import Path
from typing import Optional
import pandas as pd
import requests

BINANCE_KLINES = "https://api.binance.com/api/v3/klines"
BINANCE_FAPI_KLINES = "https://fapi.binance.com/fapi/v1/klines"


def _endpoint(market: str) -> str:
    return BINANCE_FAPI_KLINES if market == "futures" else BINANCE_KLINES


def fetch_binance_klines(symbol: str = "BTCUSDT", interval: str = "1m", start_ms: Optional[int] = None,
                         end_ms: Optional[int] = None, limit: int = 1000, max_bars: int = 5000,
                         market: str = "spot") -> pd.DataFrame:
    """Fetch klines. If end_ms is provided (or neither provided), pages backward from end/latest."""
    rows = []
    url = _endpoint(market)
    cur_end = end_ms
    cur_start = start_ms
    # forward mode when start_ms given and no end_ms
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
            # backward pagination: prepend older bars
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


def load_or_fetch_csv(path: str | Path, **kwargs) -> pd.DataFrame:
    path = Path(path)
    if path.exists():
        df = pd.read_csv(path)
        if "timestamp" in df.columns:
            df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
        return df
    df = fetch_binance_klines(**kwargs)
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(path, index=False)
    return df
