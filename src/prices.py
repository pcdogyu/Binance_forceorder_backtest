from __future__ import annotations

from typing import Iterable, Optional, Tuple, List
import os
import pandas as pd
import time
import sqlite3
import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

from .influx_client import InfluxConnector


def load_prices_from_influx(
    ic: InfluxConnector,
    start: str,
    stop: str,
    symbols: Iterable[str],
    measurement: str = "klines",
    interval: str = "1d",
) -> pd.DataFrame:
    df = ic.fetch_klines(start=start, stop=stop, measurement=measurement, interval=interval, symbols=symbols)
    if df.empty:
        return df
    # Expect tidy format with fields in _field/_value
    needed = {"open", "high", "low", "close", "volume"}
    if {"_field", "_value", "symbol"}.issubset(df.columns):
        df = df.reset_index().pivot_table(index=["_time", "symbol"], columns="_field", values="_value")
        df = df.rename_axis(index={"_time": "date", "symbol": "symbol"}).reset_index()
    elif needed.issubset(set(df.columns)) and "symbol" in df.columns and "date" in df.columns:
        pass
    else:
        raise ValueError("Unexpected kline schema in Influx result; expected tidy _field/_value or wide OHLCV")
    df["date"] = pd.to_datetime(df["date"], utc=True)
    df = df.sort_values(["symbol", "date"]).set_index(["date", "symbol"]).sort_index()
    return df


def load_prices_from_csv(
    price_dir: str,
    symbols: Iterable[str],
) -> pd.DataFrame:
    frames = []
    for sym in symbols:
        path = os.path.join(price_dir, f"{sym}.csv")
        if not os.path.exists(path):
            raise FileNotFoundError(f"Missing price CSV: {path}")
        df = pd.read_csv(path)
        req = {"date", "open", "high", "low", "close", "volume"}
        if not req.issubset(df.columns):
            raise ValueError(f"{path} must have columns {req}")
        df["date"] = pd.to_datetime(df["date"], utc=True)
        df["symbol"] = sym
        frames.append(df)
    out = pd.concat(frames, ignore_index=True).sort_values(["symbol", "date"]).set_index(["date", "symbol"]).sort_index()
    return out


# ------------------------
# Binance REST helpers
# ------------------------

BINANCE_BASES = [
    "https://api.binance.com",
    "https://api1.binance.com",
    "https://api2.binance.com",
    "https://api3.binance.com",
]

# Create a shared Session with retries/backoff
_session: Optional[requests.Session] = None

def _get_session() -> requests.Session:
    global _session
    if _session is None:
        s = requests.Session()
        retries = Retry(
            total=5,
            backoff_factor=0.5,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET"],
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retries, pool_connections=10, pool_maxsize=10)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        _session = s
    return _session


def _binance_klines_once(symbol: str, interval: str, start_ms: Optional[int] = None, end_ms: Optional[int] = None, limit: int = 1000) -> List[list]:
    session = _get_session()
    params = {"symbol": symbol, "interval": interval, "limit": limit}
    if start_ms is not None:
        params["startTime"] = start_ms
    if end_ms is not None:
        params["endTime"] = end_ms
    last_err: Optional[Exception] = None
    for base in BINANCE_BASES:
        url = f"{base}/api/v3/klines"
        try:
            # Separate connect/read timeouts
            r = session.get(url, params=params, timeout=(5, 30))
            r.raise_for_status()
            return r.json()
        except Exception as e:
            last_err = e
            # try next mirror after a short pause
            time.sleep(0.3)
            continue
    # If all mirrors failed, raise the last error
    if last_err:
        raise last_err
    return []


def fetch_klines_from_binance(symbol: str, interval: str, start: str, end: Optional[str] = None, chunk_hours: int = 0) -> pd.DataFrame:
    """
    Fetch historical klines from Binance public REST.
    - symbol: e.g., 'BTCUSDT'
    - interval: e.g., '1m', '5m', '1h', '1d'
    - start, end: ISO date like '2024-01-01' or '2024-01-01T00:00:00Z'
    Returns DataFrame with columns [date, symbol, open, high, low, close, volume]
    """
    start_ts = int(pd.Timestamp(start, tz='UTC').timestamp() * 1000)
    end_ts = int(pd.Timestamp(end, tz='UTC').timestamp() * 1000) if end else None

    all_rows: List[list] = []

    def _page_range(st_ms: int, ed_ms: Optional[int]):
        cursor = st_ms
        while True:
            rows = _binance_klines_once(symbol, interval, start_ms=cursor, end_ms=ed_ms, limit=1000)
            if not rows:
                break
            yield rows
            next_ms = int(rows[-1][6])  # closeTime of last bar
            if next_ms <= cursor:
                break
            cursor = next_ms + 1
            time.sleep(0.15)  # gentle throttle
            if ed_ms is not None and cursor > ed_ms:
                break

    if chunk_hours and end_ts is not None:
        step = chunk_hours * 60 * 60 * 1000
        st = start_ts
        while st <= end_ts:
            ed = min(end_ts, st + step - 1)
            for rows in _page_range(st, ed):
                all_rows.extend(rows)
            st = ed + 1
    else:
        for rows in _page_range(start_ts, end_ts):
            all_rows.extend(rows)

    if not all_rows:
        return pd.DataFrame(columns=["date","symbol","open","high","low","close","volume"])

    df = pd.DataFrame(all_rows, columns=[
        "openTime","open","high","low","close","volume","closeTime","qav","numTrades","takerBase","takerQuote","ignore"
    ])
    df["date"] = pd.to_datetime(df["openTime"], unit='ms', utc=True)
    df["symbol"] = symbol
    for c in ["open","high","low","close","volume"]:
        df[c] = pd.to_numeric(df[c], errors='coerce')
    out = df[["date","symbol","open","high","low","close","volume"]].sort_values("date").reset_index(drop=True)
    return out


def save_prices_to_sqlite(df: pd.DataFrame, db_path: str, table: str = "klines", interval: str = "1m") -> None:
    """
    Save prices DataFrame to a local SQLite DB with upsert on (date, symbol, interval).
    Schema: (date TEXT, symbol TEXT, interval TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, PRIMARY KEY(date, symbol, interval))
    """
    if df.empty:
        return
    df2 = df.copy()
    df2["interval"] = interval
    # Ensure ISO string for date (UTC)
    df2["date"] = pd.to_datetime(df2["date"], utc=True).dt.strftime('%Y-%m-%dT%H:%M:%SZ')

    with sqlite3.connect(db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {table} (
              date TEXT NOT NULL,
              symbol TEXT NOT NULL,
              interval TEXT NOT NULL,
              open REAL, high REAL, low REAL, close REAL, volume REAL,
              PRIMARY KEY(date, symbol, interval)
            )
            """
        )
        # Upsert rows
        rows = df2[["date","symbol","interval","open","high","low","close","volume"]].values.tolist()
        cur.executemany(
            f"""
            INSERT INTO {table}(date,symbol,interval,open,high,low,close,volume)
            VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(date, symbol, interval) DO UPDATE SET
              open=excluded.open,
              high=excluded.high,
              low=excluded.low,
              close=excluded.close,
              volume=excluded.volume
            """,
            rows,
        )
        conn.commit()
