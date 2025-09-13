#!/usr/bin/env python
from __future__ import annotations

import argparse
import os
import pandas as pd
import numpy as np
import subprocess
import matplotlib.pyplot as plt
from matplotlib.colors import TwoSlopeNorm


def parse_args():
    ap = argparse.ArgumentParser(description="Summarize intraday grid/heatmap results")
    ap.add_argument("--input", required=True, help="Directory containing bt_stats_intraday_heatmap_raw.csv or path to the CSV itself")
    ap.add_argument("--topk", type=int, default=10, help="Top K rows to show for each ranking")
    ap.add_argument("--out", default=None, help="Output directory (defaults to input dir)")
    # Filters & stability
    ap.add_argument("--min-active-minutes", type=int, default=0, help="Drop rows with active_minutes < N if column exists")
    ap.add_argument("--stable", action="store_true", help="Compute neighbor-smoothed sharpe and rank by it")
    ap.add_argument("--neighbor-hold", type=int, default=15, help="Hold_min neighborhood half-width (e.g., +/-15 minutes)")
    ap.add_argument("--neighbor-thr-pct", type=float, default=0.10, help="Threshold neighborhood relative width (e.g., 0.10 = +/-10%%)")
    # Optional: rerun best
    ap.add_argument("--run-best", action="store_true", help="Run single backtest with Top1 and generate trades plot")
    ap.add_argument("--start", default=None, help="Start for rerun (e.g., -30d)")
    ap.add_argument("--end", default="now()", help="End for rerun")
    ap.add_argument("--symbols", default="BTCUSDT")
    ap.add_argument("--fees-bps", type=float, default=5.0)
    ap.add_argument("--only-long", action="store_true")
    ap.add_argument("--contrarian", action="store_true")
    # Note: run-best 默认不启用因子2；若需要，可使用 rb-* 参数显式开启
    ap.add_argument("--rb-use-factor2", action="store_true", help="Enable factor2 for run-best (default off)")
    ap.add_argument("--rb-ret-threshold", type=float, default=0.008, help="run-best ret threshold if factor2 enabled")
    ap.add_argument("--rb-ret-direction", default="abs", help="run-best ret direction if factor2 enabled (abs/up/down)")
    ap.add_argument("--use-factor3", action="store_true")
    ap.add_argument("--mkt-drop", type=float, default=0.3)
    ap.add_argument("--use-factor4", action="store_true")
    # Zoom heatmap around best
    ap.add_argument("--zoom-heatmap", action="store_true", help="Generate a zoomed Sharpe heatmap around Top1 with 0-centered symmetric colors")
    ap.add_argument("--fig-w", type=float, default=8.0)
    ap.add_argument("--fig-h", type=float, default=6.0)
    ap.add_argument("--retsharpe-heatmap", action="store_true", help="Also render a heatmap where color encodes return sign (pos green→blue, neg red→purple) and magnitude encodes Sharpe")
    ap.add_argument("--cumret-heatmap", action="store_true", help="Render a full-grid cumulative return heatmap with 0-centered colors")
    return ap.parse_args()


def load_grid(path: str) -> pd.DataFrame:
    if os.path.isdir(path):
        csv_path = os.path.join(path, "bt_stats_intraday_heatmap_raw.csv")
    else:
        csv_path = path
        path = os.path.dirname(path)
    if not os.path.exists(csv_path):
        raise FileNotFoundError(f"Cannot find grid CSV at {csv_path}")
    df = pd.read_csv(csv_path)
    # Normalize columns
    for c in ["threshold", "hold_min", "cum_return", "sharpe", "max_drawdown", "win_rate"]:
        if c not in df.columns:
            raise ValueError(f"Missing expected column '{c}' in grid CSV")
    return df


def _infer_tags_from_path(input_path: str, out_dir: str):
    """Infer coinpair, side label (中文), and action (long/short/both) from
    either the input CSV filename or the output directory name.

    Returns (coin, side_label, act). Falls back to ("unknown","双侧爆仓","both").
    """
    import re
    coin = "unknown"; side = "双侧爆仓"; act = "both"
    try:
        base = os.path.basename(input_path)
        m = re.match(r"bt_stats_intraday_heatmap_raw_([^_]+)_(多单爆仓|空单爆仓|双侧爆仓)_(long|short|both)_\\d{8}_\\d{4}\\.csv$", base)
        if m:
            coin, side, act = m.group(1), m.group(2), m.group(3)
            return coin, side, act
    except Exception:
        pass
    try:
        d = os.path.basename(out_dir.rstrip(os.sep))
        if d.startswith('output_'):
            d = d[len('output_'):]
        m2 = re.match(r"([^_]+)_(多单爆仓|空单爆仓|双侧爆仓)_(long|short|both)_\\d{8}_\\d{4}$", d)
        if m2:
            coin, side, act = m2.group(1), m2.group(2), m2.group(3)
    except Exception:
        pass
    return coin, side, act


def make_summary(df: pd.DataFrame, topk: int) -> str:
    lines = []
    def add(section: str):
        lines.append(section)

    # Overall best by cumulative return
    top_cum = df.sort_values("cum_return", ascending=False).head(topk)
    add("# 回测总结（分钟频净流阈值 × 持仓网格）\n")
    add("## 最佳组合（按累计收益）\n")
    add(top_cum.to_string(index=False))
    add("\n")

    # Overall best by sharpe
    top_sharpe = df.sort_values("sharpe", ascending=False).head(topk)
    add("## 最佳组合（按夏普）\n")
    add(top_sharpe.to_string(index=False))
    add("\n")

    # Per-threshold best by cum_return
    add("## 各阈值下的最佳持仓（按累计收益）\n")
    recs = []
    for thr, g in df.groupby("threshold"):
        row = g.sort_values("cum_return", ascending=False).iloc[0]
        recs.append({"threshold": thr, "hold_min": int(row["hold_min"]), "cum_return": row["cum_return"], "sharpe": row["sharpe"]})
    add(pd.DataFrame(recs).sort_values("threshold").to_string(index=False))
    add("\n")

    # Per-hold best by cum_return
    add("## 各持仓分钟下的最佳阈值（按累计收益）\n")
    recs = []
    for hm, g in df.groupby("hold_min"):
        row = g.sort_values("cum_return", ascending=False).iloc[0]
        recs.append({"hold_min": int(hm), "threshold": row["threshold"], "cum_return": row["cum_return"], "sharpe": row["sharpe"]})
    add(pd.DataFrame(recs).sort_values("hold_min").to_string(index=False))
    add("\n")

    # Quick recommendation
    best = top_cum.iloc[0]
    add("## 推荐参数（按累计收益Top1）\n")
    add(f"- 阈值: {best['threshold']}, 持仓分钟: {int(best['hold_min'])}, 累计收益: {best['cum_return']:.4f}, 夏普: {best['sharpe']:.3f}, 回撤: {best['max_drawdown']:.4f}, 胜率: {best['win_rate']:.3f}")
    add("\n")

    return "\n".join(lines)


def apply_filters_and_stability(df: pd.DataFrame, min_active: int, stable: bool, neigh_hold: int, neigh_thr_pct: float) -> pd.DataFrame:
    out = df.copy()
    if min_active and 'active_minutes' in out.columns:
        out = out[out['active_minutes'] >= min_active]
    if stable and not out.empty:
        # Neighbor-smoothed sharpe (median in local neighborhood)
        rows = []
        for i, r in out.iterrows():
            mask = (out['hold_min'].sub(r['hold_min']).abs() <= neigh_hold) & (
                (out['threshold'].sub(r['threshold']).abs() / r['threshold'] <= neigh_thr_pct)
            )
            neigh = out.loc[mask, 'sharpe'].median()
            rows.append(neigh)
        out = out.assign(neigh_sharpe=pd.Series(rows, index=out.index))
    return out


def main():
    args = parse_args()
    df = load_grid(args.input)
    out_dir = args.out or (args.input if os.path.isdir(args.input) else os.path.dirname(args.input))
    os.makedirs(out_dir, exist_ok=True)

    df_f = apply_filters_and_stability(df, args.min_active_minutes, args.stable, args.neighbor_hold, args.neighbor_thr_pct)

    # Save machine-friendly ranked lists
    df_f.sort_values("cum_return", ascending=False).head(args.topk).to_csv(os.path.join(out_dir, "top_by_cum_return.csv"), index=False)
    if args.stable and 'neigh_sharpe' in df_f.columns:
        df_f.sort_values(["neigh_sharpe","sharpe"], ascending=False).head(args.topk).to_csv(os.path.join(out_dir, "top_by_sharpe.csv"), index=False)
    else:
        df_f.sort_values("sharpe", ascending=False).head(args.topk).to_csv(os.path.join(out_dir, "top_by_sharpe.csv"), index=False)

    # Save markdown summary
    md = make_summary(df_f, args.topk)
    with open(os.path.join(out_dir, "summary_report.md"), "w", encoding="utf-8") as f:
        f.write(md)
    print(f"Saved summary to {os.path.join(out_dir, 'summary_report.md')}")

    # Optionally rerun best (by sharpe or stable sharpe) and plot trades
    ranking = pd.read_csv(os.path.join(out_dir, "top_by_sharpe.csv")) if os.path.exists(os.path.join(out_dir, "top_by_sharpe.csv")) else pd.DataFrame()
    if args.run_best and not ranking.empty:
        best = ranking.iloc[0]
        thr = float(best['threshold']); hm = int(best['hold_min'])
        # Build module invocation so it works regardless of CWD
        # Use --key=value form to avoid argparse misreading values like "-30d" as flags
        cmd = ["python3", "-m", "scripts.run_minute_backtest",
               f"--start={(args.start or '-30d')}",
               f"--end={(args.end or 'now()')}",
               "--symbols", args.symbols,
               "--threshold", str(thr),
               "--hold-min", str(hm),
               "--fees-bps", str(args.fees_bps),
               "--out", "auto",
               "--plot-symbol", args.symbols.split(',')[0],
               "--plot-trades"]
        if args.only_long: cmd.append("--only-long")
        if args.contrarian: cmd.append("--contrarian")
        # 默认不传因子2；仅在显式 --rb-use-factor2 时添加
        if args.rb_use_factor2:
            cmd += ["--use-factor2", "--ret-threshold", str(args.rb_ret_threshold), "--ret-direction", args.rb_ret_direction]
        if args.use_factor3: cmd += ["--use-factor3", "--mkt-drop", str(args.mkt_drop)]
        if args.use_factor4: cmd += ["--use-factor4"]
        # Ensure PYTHONPATH points to project root (parent of this script's dir)
        script_dir = os.path.abspath(os.path.dirname(__file__))
        proj_root = os.path.abspath(os.path.join(script_dir, ".."))
        env = os.environ.copy(); env['PYTHONPATH'] = proj_root
        print("Running best-param backtest:", " ".join(cmd))
        subprocess.run(cmd, env=env, check=False)

    # Zoom heatmap around best (using filtered df_f)
    if args.zoom_heatmap and not ranking.empty:
        best = ranking.iloc[0]
        b_thr = float(best['threshold']); b_hm = int(best['hold_min'])
        neigh_thr = args.neighbor_thr_pct
        hm_hw = args.neighbor_hold
        local = df_f[(df_f['hold_min'].sub(b_hm).abs() <= hm_hw) &
                     (df_f['threshold'].sub(b_thr).abs()/b_thr <= neigh_thr)].copy()
        if local.empty:
            print('No data for zoom heatmap neighborhood.')
        else:
            mat = local.pivot_table(index='threshold', columns='hold_min', values='sharpe', aggfunc='mean')
            mat = mat.sort_index().sort_index(axis=1)
            data = mat.values.astype(float)
            # symmetric 0-centered color
            vmax = float(np.nanmax(np.abs(data))) if np.isfinite(data).any() else 1.0
            vmin = -vmax
            from matplotlib.colors import LinearSegmentedColormap
            # Use unified diverging map: negative red→purple (near 0 red), positive green→blue
            _neg = LinearSegmentedColormap.from_list('neg', ['#6a0dad', '#e74c3c'])
            _pos = LinearSegmentedColormap.from_list('pos', ['#2ecc71', '#1f77b4'])
            _negc = _neg(np.linspace(0,1,128)); _posc = _pos(np.linspace(0,1,128))
            _ret_map = LinearSegmentedColormap.from_list('ret_posneg', np.vstack([_negc, _posc]))
            fig, ax = plt.subplots(figsize=(args.fig_w, args.fig_h))
            im = ax.imshow(data, aspect='auto', origin='lower', cmap=_ret_map, norm=TwoSlopeNorm(vmin=vmin, vcenter=0.0, vmax=vmax))
            ax.set_xticks(range(len(mat.columns)))
            ax.set_xticklabels(mat.columns, rotation=45, ha='right')
            ax.set_yticks(range(len(mat.index)))
            ax.set_yticklabels(mat.index)
            ax.set_xlabel('hold_min')
            ax.set_ylabel('threshold_usd')
            ax.set_title('Sharpe (zoom, 0-centered)')
            fig.colorbar(im, ax=ax).ax.set_ylabel('sharpe')
            fig.tight_layout()
            fig.savefig(os.path.join(out_dir, 'heatmap_sharpe_zoom.png'))
            mat.to_csv(os.path.join(out_dir, 'heatmap_sharpe_zoom.csv'))
            plt.close(fig)

            # Optional: ret+sharpe scheme for zoomed area
            if args.retsharpe_heatmap and {'cum_return','sharpe'}.issubset(local.columns):
                mat_ret = local.pivot_table(index='threshold', columns='hold_min', values='cum_return', aggfunc='mean')
                mat_ret = mat_ret.reindex(index=mat.index, columns=mat.columns)
                sharpe = data
                ret_vals = mat_ret.values.astype(float)
                pos_mask = np.isfinite(ret_vals) & (ret_vals >= 0)
                neg_mask = np.isfinite(ret_vals) & (ret_vals < 0)
                pos_max = float(np.nanmax(sharpe[pos_mask])) if np.any(pos_mask) else 0.0
                neg_min = float(np.nanmin(sharpe[neg_mask])) if np.any(neg_mask) else 0.0
                score = np.zeros_like(sharpe, dtype=float)
                if pos_max > 0:
                    score[pos_mask] = np.clip(sharpe[pos_mask] / pos_max, 0.0, 1.0)
                if neg_min < 0:
                    score[neg_mask] = -np.clip((-sharpe[neg_mask]) / abs(neg_min), 0.0, 1.0)
                from matplotlib.colors import LinearSegmentedColormap
                neg_cmap = LinearSegmentedColormap.from_list('neg', ['#6a0dad', '#e74c3c'])
                pos_cmap = LinearSegmentedColormap.from_list('pos', ['#2ecc71', '#1f77b4'])
                neg_colors = neg_cmap(np.linspace(0,1,128))
                pos_colors = pos_cmap(np.linspace(0,1,128))
                hybrid = LinearSegmentedColormap.from_list('hybrid', np.vstack([neg_colors, pos_colors]))
                fig2, ax2 = plt.subplots(figsize=(args.fig_w, args.fig_h))
                im2 = ax2.imshow(score, aspect='auto', origin='lower', cmap=hybrid, vmin=-1, vmax=1)
                ax2.set_xticks(range(len(mat.columns)))
                ax2.set_xticklabels(mat.columns, rotation=45, ha='right')
                ax2.set_yticks(range(len(mat.index)))
                ax2.set_yticklabels(mat.index)
                ax2.set_xlabel('hold_min')
                ax2.set_ylabel('threshold_usd')
                ax2.set_title('Sharpe with return-sign coloring (zoom)')
                fig2.colorbar(im2, ax=ax2).ax.set_ylabel('score (sign by return, magnitude by sharpe)')
                fig2.tight_layout()
                fig2.savefig(os.path.join(out_dir, 'heatmap_sharpe_zoom_retsharpe.png'))
                pd.DataFrame(score, index=mat.index, columns=mat.columns).to_csv(os.path.join(out_dir, 'heatmap_sharpe_zoom_retsharpe_score.csv'))
                plt.close(fig2)

    # Full-grid ret+sharpe heatmap (optional)
    if args.retsharpe_heatmap and not df_f.empty and {'sharpe','cum_return','threshold','hold_min'}.issubset(df_f.columns):
        mat_s = df_f.pivot_table(index='threshold', columns='hold_min', values='sharpe', aggfunc='mean').sort_index().sort_index(axis=1)
        mat_r = df_f.pivot_table(index='threshold', columns='hold_min', values='cum_return', aggfunc='mean').reindex(index=mat_s.index, columns=mat_s.columns)
        svals = mat_s.values.astype(float); rvals = mat_r.values.astype(float)
        pos_mask = np.isfinite(rvals) & (rvals >= 0)
        neg_mask = np.isfinite(rvals) & (rvals < 0)
        pos_max = float(np.nanmax(svals[pos_mask])) if np.any(pos_mask) else 0.0
        neg_min = float(np.nanmin(svals[neg_mask])) if np.any(neg_mask) else 0.0
        score = np.zeros_like(svals, dtype=float)
        if pos_max > 0:
            score[pos_mask] = np.clip(svals[pos_mask] / pos_max, 0.0, 1.0)
        if neg_min < 0:
            score[neg_mask] = -np.clip((-svals[neg_mask]) / abs(neg_min), 0.0, 1.0)
        from matplotlib.colors import LinearSegmentedColormap
        neg_cmap = LinearSegmentedColormap.from_list('neg', ['#6a0dad', '#e74c3c'])
        pos_cmap = LinearSegmentedColormap.from_list('pos', ['#2ecc71', '#1f77b4'])
        neg_colors = neg_cmap(np.linspace(0,1,128))
        pos_colors = pos_cmap(np.linspace(0,1,128))
        hybrid = LinearSegmentedColormap.from_list('hybrid', np.vstack([neg_colors, pos_colors]))
        fig3, ax3 = plt.subplots(figsize=(args.fig_w, args.fig_h))
        im3 = ax3.imshow(score, aspect='auto', origin='lower', cmap=hybrid, vmin=-1, vmax=1)
        ax3.set_xticks(range(len(mat_s.columns)))
        ax3.set_xticklabels(mat_s.columns, rotation=45, ha='right')
        ax3.set_yticks(range(len(mat_s.index)))
        ax3.set_yticklabels(mat_s.index)
        ax3.set_xlabel('hold_min')
        ax3.set_ylabel('threshold_usd')
        ax3.set_title('Sharpe with return-sign coloring (full)')
        fig3.colorbar(im3, ax=ax3).ax.set_ylabel('score (sign by return, magnitude by sharpe)')
        fig3.tight_layout()
        fig3.savefig(os.path.join(out_dir, 'heatmap_sharpe_retsharpe.png'))
        pd.DataFrame(score, index=mat_s.index, columns=mat_s.columns).to_csv(os.path.join(out_dir, 'heatmap_sharpe_retsharpe_score.csv'))
        plt.close(fig3)

    # Full-grid cumulative return heatmap (optional)
    if args.cumret_heatmap and not df_f.empty and {'cum_return','threshold','hold_min'}.issubset(df_f.columns):
        mat_cr = df_f.pivot_table(index='threshold', columns='hold_min', values='cum_return', aggfunc='mean')
        mat_cr = mat_cr.sort_index().sort_index(axis=1)
        data = mat_cr.values.astype(float)
        if np.isfinite(data).any():
            vmax = float(np.nanmax(np.abs(data)))
            vmin = -vmax
        else:
            vmax = 1.0; vmin = -1.0
        # Custom diverging colormap: negative red→purple (near 0 red), positive green→blue
        from matplotlib.colors import LinearSegmentedColormap
        neg_cmap = LinearSegmentedColormap.from_list('neg_ret', ['#6a0dad', '#e74c3c'])
        pos_cmap = LinearSegmentedColormap.from_list('pos_ret', ['#2ecc71', '#1f77b4'])
        neg_colors = neg_cmap(np.linspace(0, 1, 128))
        pos_colors = pos_cmap(np.linspace(0, 1, 128))
        ret_cmap = LinearSegmentedColormap.from_list('ret_posneg', np.vstack([neg_colors, pos_colors]))
        fig4, ax4 = plt.subplots(figsize=(args.fig_w, args.fig_h))
        im4 = ax4.imshow(data, aspect='auto', origin='lower', cmap=ret_cmap, norm=TwoSlopeNorm(vmin=vmin, vcenter=0.0, vmax=vmax))
        ax4.set_xticks(range(len(mat_cr.columns)))
        ax4.set_xticklabels(mat_cr.columns, rotation=45, ha='right')
        ax4.set_yticks(range(len(mat_cr.index)))
        ax4.set_yticklabels(mat_cr.index)
        ax4.set_xlabel('hold_min')
        ax4.set_ylabel('threshold_usd')
        ax4.set_title('Cumulative Return (full, 0-centered)')
        fig4.colorbar(im4, ax=ax4).ax.set_ylabel('cum_return')
        fig4.tight_layout()
        # Build requested filename: heatmap__cum_return_<coin>_<多单爆仓|空单爆仓>_<long|short>.(png|csv)
        coin, side, act = _infer_tags_from_path(args.input, out_dir)
        fname_png = f"heatmap__cum_return_{coin}_{side}_{act}.png"
        fname_csv = f"heatmap__cum_return_{coin}_{side}_{act}.csv"
        fig4.savefig(os.path.join(out_dir, fname_png))
        mat_cr.to_csv(os.path.join(out_dir, fname_csv))
        plt.close(fig4)


if __name__ == "__main__":
    main()
