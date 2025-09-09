#!/usr/bin/env python
from __future__ import annotations

import argparse
import os
import pandas as pd
import matplotlib.pyplot as plt
import empyrical as emp

from src.config import InfluxConfig
from src.influx_client import InfluxConnector
from src.intraday import build_minute_orderflow, run_minute_backtest


def parse_args():
    ap = argparse.ArgumentParser(description="Run 1-minute net-orderflow backtest (one-period horizon)")
    ap.add_argument("--start", default="-2d", help="Flux start (e.g., -2d or 2025-01-01)")
    ap.add_argument("--end", default="now()", help="Flux stop (e.g., now() or 2025-01-02)")
    ap.add_argument("--symbols", default="BTCUSDT", help="Comma-separated symbols")
    ap.add_argument("--measurement", default="force_orders")
    ap.add_argument("--threshold", type=float, default=5000.0, help="USD threshold for net flow")
    ap.add_argument("--hold-min", type=int, default=1, help="Holding window in minutes (e.g., 60 for 1 hour)")
    ap.add_argument("--fees-bps", type=float, default=1.0)
    ap.add_argument("--out", default="output_intraday")
    ap.add_argument("--plot-symbol", default="BTCUSDT")
    ap.add_argument("--hold-grid", default=None, help="Comma list of hold minutes, e.g. 5,10,15,20,25,30,45,60")
    ap.add_argument("--threshold-grid", default=None, help="Comma list of thresholds (USD), e.g. 3000,5000,8000,10000")
    ap.add_argument("--metric", default="cum_return", choices=["cum_return", "sharpe", "max_drawdown", "win_rate"], help="Metric to plot on heatmap when both grids are provided")
    ap.add_argument("--contrarian", action="store_true", help=">thr short, <-thr long")
    return ap.parse_args()


def main():
    args = parse_args()
    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    # Auto output directory naming: output_<coinpair>_YYYYMMDD_HHMM
    if args.out.lower() == "auto":
        from datetime import datetime
        ts = datetime.now().strftime('%Y%m%d_%H%M')
        coin = symbols[0] if symbols else 'multi'
        args.out = f"output_{coin}_{ts}"
    ic = InfluxConnector(InfluxConfig())

    df = build_minute_orderflow(ic, start=args.start, stop=args.end, symbols=symbols, measurement=args.measurement)
    if df.empty:
        raise SystemExit("No intraday orderflow data in range")

    os.makedirs(args.out, exist_ok=True)
    if args.hold_grid and args.threshold_grid:
        holds = [int(x) for x in args.hold_grid.split(',') if x.strip()]
        thrs = [float(x) for x in args.threshold_grid.split(',') if x.strip()]
        records = []
        for thr in thrs:
            for hm in holds:
                port_ret, _ = run_minute_backtest(df, threshold_usd=thr, fees_bps=args.fees_bps, hold_minutes=hm, contrarian=args.contrarian)
                rec = {
                    "threshold": thr,
                    "hold_min": hm,
                    "cum_return": float((1 + port_ret).prod() - 1),
                    "sharpe": float(emp.sharpe_ratio(port_ret)),
                    "max_drawdown": float(emp.max_drawdown(port_ret)),
                    "win_rate": float((port_ret > 0).sum() / max(1, port_ret.ne(0).sum())),
                }
                records.append(rec)
        grid_df = pd.DataFrame(records)
        grid_df.to_csv(os.path.join(args.out, 'bt_stats_intraday_heatmap_raw.csv'), index=False)
        grid_df.to_json(os.path.join(args.out, 'bt_stats_intraday_heatmap_raw.json'), orient='records', indent=2)

        # Pivot to matrix and plot heatmap with matplotlib
        mat = grid_df.pivot(index='threshold', columns='hold_min', values=args.metric).sort_index().sort_index(axis=1)
        import numpy as np
        import matplotlib.pyplot as plt
        fig, ax = plt.subplots(figsize=(10, 6))
        im = ax.imshow(mat.values, aspect='auto', origin='lower', cmap='RdYlGn')
        ax.set_xticks(range(len(mat.columns)))
        ax.set_xticklabels(mat.columns)
        ax.set_yticks(range(len(mat.index)))
        ax.set_yticklabels(mat.index)
        ax.set_xlabel('hold_min')
        ax.set_ylabel('threshold_usd')
        ax.set_title(f'Heatmap: {args.metric}')
        cbar = fig.colorbar(im, ax=ax)
        cbar.ax.set_ylabel(args.metric)
        fig.tight_layout()
        fig.savefig(os.path.join(args.out, f'heatmap_{args.metric}.png'))
        plt.close(fig)
        # Also save the pivot matrix
        mat.to_csv(os.path.join(args.out, f'heatmap_{args.metric}.csv'))
        print('Saved heatmap and grid metrics to', args.out)
    elif args.hold_grid:
        grid = [int(x) for x in args.hold_grid.split(',') if x.strip()]
        rows = []
        for hm in grid:
            port_ret, _ = run_minute_backtest(df, threshold_usd=args.threshold, fees_bps=args.fees_bps, hold_minutes=hm, contrarian=args.contrarian)
            s = {
                "hold_min": hm,
                "cum_return": float((1 + port_ret).prod() - 1),
                "sharpe": float(emp.sharpe_ratio(port_ret)),
                "max_drawdown": float(emp.max_drawdown(port_ret)),
                "win_rate": float((port_ret > 0).sum() / max(1, port_ret.ne(0).sum())),
                "avg_win": float(port_ret[port_ret > 0].mean() if (port_ret > 0).any() else 0.0),
                "avg_loss": float(port_ret[port_ret < 0].mean() if (port_ret < 0).any() else 0.0),
            }
            rows.append(s)
        df_stats = pd.DataFrame(rows).sort_values('hold_min')
        df_stats.to_json(os.path.join(args.out, 'bt_stats_intraday_grid.json'), orient='records', indent=2)
        df_stats.to_csv(os.path.join(args.out, 'bt_stats_intraday_grid.csv'), index=False)
        print('Intraday backtest (grid) summary:')
        print(df_stats[['hold_min','cum_return']])
    else:
        port_ret, weights = run_minute_backtest(df, threshold_usd=args.threshold, fees_bps=args.fees_bps, hold_minutes=args.hold_min, contrarian=args.contrarian)
        stats = {
            "cum_return": float((1 + port_ret).prod() - 1),
            "sharpe": float(emp.sharpe_ratio(port_ret)),
            "max_drawdown": float(emp.max_drawdown(port_ret)),
            "win_rate": float((port_ret > 0).sum() / max(1, port_ret.ne(0).sum())),
            "avg_win": float(port_ret[port_ret > 0].mean() if (port_ret > 0).any() else 0.0),
            "avg_loss": float(port_ret[port_ret < 0].mean() if (port_ret < 0).any() else 0.0),
        }
        pd.Series(stats).to_json(os.path.join(args.out, "bt_stats_intraday.json"), indent=2)

    # Optional plot for a symbol: net flow and close
    try:
        sym = args.plot_symbol
        sub = df.xs(sym, level="symbol").copy()
        fig, ax1 = plt.subplots(figsize=(12,5))
        ax1.plot(sub.index, sub["close"], color="b", label=f"{sym} close")
        ax2 = ax1.twinx()
        ax2.bar(sub.index, sub["net_flow_usd"], color="orange", alpha=0.3, label="net_flow_usd")
        ax1.set_title(f"{sym} close & net orderflow (1m)")
        ax1.legend(loc="upper left")
        ax2.legend(loc="upper right")
        fig.tight_layout()
        fig.savefig(os.path.join(args.out, f"intraday_{sym}.png"))
        plt.close(fig)
    except Exception:
        pass

    if not args.hold_grid:
        print("Intraday backtest stats:")
        print(pd.Series(stats))
    print(f"Saved outputs to {args.out}")


if __name__ == "__main__":
    main()
