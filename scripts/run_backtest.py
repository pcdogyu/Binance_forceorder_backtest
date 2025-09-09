#!/usr/bin/env python
from __future__ import annotations

import argparse
import os
import pandas as pd
import matplotlib.pyplot as plt

from src.factors import FactorParams, compute_factors
from src.backtest import BTParams, backtest_daily, plot_trades_for_symbol
import empyrical as emp


def parse_args():
    ap = argparse.ArgumentParser(description="Run simple daily backtest from factors and export plots")
    ap.add_argument("--dataset", default="data/daily_dataset.parquet")
    ap.add_argument("--liq-threshold", type=float, default=50_000.0)
    ap.add_argument("--long-liq-threshold", type=float, default=None)
    ap.add_argument("--short-liq-threshold", type=float, default=None)
    ap.add_argument("--liq-contrarian", action="store_true", help="Go opposite to liquidation direction")
    ap.add_argument("--kbar-contrarian", action="store_true", help="Fade current bar return")
    ap.add_argument("--mkt-lookback", type=int, default=7)
    ap.add_argument("--leader-weight", type=float, default=0.3)
    ap.add_argument("--w-liq", type=float, default=0.5)
    ap.add_argument("--w-kbar", type=float, default=0.2)
    ap.add_argument("--w-mkt", type=float, default=0.2)
    ap.add_argument("--w-leader", type=float, default=0.1)
    ap.add_argument("--fees-bps", type=float, default=5.0)
    ap.add_argument("--out", default="output")
    ap.add_argument("--plot-symbol", default="BTCUSDT")
    return ap.parse_args()


def main():
    args = parse_args()
    # Auto output directory naming: output_<coinpair>_YYYYMMDD_HHMM
    if args.out.lower() == "auto":
        from datetime import datetime
        try:
            # Peek dataset to infer first symbol
            df_tmp = pd.read_parquet(args.dataset, columns=["symbol"]) if False else None
        except Exception:
            df_tmp = None
        coin = None
        if df_tmp is not None and "symbol" in df_tmp.columns and len(df_tmp):
            coin = df_tmp["symbol"].iloc[0]
        if coin is None:
            coin = args.plot_symbol or "multi"
        ts = datetime.now().strftime('%Y%m%d_%H%M')
        args.out = f"output_{coin}_{ts}"

    df = pd.read_parquet(args.dataset)
    df["date"] = pd.to_datetime(df["date"], utc=True)
    df = df.set_index(["date", "symbol"]).sort_index()

    fp = FactorParams(
        liq_threshold_usd=args.liq_threshold,
        long_liq_threshold_usd=args.long_liq_threshold,
        short_liq_threshold_usd=args.short_liq_threshold,
        liq_signal_contrarian=args.liq_contrarian,
        kbar_contrarian=args.kbar_contrarian,
        mkt_cnt_lookback=args.mkt_lookback,
        leader_weight=args.leader_weight,
        w_liq=args.w_liq,
        w_kbar=args.w_kbar,
        w_mkt=args.w_mkt,
        w_leader=args.w_leader,
    )
    df_fac = compute_factors(df, fp)

    bt = BTParams(fees_bps=args.fees_bps)
    port_ret, weights = backtest_daily(df_fac, bt)

    # Metrics
    pos = port_ret[port_ret > 0]
    neg = port_ret[port_ret < 0]
    sum_pos = pos.sum()
    sum_neg = neg.sum()
    avg_win = pos.mean() if len(pos) else 0.0
    avg_loss = neg.mean() if len(neg) else 0.0
    profit_factor = (sum_pos / abs(sum_neg)) if sum_neg != 0 else float('inf')
    payoff_ratio = (avg_win / abs(avg_loss)) if avg_loss != 0 else float('inf')

    stats = {
        "cum_return": (1 + port_ret).prod() - 1,
        "annual_return": emp.annual_return(port_ret),
        "sharpe": emp.sharpe_ratio(port_ret),
        "max_drawdown": emp.max_drawdown(port_ret),
        "win_rate": (port_ret > 0).sum() / max(1, port_ret.ne(0).sum()),
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "profit_factor": profit_factor,
        "payoff_ratio": payoff_ratio,
    }
    os.makedirs(args.out, exist_ok=True)
    pd.Series(stats).to_json(os.path.join(args.out, "bt_stats.json"), indent=2)
    print("Backtest stats:")
    print(pd.Series(stats))

    # Plot buy/sell points for a symbol
    fig_path = os.path.join(args.out, f"trades_{args.plot_symbol}.png")
    plot_trades_for_symbol(df_fac, weights, args.plot_symbol, fig_path)
    plt.close('all')
    print(f"Saved trade plot: {fig_path}")


if __name__ == "__main__":
    main()
