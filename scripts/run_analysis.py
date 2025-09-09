#!/usr/bin/env python
from __future__ import annotations

import argparse
import os
import pandas as pd
import matplotlib.pyplot as plt

from src.factors import FactorParams, compute_factors
from src.alphanalysis import run_alphalens_reports


def parse_args():
    ap = argparse.ArgumentParser(description="Run factor computation and Alphalens/PyFolio analysis")
    ap.add_argument("--dataset", default="data/daily_dataset.parquet")
    ap.add_argument("--factor", default="composite")
    ap.add_argument("--forward-days", default="1,3,5")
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
    ap.add_argument("--out", default="output")
    return ap.parse_args()


def main():
    args = parse_args()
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

    out_dir = os.path.join(args.out, "alphalens")
    os.makedirs(out_dir, exist_ok=True)
    fwd = [int(x) for x in args.forward_days.split(",") if x]
    run_alphalens_reports(df_fac, out_dir=out_dir, factor_col=args.factor, forward_days=fwd)

    # Save the last rendered figure set, if any
    for i in plt.get_fignums():
        fig = plt.figure(i)
        fig.savefig(os.path.join(out_dir, f"figure_{i}.png"))
    print(f"Saved Alphalens figures to {out_dir}")


if __name__ == "__main__":
    main()
