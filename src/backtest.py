from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional, Tuple
import pandas as pd
import numpy as np
import matplotlib.pyplot as plt


@dataclass
class BTParams:
    long_threshold: float = 0.0  # go long if composite > this
    short_threshold: float = 0.0  # go short if composite < -this
    max_gross_leverage: float = 1.0  # sum of abs weights
    equal_weight: bool = True
    fees_bps: float = 5.0  # per trade (round-trip approx)
    slippage_bps: float = 0.0


def positions_from_signal(df: pd.DataFrame, p: BTParams) -> pd.DataFrame:
    # df indexed by [date, symbol], has 'composite'
    sig = df["composite"].unstack("symbol")
    long = (sig > p.long_threshold).astype(int)
    short = (sig < -p.short_threshold).astype(int)
    pos = long - short
    if p.equal_weight:
        weights = pos.div(pos.abs().sum(axis=1).replace(0, np.nan), axis=0).fillna(0.0) * p.max_gross_leverage
    else:
        # Proportional to signal magnitude
        weights = sig.div(sig.abs().sum(axis=1).replace(0, np.nan), axis=0).fillna(0.0) * p.max_gross_leverage
    return weights


def backtest_daily(df: pd.DataFrame, p: BTParams) -> tuple[pd.Series, pd.DataFrame]:
    close = df["close"].unstack("symbol")
    ret = close.pct_change().fillna(0.0)
    w = positions_from_signal(df, p)

    # One-day lag to simulate entering at next open/close
    w_lag = w.shift(1).fillna(0.0)
    port_ret = (w_lag * ret).sum(axis=1)

    # Transaction costs: when weights change
    turnover = w_lag.sub(w_lag.shift(1).fillna(0.0)).abs().sum(axis=1)
    costs = turnover * (p.fees_bps + p.slippage_bps) / 1e4
    port_ret_after = port_ret - costs

    return port_ret_after, w


def plot_trades_for_symbol(df: pd.DataFrame, weights: pd.DataFrame, symbol: str, out_path: Optional[str] = None):
    close = df["close"].unstack("symbol")[symbol]
    w = weights[symbol]
    fig, ax1 = plt.subplots(figsize=(12, 5))
    ax1.plot(close.index, close.values, label=f"{symbol} Close")
    # Mark trade direction changes
    pos = np.sign(w).fillna(0.0)
    changes = pos.ne(pos.shift(1).fillna(0.0))
    buy = (pos > 0) & changes
    sell = (pos < 0) & changes
    ax1.scatter(close.index[buy], close[buy], marker="^", color="g", label="Long")
    ax1.scatter(close.index[sell], close[sell], marker="v", color="r", label="Short")
    ax1.set_title(f"Trades for {symbol}")
    ax1.legend()
    plt.tight_layout()
    if out_path:
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        fig.savefig(out_path)
    return fig

