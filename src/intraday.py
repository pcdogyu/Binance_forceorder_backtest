from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional, Tuple
import pandas as pd
import numpy as np

from .influx_client import InfluxConnector


def _derive_amount_usd(df: pd.DataFrame) -> pd.Series:
    # Prefer direct notional columns; else price * quantity
    for c in ["usd", "quoteQty", "quote_qty", "notional", "amount_usd"]:
        if c in df.columns:
            return pd.to_numeric(df[c], errors="coerce")
    price_col = None
    for c in ["avg_price", "price"]:
        if c in df.columns:
            price_col = c
            break
    qty_col = None
    for c in ["quantity", "cum_qty", "last_qty", "qty"]:
        if c in df.columns:
            qty_col = c
            break
    if price_col and qty_col:
        return pd.to_numeric(df[price_col], errors="coerce") * pd.to_numeric(df[qty_col], errors="coerce")
    raise ValueError("Unable to derive USD notional from order flow (need usd/quoteQty/notional or price*quantity)")


def build_minute_orderflow(
    ic: InfluxConnector,
    start: str,
    stop: str,
    symbols: Iterable[str],
    measurement: str = "force_orders",
) -> pd.DataFrame:
    """
    Build 1-minute aggregated order-flow dataset:
      - net_flow_usd: BUY notional minus SELL notional per minute per symbol
      - close: last price proxy in minute (avg_price or price)
    Returns DataFrame indexed by [ts, symbol] with columns [close, net_flow_usd]
    """
    raw = ic.fetch_force_orders(start=start, stop=stop, measurement=measurement, symbols=symbols)
    if raw.empty:
        return pd.DataFrame()
    df = raw.reset_index().rename(columns={"_time": "ts"})
    df["ts"] = pd.to_datetime(df["ts"], utc=True)

    # Pivot tidy _field/_value if present
    if {"_field", "_value"}.issubset(df.columns):
        df = df.pivot_table(index=["ts", "symbol", "side"], columns="_field", values="_value", aggfunc="last").reset_index()

    # Amount in USD and side sign: BUY +1, SELL -1
    amt = _derive_amount_usd(df)
    side = df.get("side")
    if side is None:
        raise ValueError("Order flow missing 'side' column")
    side_u = side.astype(str).str.upper()
    sign = side_u.map({"BUY": 1.0, "SELL": -1.0}).fillna(0.0)
    df["signed_usd"] = pd.to_numeric(amt, errors="coerce") * sign

    # Price proxy
    price = df.get("avg_price")
    if price is None:
        price = df.get("price")
    df["price"] = pd.to_numeric(price, errors="coerce")

    # Minute bucket
    df["minute"] = df["ts"].dt.floor("T")

    g = df.groupby(["minute", "symbol"], as_index=False)
    agg = g.agg({"signed_usd": "sum", "price": "last"}).rename(columns={"signed_usd": "net_flow_usd", "price": "close"})
    agg = agg.set_index(["minute", "symbol"]).sort_index()

    # Forward-fill close to compute returns if minutes missing prints
    close = agg["close"].unstack("symbol").sort_index().ffill()
    ret = close.pct_change().stack().rename("ret_1m")
    out = agg.join(ret, how="left")
    out.index = out.index.set_names(["ts", "symbol"])  # rename index level
    return out


def run_minute_backtest(
    df: pd.DataFrame,
    threshold_usd: float = 5000.0,
    fees_bps: float = 1.0,
    hold_minutes: int = 1,
    contrarian: bool = False,
) -> tuple[pd.Series, pd.DataFrame]:
    """
    Simple intraday one-period horizon backtest:
      - Signal: net_flow_usd > thr => +1, < -thr => -1, else 0
      - Position applies next minute (lag 1). Equal-weight across active signals.
    Returns (portfolio_return_series, weights_wide)
    """
    sig = (df["net_flow_usd"].unstack("symbol").fillna(0.0))
    if contrarian:
        # net_flow > thr -> SHORT, net_flow < -thr -> LONG
        long = (sig < -threshold_usd).astype(int)
        short = (sig > threshold_usd).astype(int)
    else:
        long = (sig > threshold_usd).astype(int)
        short = (sig < -threshold_usd).astype(int)
    raw_sig = (long - short).astype(int)

    # Build per-symbol positions with holding window
    idx = raw_sig.index
    cols = list(raw_sig.columns)
    pos = pd.DataFrame(0, index=idx, columns=cols, dtype=float)
    if hold_minutes < 1:
        hold_minutes = 1
    # For each symbol, implement TTL holding logic
    for c in cols:
        ttl = 0
        p = 0
        for i, t in enumerate(idx):
            s = raw_sig.at[t, c]
            if s != 0:
                p = int(s)
                ttl = hold_minutes
            else:
                if ttl > 0:
                    ttl -= 1
                else:
                    p = 0
            pos.iat[i, pos.columns.get_loc(c)] = p

    # Equal-weight across active positions per minute
    weights = pos.div(pos.abs().sum(axis=1).replace(0, np.nan), axis=0).fillna(0.0)

    ret = df["ret_1m"].unstack("symbol").fillna(0.0)
    w_lag = weights.shift(1).fillna(0.0)
    port_ret = (w_lag * ret).sum(axis=1)

    # Transaction costs: weight changes minute-to-minute
    turnover = w_lag.sub(w_lag.shift(1).fillna(0.0)).abs().sum(axis=1)
    costs = turnover * fees_bps / 1e4
    port_ret_after = port_ret - costs
    return port_ret_after, weights
