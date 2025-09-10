#!/usr/bin/env python
from __future__ import annotations

import argparse
import os
import pandas as pd
import matplotlib.pyplot as plt
import empyrical as emp
import warnings
import re
try:
    from influxdb_client.client.warnings import MissingPivotFunction
    warnings.simplefilter("ignore", MissingPivotFunction)
except Exception:
    pass
try:
    from urllib3.exceptions import NotOpenSSLWarning
    warnings.simplefilter("ignore", NotOpenSSLWarning)
except Exception:
    pass

from src.config import InfluxConfig
from src.influx_client import InfluxConnector
from src.intraday import build_minute_orderflow, run_minute_backtest, plot_trades_intraday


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
    ap.add_argument("--plot-trades", action="store_true", help="[Deprecated] Use --plot-kind trades/both/none/intraday")
    ap.add_argument("--plot-kind", choices=["both","trades","intraday","none"], default="both", help="Which figure(s) to save in single-run mode")
    ap.add_argument("--hold-grid", default=None, help="Comma list of hold minutes, e.g. 5,10,15,20,25,30,45,60")
    ap.add_argument("--threshold-grid", default=None, help="Comma list of thresholds (USD), e.g. 3000,5000,8000,10000")
    ap.add_argument("--metric", default="cum_return", choices=["cum_return", "sharpe", "max_drawdown", "win_rate"], help="Metric to plot on heatmap when both grids are provided")
    ap.add_argument("--color-scheme", default="diverging", choices=["diverging", "retsharpe"], help="diverging: standard colormap; retsharpe: positive return green→blue by Sharpe, negative return red→purple by Sharpe")
    ap.add_argument("--center-zero", action="store_true", help="Center heatmap colormap at 0 (neg=red, pos=green)")
    ap.add_argument("--symmetric-zero", action="store_true", help="When centering at 0, force symmetric range [-max, +max]")
    ap.add_argument("--fig-w", type=float, default=10.0, help="Heatmap figure width in inches")
    ap.add_argument("--fig-h", type=float, default=6.0, help="Heatmap figure height in inches")
    ap.add_argument("--xtick-step", type=int, default=0, help="Show every Nth x tick (0=auto)")
    ap.add_argument("--min-active-minutes", type=int, default=1, help="Filter out combos with less than N active minutes before plotting")
    ap.add_argument("--contrarian", action="store_true", help=">thr short, <-thr long")
    ap.add_argument("--progress", action="store_true", help="Print per-combination progress and save partial results")
    # Filters/factors
    ap.add_argument("--use-factor2", action="store_true", help="Enable 1m return magnitude filter")
    ap.add_argument("--ret-threshold", type=float, default=0.008, help="Abs 1m return threshold (e.g., 0.008 = 0.8%)")
    ap.add_argument("--ret-direction", choices=["abs","up","down"], default="abs", help="Direction for 1m return filter: abs/up/down")
    ap.add_argument("--use-factor3", action="store_true", help="Enable market-wide liq count sudden drop filter")
    ap.add_argument("--mkt-drop", type=float, default=0.3, help="Market liq count drop threshold (fraction)")
    ap.add_argument("--use-factor4", action="store_true", help="Enable leader alignment filter (BTC/ETH)")
    ap.add_argument("--only-long", action="store_true", help="Only allow long entries (suppress shorts)")
    ap.add_argument("--only-short", action="store_true", help="Only allow short entries (suppress longs)")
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
        def _parse_list(txt: str, cast):
            # Accept separators: English/Chinese comma, semicolon, whitespace
            parts = re.split(r"[\s,;，、]+", txt.strip())
            out = []
            for p in parts:
                if not p:
                    continue
                try:
                    out.append(cast(p))
                except Exception:
                    # ignore tokens that cannot be cast
                    pass
            # de-duplicate while preserving order
            return list(dict.fromkeys(out))

        holds = _parse_list(args.hold_grid, int)
        thrs = _parse_list(args.threshold_grid, float)
        records = []
        total = len(holds) * len(thrs)
        done = 0
        for thr in thrs:
            for hm in holds:
                port_ret, weights = run_minute_backtest(
                    df,
                    threshold_usd=thr,
                    fees_bps=args.fees_bps,
                    hold_minutes=hm,
                    contrarian=args.contrarian,
                    use_factor2=args.use_factor2,
                    ret_abs_threshold=args.ret_threshold,
                    ret_direction=args.ret_direction,
                    use_factor3=args.use_factor3,
                    mkt_drop_threshold=args.mkt_drop,
                    use_factor4=args.use_factor4,
                )
                active_minutes = int((weights.abs().sum(axis=1) > 0).sum())
                rec = {
                    "threshold": thr,
                    "hold_min": hm,
                    "cum_return": float((1 + port_ret).prod() - 1),
                    "sharpe": float(emp.sharpe_ratio(port_ret)),
                    "max_drawdown": float(emp.max_drawdown(port_ret)),
                    "win_rate": float((port_ret > 0).sum() / max(1, port_ret.ne(0).sum())),
                    "active_minutes": active_minutes,
                }
                records.append(rec)
                done += 1
                if args.progress:
                    print(f"[{done}/{total}] thr={thr}, hold_min={hm}, active={active_minutes}, cum_return={rec['cum_return']:.4f}, sharpe={rec['sharpe']:.3f}")
                    # Save partial results to CSV for monitoring
                    pd.DataFrame(records).to_csv(os.path.join(args.out, 'bt_stats_intraday_heatmap_raw.csv'), index=False)
        grid_df = pd.DataFrame(records)
        # Deduplicate any accidental repeated (threshold, hold_min)
        grid_df = grid_df.drop_duplicates(subset=["threshold", "hold_min"], keep="last")
        grid_df.to_csv(os.path.join(args.out, 'bt_stats_intraday_heatmap_raw.csv'), index=False)
        grid_df.to_json(os.path.join(args.out, 'bt_stats_intraday_heatmap_raw.json'), orient='records', indent=2)

        # Pivot to matrix and plot heatmap with matplotlib
        # Use pivot_table to tolerate accidental duplicates
        plot_df = grid_df[grid_df.get('active_minutes', 0) >= args.min_active_minutes].copy()
        if plot_df.empty:
            print('No combinations with sufficient active minutes to plot. Raw grid saved to', args.out)
            return
        plot_df.to_csv(os.path.join(args.out, 'bt_stats_intraday_heatmap_filtered.csv'), index=False)
        mat = plot_df.pivot_table(index='threshold', columns='hold_min', values=args.metric, aggfunc='mean')
        mat = mat.sort_index().sort_index(axis=1)
        import numpy as np
        import matplotlib.pyplot as plt
        from matplotlib.colors import TwoSlopeNorm, Normalize, LinearSegmentedColormap
        fig, ax = plt.subplots(figsize=(args.fig_w, args.fig_h))
        data = np.array(mat.values, dtype=float)
        if args.color_scheme == 'retsharpe' and args.metric == 'sharpe':
            # Build hybrid value in [-1,1] where sign comes from cumulative return and magnitude from Sharpe
            ret_mat = plot_df.pivot_table(index='threshold', columns='hold_min', values='cum_return', aggfunc='mean')
            ret_mat = ret_mat.reindex(index=mat.index, columns=mat.columns)
            sharpe = data
            ret_vals = ret_mat.values.astype(float)
            pos_mask = np.isfinite(ret_vals) & (ret_vals >= 0)
            neg_mask = np.isfinite(ret_vals) & (ret_vals < 0)
            pos_max = float(np.nanmax(sharpe[pos_mask])) if np.any(pos_mask) else 0.0
            neg_min = float(np.nanmin(sharpe[neg_mask])) if np.any(neg_mask) else 0.0
            score = np.zeros_like(sharpe, dtype=float)
            if pos_max > 0:
                score[pos_mask] = np.clip(sharpe[pos_mask] / pos_max, 0.0, 1.0)
            if neg_min < 0:
                score[neg_mask] = -np.clip((-sharpe[neg_mask]) / abs(neg_min), 0.0, 1.0)

            # Construct custom colormap: negative (red→purple), positive (green→blue)
            neg_cmap = LinearSegmentedColormap.from_list('neg', ['#e74c3c', '#6a0dad'])
            pos_cmap = LinearSegmentedColormap.from_list('pos', ['#2ecc71', '#1f77b4'])
            neg_colors = neg_cmap(np.linspace(0, 1, 128))
            pos_colors = pos_cmap(np.linspace(0, 1, 128))
            hybrid = LinearSegmentedColormap.from_list('hybrid', np.vstack([neg_colors, pos_colors]))
            im = ax.imshow(score, aspect='auto', origin='lower', cmap=hybrid, vmin=-1, vmax=1)
        elif args.center_zero:
            # Robust center-at-zero handling: if data are all >=0 or <=0, anchor the missing side at 0
            vmin = float(np.nanmin(data)) if np.isfinite(data).any() else -1.0
            vmax = float(np.nanmax(data)) if np.isfinite(data).any() else 1.0
            if not np.isfinite(vmin):
                vmin = -1.0
            if not np.isfinite(vmax):
                vmax = 1.0
            if args.symmetric_zero:
                bound = max(abs(vmin), abs(vmax))
                vmin, vmax = -bound, bound
            if vmin == vmax:
                # Degenerate case: single value; ensure a tiny span around zero
                vmin = min(vmin, 0.0)
                vmax = max(vmax, 0.0)
                if vmin == vmax:
                    vmin -= 1e-9
                    vmax += 1e-9
                im = ax.imshow(data, aspect='auto', origin='lower', cmap='RdYlGn', vmin=vmin, vmax=vmax)
            elif vmin < 0.0 < vmax:
                norm = TwoSlopeNorm(vmin=vmin, vcenter=0.0, vmax=vmax)
                im = ax.imshow(data, aspect='auto', origin='lower', cmap='RdYlGn', norm=norm)
            else:
                # All non-negative or all non-positive
                if vmin >= 0:
                    vmin = 0.0
                if vmax <= 0:
                    vmax = 0.0
                if vmin == vmax:
                    vmin -= 1e-9
                    vmax += 1e-9
                im = ax.imshow(data, aspect='auto', origin='lower', cmap='RdYlGn', vmin=vmin, vmax=vmax)
        else:
            im = ax.imshow(data, aspect='auto', origin='lower', cmap='RdYlGn')
        # X ticks (hold_min) with optional thinning and rotation
        x_all = list(mat.columns)
        step = args.xtick_step if args.xtick_step and args.xtick_step > 0 else max(1, int(len(x_all) / 20))
        xticks = list(range(0, len(x_all), step))
        ax.set_xticks(xticks)
        ax.set_xticklabels([x_all[i] for i in xticks], rotation=45, ha='right')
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
        grid = _parse_list(args.hold_grid, int)
        rows = []
        total = len(grid)
        for i, hm in enumerate(grid, 1):
            port_ret, _ = run_minute_backtest(
                df,
                threshold_usd=args.threshold,
                fees_bps=args.fees_bps,
                hold_minutes=hm,
                contrarian=args.contrarian,
                use_factor2=args.use_factor2,
                ret_abs_threshold=args.ret_threshold,
                ret_direction=args.ret_direction,
                use_factor3=args.use_factor3,
                mkt_drop_threshold=args.mkt_drop,
                use_factor4=args.use_factor4,
                only_long=args.only_long,
                only_short=args.only_short,
            )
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
            if args.progress:
                print(f"[{i}/{total}] hold_min={hm}, cum_return={s['cum_return']:.4f}, sharpe={s['sharpe']:.3f}")
                pd.DataFrame(rows).to_csv(os.path.join(args.out, 'bt_stats_intraday_grid.csv'), index=False)
        df_stats = pd.DataFrame(rows).sort_values('hold_min')
        df_stats.to_json(os.path.join(args.out, 'bt_stats_intraday_grid.json'), orient='records', indent=2)
        df_stats.to_csv(os.path.join(args.out, 'bt_stats_intraday_grid.csv'), index=False)
        print('Intraday backtest (grid) summary:')
        print(df_stats[['hold_min','cum_return']])
    else:
        port_ret, weights = run_minute_backtest(
            df,
            threshold_usd=args.threshold,
            fees_bps=args.fees_bps,
            hold_minutes=args.hold_min,
            contrarian=args.contrarian,
            use_factor2=args.use_factor2,
            ret_abs_threshold=args.ret_threshold,
            ret_direction=args.ret_direction,
            use_factor3=args.use_factor3,
            mkt_drop_threshold=args.mkt_drop,
            use_factor4=args.use_factor4,
            only_long=args.only_long,
            only_short=args.only_short,
        )
        weights_var = weights
        stats = {
            "cum_return": float((1 + port_ret).prod() - 1),
            "sharpe": float(emp.sharpe_ratio(port_ret)),
            "max_drawdown": float(emp.max_drawdown(port_ret)),
            "win_rate": float((port_ret > 0).sum() / max(1, port_ret.ne(0).sum())),
            "avg_win": float(port_ret[port_ret > 0].mean() if (port_ret > 0).any() else 0.0),
            "avg_loss": float(port_ret[port_ret < 0].mean() if (port_ret < 0).any() else 0.0),
        }
        pd.Series(stats).to_json(os.path.join(args.out, "bt_stats_intraday.json"), indent=2)

    # Optional plot for a symbol: net flow and close (and trades)
    try:
        # Use non-interactive backend and import pyplot locally to avoid backend conflicts
        import matplotlib as _mpl
        _mpl.use('Agg', force=True)
        import matplotlib.pyplot as plt  # re-import locally

        sym = args.plot_symbol
        # Fallback if requested symbol不存在
        try:
            sub = df.xs(sym, level="symbol").copy()
        except Exception:
            syms = df.index.get_level_values("symbol").unique().tolist()
            if not syms:
                raise RuntimeError("No symbols found in dataframe for plotting")
            sym = syms[0]
            sub = df.xs(sym, level="symbol").copy()

        # Determine plot kind (back-compat: --plot-trades implies both if plot_kind not set)
        plot_kind = args.plot_kind
        if args.plot_trades and plot_kind == 'both':
            plot_kind = 'both'

        intraday_path = None
        trades_path = None

        if plot_kind in ('both','intraday'):
            fig, ax1 = plt.subplots(figsize=(12,5))
            ax1.plot(sub.index, sub["close"], color="b", label=f"{sym} close")
            ax2 = ax1.twinx()
            ax2.bar(sub.index, sub["net_flow_usd"], color="orange", alpha=0.3, label="net_flow_usd")
            ax1.set_title(f"{sym} close & net orderflow (1m)")
            ax1.legend(loc="upper left")
            ax2.legend(loc="upper right")
            fig.tight_layout()
            intraday_path = os.path.join(args.out, f"intraday_{sym}.png")
            fig.savefig(intraday_path)
            plt.close(fig)

        if plot_kind in ('both','trades') and 'weights_var' in locals() and weights_var is not None:
            trades_path = os.path.join(args.out, f"trades_{sym}.png")
            plot_trades_intraday(df, weights_var, sym, trades_path)
            plt.close('all')
        # Print the saved paths for visibility
        if intraday_path:
            print(f"Saved intraday plot: {intraday_path}")
        if trades_path:
            print(f"Saved trades plot: {trades_path}")
    except Exception as e:
        print(f"Plotting failed: {e}")

    if not args.hold_grid:
        print("Intraday backtest stats:")
        print(pd.Series(stats))
    print(f"Saved outputs to {args.out}")


if __name__ == "__main__":
    main()
