from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional
import pandas as pd
import numpy as np

from .config import RuntimeConfig
from .influx_client import InfluxConnector
from .prices import load_prices_from_influx, load_prices_from_csv


@dataclass
class ETLParams:
    liq_threshold_usd: float = 50_000.0
    kline_source: str = "influx"  # or "csv"
    kline_measurement: str = "klines"
    kline_interval: str = "1d"
    csv_price_dir: str = "data/prices"


def _aggregate_force_orders(
    df: pd.DataFrame,
    cfg: RuntimeConfig,
) -> pd.DataFrame:
    if df.empty:
        return df
    # Expect tidy records: often include tags (symbol, side) and fields via _field/_value
    if "symbol" not in df.columns:
        if "symbol" in df.index.names:
            df = df.reset_index()
        else:
            raise ValueError("force_orders result missing 'symbol' tag/column")

    # Ensure timestamp column
    df = df.reset_index().rename(columns={"_time": "ts"})
    df["ts"] = pd.to_datetime(df["ts"], utc=True)

    # Identify side column
    side_col = None
    for cand in ["side", "order_side", "S", "direction"]:
        if cand in df.columns:
            side_col = cand
            break
    if side_col is None:
        raise ValueError("Missing liquidation side column (e.g., 'side') in force_orders")

    # If tidy with _field/_value, pivot to wide to derive notional robustly
    if {"_field", "_value"}.issubset(df.columns):
        wide = df.pivot_table(
            index=["ts", "symbol", side_col], columns="_field", values="_value", aggfunc="last"
        ).reset_index()
    else:
        wide = df.copy()

    # Derive amount_usd from available columns
    candidates = [
        "usd",
        "quoteQty",
        "quote_qty",
        "notional",
        "amount_usd",
    ]
    amount = None
    for c in candidates:
        if c in wide.columns:
            amount = pd.to_numeric(wide[c], errors="coerce")
            break
    if amount is None:
        # Try price * quantity combos
        price_col = None
        for c in ["avg_price", "price"]:
            if c in wide.columns:
                price_col = c
                break
        qty_col = None
        for c in ["quantity", "cum_qty", "last_qty", "qty"]:
            if c in wide.columns:
                qty_col = c
                break
        if price_col and qty_col:
            amount = pd.to_numeric(wide[price_col], errors="coerce") * pd.to_numeric(wide[qty_col], errors="coerce")
        else:
            raise ValueError("Unable to derive USD amount from force_orders (need usd/quoteQty/notional or price*quantity)")

    wide["amount_usd"] = amount
    wide = wide.dropna(subset=["amount_usd"])  # keep only records with notional

    # Map to long/short liquidation by side
    side = wide[side_col].astype(str).str.upper()
    is_long_liq = side.eq("SELL") if cfg.sell_is_long_liq else side.eq("BUY")
    is_short_liq = side.eq("BUY") if cfg.buy_is_short_liq else side.eq("SELL")
    wide["is_long_liq"] = is_long_liq
    wide["is_short_liq"] = is_short_liq

    # Daily aggregate per symbol; make short side negative so thresholds like -5000 work
    wide["date"] = wide["ts"].dt.floor("D")
    g = wide.groupby(["date", "symbol"])
    long_amt = g.apply(lambda x: x.loc[x["is_long_liq"], "amount_usd"].sum()).rename("long_liq_usd")
    short_amt = g.apply(lambda x: -x.loc[x["is_short_liq"], "amount_usd"].sum()).rename("short_liq_usd")
    long_cnt = g["is_long_liq"].sum().rename("long_liq_cnt")
    short_cnt = g["is_short_liq"].sum().rename("short_liq_cnt")
    agg = pd.concat([long_amt, short_amt, long_cnt, short_cnt], axis=1).fillna(0.0)
    agg["net_liq_usd"] = agg["long_liq_usd"] + agg["short_liq_usd"]
    agg["total_liq_cnt"] = agg["long_liq_cnt"] + agg["short_liq_cnt"]
    return agg


def build_daily_dataset(
    ic: Optional[InfluxConnector],
    start: str,
    stop: str,
    symbols: Iterable[str],
    etl: ETLParams,
    runtime: RuntimeConfig,
) -> pd.DataFrame:
    # Prices
    if etl.kline_source == "influx":
        if ic is None:
            raise ValueError("InfluxConnector required for kline_source='influx'")
        prices = load_prices_from_influx(ic, start=start, stop=stop, symbols=symbols, measurement=etl.kline_measurement, interval=etl.kline_interval)
    elif etl.kline_source == "csv":
        prices = load_prices_from_csv(etl.csv_price_dir, symbols=symbols)
    else:
        raise ValueError("kline_source must be 'influx' or 'csv'")

    if prices.empty:
        raise RuntimeError("No price data loaded; check source and parameters")

    # Forward-fill missing days per symbol if any, keep daily frequency
    prices = prices.sort_index()
    # Compute daily returns
    close = prices["close"].unstack("symbol")
    ret = close.pct_change().stack().rename("ret_1d")

    # Force orders
    if ic is None:
        raise ValueError("InfluxConnector required to fetch force orders")
    fo = ic.fetch_force_orders(start=start, stop=stop, symbols=symbols)
    agg = _aggregate_force_orders(fo, runtime)

    # Join
    base = prices.join(agg, how="left").fillna({"long_liq_usd": 0.0, "short_liq_usd": 0.0, "long_liq_cnt": 0, "short_liq_cnt": 0})
    base["net_liq_usd"] = base.get("net_liq_usd", base["long_liq_usd"] - base["short_liq_usd"]).fillna(0.0)
    base["total_liq_cnt"] = base.get("total_liq_cnt", base["long_liq_cnt"] + base["short_liq_cnt"]).fillna(0)
    base["ret_1d"] = ret

    # Market-wide liquidation counts per day
    mkt_cnt = base.reset_index().groupby("date")["total_liq_cnt"].sum().rename("mkt_liq_cnt")
    mkt_cnt_chg = mkt_cnt.pct_change().rename("mkt_liq_cnt_chg")
    base = base.join(mkt_cnt, on="date").join(mkt_cnt_chg, on="date")

    # BTC/ETH direction features to apply to small caps
    for big in ["BTCUSDT", "ETHUSDT"]:
        if big in close.columns:
            s = close[big].pct_change().rename(f"{big}_ret")
            base = base.join(s, on="date")

    # Threshold flags for Factor 1
    base["liq_long_big"] = (base["long_liq_usd"] >= etl.liq_threshold_usd).astype(int)
    base["liq_short_big"] = (base["short_liq_usd"] >= etl.liq_threshold_usd).astype(int)

    return base.sort_index()
