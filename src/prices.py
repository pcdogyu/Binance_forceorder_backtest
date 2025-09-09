from __future__ import annotations

from typing import Iterable, Optional, Tuple
import os
import pandas as pd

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

