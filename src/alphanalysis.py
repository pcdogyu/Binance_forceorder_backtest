from __future__ import annotations

import os
from typing import Iterable
import pandas as pd
import numpy as np

import alphalens as al


def prepare_alphalens_inputs(
    df: pd.DataFrame,
    factor_col: str = "composite",
    forward_days: Iterable[int] = (1, 3, 5),
):
    # df indexed by [date, symbol], must contain 'close'
    prices = df["close"].unstack("symbol")
    # Build forward returns
    fwd = {f"{d}D": prices.pct_change(periods=d).shift(-d) for d in forward_days}
    fwd_returns = pd.concat(fwd, axis=1)

    factor = df[factor_col].unstack("symbol")
    # Align
    common_index = prices.index.intersection(factor.index)
    factor = factor.loc[common_index]
    prices = prices.loc[common_index]
    fwd_returns = fwd_returns.loc[common_index]

    # Stack back to MultiIndex
    factor_s = factor.stack()
    prices_s = prices
    return factor_s, fwd_returns, prices_s


def run_alphalens_reports(
    df: pd.DataFrame,
    out_dir: str,
    factor_col: str = "composite",
    forward_days: Iterable[int] = (1, 3, 5),
    quantiles: int = 5,
):
    os.makedirs(out_dir, exist_ok=True)
    factor_s, fwd_returns, prices_wide = prepare_alphalens_inputs(df, factor_col=factor_col, forward_days=forward_days)
    factor_data = al.utils.get_clean_factor_and_forward_returns(
        factor=factor_s,
        prices=prices_wide,
        quantiles=quantiles,
        periods=[f"{d}D" for d in forward_days],
        max_loss=0.35,
    )

    # Generate basic tearsheets
    al.tears.create_returns_tear_sheet(factor_data, by_group=False)
    al.tears.create_information_tear_sheet(factor_data, by_group=False)
    al.tears.create_turnover_tear_sheet(factor_data)
    # Users can save figures manually from the rendering backend; or we can rely on matplotlib saving globally if needed.

    return factor_data

