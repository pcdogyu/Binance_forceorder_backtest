from __future__ import annotations

from dataclasses import dataclass
import numpy as np
import pandas as pd


@dataclass
class FactorParams:
    # Factor 1: liquidation threshold signal
    liq_threshold_usd: float = 50_000.0  # fallback threshold for both sides
    long_liq_threshold_usd: float | None = None  # optional override for long side
    short_liq_threshold_usd: float | None = None  # optional override for short side
    liq_signal_contrarian: bool = True  # if True, go opposite to liquidation side

    # Factor 2: current bar return influence (e.g., fade big moves)
    kbar_ret_window: int = 1  # 1 day return
    kbar_contrarian: bool = True

    # Factor 3: market-wide liquidation count change
    mkt_cnt_lookback: int = 7

    # Factor 4: BTC/ETH direction guides small caps
    leader_symbols: tuple[str, ...] = ("BTCUSDT", "ETHUSDT")
    leader_weight: float = 0.3

    # Composite weights
    w_liq: float = 0.5
    w_kbar: float = 0.2
    w_mkt: float = 0.2
    w_leader: float = 0.1


def zscore(s: pd.Series, win: int = 20, minp: int = 10) -> pd.Series:
    minp = min(minp, win)
    return (s - s.rolling(win, min_periods=minp).mean()) / (s.rolling(win, min_periods=minp).std(ddof=0) + 1e-9)


def compute_factors(df: pd.DataFrame, params: FactorParams) -> pd.DataFrame:
    # Input df indexed by [date, symbol]
    out = df.copy()

    # Factor 1: liquidation threshold directional signal
    long_thr = params.long_liq_threshold_usd if params.long_liq_threshold_usd is not None else params.liq_threshold_usd
    short_thr = params.short_liq_threshold_usd if params.short_liq_threshold_usd is not None else params.liq_threshold_usd
    def _thr_sig(series: pd.Series, thr: float) -> pd.Series:
        if thr >= 0:
            return (series >= thr).astype(int)
        else:
            return (series <= thr).astype(int)

    long_sig = _thr_sig(out["long_liq_usd"], long_thr)
    short_sig = _thr_sig(out["short_liq_usd"], short_thr)
    # Direction: +1 long, -1 short
    dir_sig = long_sig - short_sig
    if params.liq_signal_contrarian:
        dir_sig = -dir_sig
    out["fac_liq_dir"] = dir_sig

    # Factor 2: bar return influence
    kret = out["ret_1d"].copy()
    if params.kbar_contrarian:
        kret = -kret
    out["fac_kbar"] = kret.fillna(0.0)

    # Factor 3: market-wide liquidation count change (z-scored)
    out["fac_mkt_cnt"] = zscore(out["mkt_liq_cnt_chg"].fillna(0.0), win=params.mkt_cnt_lookback)

    # Factor 4: leader symbols direction applied to non-leaders
    leader_signal = None
    for sym in params.leader_symbols:
        col = f"{sym}_ret"
        if col in out.columns:
            s = out[col]
            leader_signal = s if leader_signal is None else leader_signal.add(s, fill_value=0.0)
    if leader_signal is None:
        out["fac_leader"] = 0.0
    else:
        out = out.join(leader_signal.rename("leader_combined"))
        # Apply only to non-leader symbols
        idx = out.index
        syms = idx.get_level_values("symbol")
        is_leader = syms.isin(params.leader_symbols)
        tmp = out["leader_combined"].copy()
        tmp[is_leader] = 0.0
        out["fac_leader"] = tmp.fillna(0.0)
        out = out.drop(columns=["leader_combined"])

    # Composite score
    out["composite"] = (
        params.w_liq * out["fac_liq_dir"]
        + params.w_kbar * out["fac_kbar"]
        + params.w_mkt * out["fac_mkt_cnt"]
        + params.w_leader * out["fac_leader"]
    )
    return out
