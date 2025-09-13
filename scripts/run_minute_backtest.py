#!/usr/bin/env python
from __future__ import annotations

import argparse
import os
import threading
import time
import datetime as _dt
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


def _parse_list(txt: str, cast):
    """Parse a delimited string into a list of casted values.

    Accepts English/Chinese commas, semicolons, or whitespace as separators.
    Silently skips tokens that fail casting and preserves order while de-duplicating.
    """
    if txt is None:
        return []
    parts = re.split(r"[\s,;，、]+", str(txt).strip())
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


def _log(msg: str):
    try:
        import datetime as _dt
        ts = _dt.datetime.now().strftime('%H:%M:%S')
        print(f"[run_minute_backtest {ts}] {msg}")
    except Exception:
        print(f"[run_minute_backtest] {msg}")


_DEBUG = False


def _dbg(msg: str):
    if not _DEBUG:
        return
    try:
        import datetime as _dt
        ts = _dt.datetime.now().strftime('%H:%M:%S')
        print(f"[run_minute_backtest {ts} DEBUG] {msg}")
    except Exception:
        print(f"[run_minute_backtest DEBUG] {msg}")


class _Heartbeat:
    """Print a heartbeat log at least once per minute.

    - Call set_msg() to update the message content.
    - It repeats the last message if nothing changes, satisfying
      the requirement to reprint when there is no new time.
    """
    def __init__(self, prefix: str = "run_minute_backtest", interval_sec: int = 60):
        self._prefix = prefix
        self._interval = max(1, int(interval_sec))
        self._msg = ""
        self._stop = threading.Event()
        self._th = None

    def set_msg(self, msg: str):
        self._msg = str(msg or "")

    def _loop(self):
        last_print = 0.0
        while not self._stop.is_set():
            now = time.time()
            if now - last_print >= self._interval:
                ts = _dt.datetime.now().strftime('%H:%M:%S')
                print(f"[run_minute_backtest {ts}] {self._msg}")
                last_print = now
            # Check stop flag frequently
            self._stop.wait(1.0)

    def start(self, initial_msg: str = ""):
        self.set_msg(initial_msg)
        self._th = threading.Thread(target=self._loop, name="run_minute_backtest-heartbeat", daemon=True)
        self._th.start()

    def stop(self):
        try:
            self._stop.set()
            if self._th is not None:
                self._th.join(timeout=2.0)
        except Exception:
            pass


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
    ap.add_argument("--price-alpha", type=float, default=0.9, help="Price line alpha (0-1) for plots")
    ap.add_argument("--marker-size", type=int, default=80, help="Marker size for trade entries/exits")
    ap.add_argument("--hold-grid", default=None, help="Comma list of hold minutes, e.g. 5,10,15,20,25,30,45,60")
    ap.add_argument("--threshold-grid", default=None, help="Comma list of thresholds (USD), e.g. 3000,5000,8000,10000")
    # Back-compat: --metric keeps working; for multiple, use --metrics
    ap.add_argument("--metric", default=None, choices=["cum_return", "sharpe", "max_drawdown", "win_rate"], help="Single metric to plot on heatmap (deprecated if --metrics is provided)")
    ap.add_argument("--metrics", default=None, help="Comma-separated metrics to plot; overrides --metric. Default: cum_return,sharpe")
    ap.add_argument("--topk", type=int, default=10, help="Save Top-K parameter rows by sharpe/cum_return/win_rate after grid run")
    ap.add_argument("--color-scheme", default="diverging", choices=["diverging", "retsharpe"], help="diverging: standard colormap; retsharpe: positive return green→blue by Sharpe, negative return red→purple by Sharpe")
    ap.add_argument("--center-zero", action="store_true", help="Center heatmap colormap at 0 (neg=red, pos=green)")
    ap.add_argument("--symmetric-zero", action="store_true", help="When centering at 0, force symmetric range [-max, +max]")
    ap.add_argument("--fig-w", type=float, default=10.0, help="Heatmap figure width in inches")
    ap.add_argument("--fig-h", type=float, default=6.0, help="Heatmap figure height in inches")
    ap.add_argument("--xtick-step", type=int, default=0, help="Show every Nth x tick (0=auto)")
    ap.add_argument("--min-active-minutes", type=int, default=1, help="Filter out combos with less than N active minutes before plotting")
    # Default behavior: contrarian mapping (正侧开空，负侧开多)
    ap.add_argument("--contrarian", action="store_true", default=True, help=">thr short, <-thr long (default on)")
    ap.add_argument("--no-contrarian", action="store_false", dest="contrarian", help="Disable contrarian mapping (顺势：>thr long, <thr short)")
    ap.add_argument("--progress", action="store_true", help="Print per-combination progress and save partial results")
    ap.add_argument("--tz-label", default="UTC+8", help="Timezone label to annotate on plot titles, e.g., UTC+8")
    ap.add_argument("--tz", default="Asia/Shanghai", help="Timezone for plotting (e.g., Asia/Shanghai for UTC+8)")
    ap.add_argument("--threshold-sign", choices=["+","-","both"], default="both", help="Threshold side: '+' => use net_flow_usd>0 (BUY-SELL>0) and compare magnitude >= |thr|; '-' => use net_flow_usd<0 and compare |net_flow| >= |thr|; 'both' => both sides")
    ap.add_argument("--expand-both-sides", action="store_true", default=True, help="When threshold-sign=both, also run four action combos: (+ long/short) and (- long/short)")
    ap.add_argument("--no-expand-both-sides", action="store_false", dest="expand_both_sides")
    # Explicit liquidation-side mapping (overrides --contrarian when set)
    ap.add_argument("--on-long-liq", choices=["long","short","none"], default=None, help="Action when '+' side triggers (BUY dominant, 空单爆仓)")
    ap.add_argument("--on-short-liq", choices=["long","short","none"], default=None, help="Action when '-' side triggers (SELL dominant, 多单爆仓)")
    # Filters/factors
    ap.add_argument("--use-factor2", action="store_true", help="Enable 1m return magnitude filter")
    ap.add_argument("--ret-threshold", type=float, default=0.008, help="Abs 1m return threshold (e.g., 0.008 = 0.8%%)")
    ap.add_argument("--ret-direction", choices=["abs","up","down"], default="abs", help="Direction for 1m return filter: abs/up/down")
    ap.add_argument("--use-factor3", action="store_true", help="Enable market-wide liq count sudden drop filter")
    ap.add_argument("--mkt-drop", type=float, default=0.3, help="Market liq count drop threshold (fraction)")
    ap.add_argument("--use-factor4", action="store_true", help="Enable leader alignment filter (BTC/ETH)")
    ap.add_argument("--only-long", action="store_true", help="Only allow long entries (suppress shorts)")
    ap.add_argument("--only-short", action="store_true", help="Only allow short entries (suppress longs)")
    ap.add_argument("--debug", action="store_true", help="打印调试日志")
    return ap.parse_args()


def main():
    args = parse_args()
    global _DEBUG
    _DEBUG = bool(getattr(args, 'debug', False))
    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    _dbg(f"Args parsed. symbols={symbols}, start={args.start}, end={args.end}, measurement={args.measurement}")
    # Build name tag: <coinpair>_<多单爆仓|空单爆仓|双侧爆仓>_<long|short|both>_<YYYYMMDD_HHMM>
    from datetime import datetime
    ts = datetime.now().strftime('%Y%m%d_%H%M')
    coin = symbols[0] if symbols else 'multi'
    sign = getattr(args, 'threshold_sign', 'both')
    if sign == '+':
        side_label = '空单爆仓'  # BUY dominant, net_flow_usd>0
    elif sign == '-':
        side_label = '多单爆仓'  # SELL dominant, net_flow_usd<0
    else:
        side_label = '双侧爆仓'
    if sign == '-':
        act = getattr(args, 'on_short_liq', None)
        if act is None:
            act = 'long' if getattr(args, 'contrarian', False) else 'short'
    elif sign == '+':
        act = getattr(args, 'on_long_liq', None)
        if act is None:
            act = 'short' if getattr(args, 'contrarian', False) else 'long'
    else:
        a1 = getattr(args, 'on_long_liq', None)
        a2 = getattr(args, 'on_short_liq', None)
        if a1 and a2 and a1 == a2:
            act = a1
        else:
            act = 'both'
    name_tag = f"{coin}_{side_label}_{act}_{ts}"
    if args.out.lower() == "auto":
        args.out = f"output_{name_tag}"
    # Start a heartbeat that logs at least once per minute
    hb = _Heartbeat()
    hb.start(initial_msg=f"Building 1m orderflow: symbols={symbols}, start={args.start}, end={args.end}, measurement={args.measurement}")
    ic = InfluxConnector(InfluxConfig())
    _log(f"Building 1m orderflow: symbols={symbols}, start={args.start}, end={args.end}, measurement={args.measurement}")
    df = build_minute_orderflow(ic, start=args.start, stop=args.end, symbols=symbols, measurement=args.measurement)
    if df.empty:
        hb.stop()
        raise SystemExit("No intraday orderflow data in range")
    _log(f"Orderflow rows={len(df)} minutes={df.index.get_level_values('ts').nunique()}")
    try:
        syms = df.index.get_level_values('symbol').unique().tolist()
        ts_vals = df.index.get_level_values('ts')
        _dbg(f"Data loaded. symbols={len(syms)}, shape={df.shape}, ts_range=[{str(ts_vals.min())}, {str(ts_vals.max())}]")
        hb.set_msg(f"Orderflow ready. minutes={ts_vals.nunique()} ts=[{str(ts_vals.min())} → {str(ts_vals.max())}] symbols={len(syms)}")
    except Exception:
        pass

    os.makedirs(args.out, exist_ok=True)
    # Expand 'both' into four sub-runs if requested
    if getattr(args, 'threshold_sign', 'both') == 'both' and getattr(args, 'expand_both_sides', False):
        import sys, shlex, subprocess
        base = [sys.executable, "-m", "scripts.run_minute_backtest"]
        # Preserve common args
        common = [
            f"--start={args.start}", f"--end={args.end}", "--symbols", ",".join(symbols),
        ]
        if args.threshold_grid:
            common += [f"--threshold-grid={args.threshold_grid}"]
        if args.hold_grid:
            common += [f"--hold-grid={args.hold_grid}"]
        if not args.threshold_grid and not args.hold_grid:
            common += ["--threshold", str(args.threshold), "--hold-min", str(args.hold_min)]
        common += ["--fees-bps", str(args.fees_bps)]
        if getattr(args, 'metrics', None):
            common += ["--metrics", args.metrics]
        elif getattr(args, 'metric', None):
            common += ["--metric", args.metric]
        common += ["--color-scheme", args.color_scheme,
                   "--fig-w", str(args.fig_w), "--fig-h", str(args.fig_h), "--xtick-step", str(args.xtick_step),
                   "--min-active-minutes", str(args.min_active_minutes), "--out", args.out, "--plot-symbol", args.plot_symbol,
                   "--plot-kind", args.plot_kind, "--price-alpha", str(args.price_alpha), "--marker-size", str(args.marker_size),
                   "--tz-label", args.tz_label, "--tz", args.tz, "--no-expand-both-sides"]
        if args.center_zero:
            common.append("--center-zero")
        if args.symmetric_zero:
            common.append("--symmetric-zero")
        if args.progress:
            common.append("--progress")
        if args.only_long:
            common.append("--only-long")
        if args.only_short:
            common.append("--only-short")
        if _DEBUG:
            common.append("--debug")
        combos = [
            ('+', 'long', None),
            ('+', 'short', None),
            ('-', None, 'long'),
            ('-', None, 'short'),
        ]
        env = os.environ.copy(); env['PYTHONPATH'] = os.getcwd()
        for sgn, act_plus, act_minus in combos:
            cmd = base + common + [f"--threshold-sign={sgn}"]
            if sgn == '+':
                cmd += ["--on-long-liq", act_plus or 'none', "--on-short-liq", 'none']
            else:
                cmd += ["--on-long-liq", 'none', "--on-short-liq", act_minus or 'none']
            print("[run_minute_backtest] Spawning:", " ".join(shlex.quote(x) for x in cmd))
            subprocess.run(cmd, check=False, env=env)
        hb.stop()
        return
    if args.hold_grid and args.threshold_grid:
        _log("Detected grid mode (threshold-grid & hold-grid). Preparing heatmap run...")
        holds = _parse_list(args.hold_grid, int)
        thrs = _parse_list(args.threshold_grid, float)
        _dbg(f"Grid lists parsed. holds={holds}, thrs={thrs}")
        records = []
        total = len(holds) * len(thrs)
        done = 0
        _log(f"Grid sizes: thresholds={len(thrs)}, holds={len(holds)}, total={len(thrs)*len(holds)}")
        for thr in thrs:
            for hm in holds:
                if done == 0:
                    _log("Starting grid backtest iterations...")
                hb.set_msg(f"Grid running [{done+1}/{total}] thr={thr} hold_min={hm}")
                port_ret, weights = run_minute_backtest(
                    df,
                    threshold_usd=thr,
                    fees_bps=args.fees_bps,
                    hold_minutes=hm,
                    contrarian=args.contrarian,
                    long_liq_action=args.on_long_liq,
                    short_liq_action=args.on_short_liq,
                    threshold_sign=args.threshold_sign,
                    use_factor2=args.use_factor2,
                    ret_abs_threshold=args.ret_threshold,
                    ret_direction=args.ret_direction,
                    use_factor3=args.use_factor3,
                    mkt_drop_threshold=args.mkt_drop,
                    use_factor4=args.use_factor4,
                    # Avoid heavy diagnostics in full grid heatmap runs
                    debug=False,
                    debug_print=False,
                    diag_out_dir=None,
                    diag_symbols=None,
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
                    pd.DataFrame(records).to_csv(os.path.join(args.out, f'bt_stats_intraday_heatmap_raw_{name_tag}.csv'), index=False)
        grid_df = pd.DataFrame(records)
        # Deduplicate any accidental repeated (threshold, hold_min)
        grid_df = grid_df.drop_duplicates(subset=["threshold", "hold_min"], keep="last")
        grid_df.to_csv(os.path.join(args.out, f'bt_stats_intraday_heatmap_raw_{name_tag}.csv'), index=False)
        grid_df.to_json(os.path.join(args.out, f'bt_stats_intraday_heatmap_raw_{name_tag}.json'), orient='records', indent=2)

        # Pivot to matrix and plot heatmap with matplotlib
        # Use pivot_table to tolerate accidental duplicates
        plot_df = grid_df[grid_df.get('active_minutes', 0) >= args.min_active_minutes].copy()
        if plot_df.empty:
            print('No combinations with sufficient active minutes to plot. Raw grid saved to', args.out)
            hb.stop()
            return
        # Set display threshold sign per user intent
        try:
            thr_abs = plot_df['threshold'].abs()
            sign_sel = getattr(args, 'threshold_sign', 'both')
            if sign_sel == '-':
                # 多单爆仓（SELL 主导）：显示正阈值（最小在最下面）
                plot_df['thr_disp'] = thr_abs
            elif sign_sel == '+':
                # 空单爆仓（BUY 主导）：显示负阈值（-1000 在最上面）
                plot_df['thr_disp'] = -thr_abs
            else:
                # both: 保持原始（若调用端展开为子运行则分别处理）
                plot_df['thr_disp'] = plot_df['threshold']
        except Exception:
            plot_df['thr_disp'] = plot_df.get('threshold', 0)

        plot_df.to_csv(os.path.join(args.out, f'bt_stats_intraday_heatmap_filtered_{name_tag}.csv'), index=False)
        # Decide which metrics to plot: --metrics overrides --metric; default both
        if getattr(args, 'metrics', None):
            metrics_to_plot = [m.strip() for m in str(args.metrics).split(',') if m.strip()]
        elif getattr(args, 'metric', None):
            metrics_to_plot = [args.metric]
        else:
            metrics_to_plot = ['cum_return', 'sharpe']

        # Determine Y-axis origin and sort order once
        sign_sel = getattr(args, 'threshold_sign', 'both')
        img_origin = 'lower' if sign_sel != '+' else 'upper'

        import numpy as np
        import matplotlib.pyplot as plt
        from matplotlib.colors import TwoSlopeNorm, Normalize, LinearSegmentedColormap
        # Unified diverging colormap
        import numpy as _np
        # Negative side: near 0 red, far negative purple (reverse order)
        _neg_map = LinearSegmentedColormap.from_list('neg_ret', ['#6a0dad', '#e74c3c'])
        _pos_map = LinearSegmentedColormap.from_list('pos_ret', ['#2ecc71', '#1f77b4'])
        _neg_colors = _neg_map(_np.linspace(0, 1, 128))
        _pos_colors = _pos_map(_np.linspace(0, 1, 128))
        _ret_cmap = LinearSegmentedColormap.from_list('ret_posneg', _np.vstack([_neg_colors, _pos_colors]))

        # Iterate each requested metric and render a separate heatmap
        for _metric in metrics_to_plot:
            mat = plot_df.pivot_table(index='thr_disp', columns='hold_min', values=_metric, aggfunc='mean')
            # Sort index/columns as per sign convention
            if sign_sel == '-':
                mat = mat.sort_index(ascending=True)
            elif sign_sel == '+':
                mat = mat.sort_index(ascending=False)
            else:
                mat = mat.sort_index(ascending=True)
            mat = mat.sort_index(axis=1)
            _dbg(f"Heatmap matrix prepared. shape={mat.shape}, metric={_metric}")

            fig, ax = plt.subplots(figsize=(args.fig_w, args.fig_h))
            data = np.array(mat.values, dtype=float)

            if args.color_scheme == 'retsharpe' and _metric == 'sharpe':
                # 根据 Sharpe 正负着色：正 → 绿色→蓝色，负 → 红色→紫色
                sharpe = data
                pos_mask = np.isfinite(sharpe) & (sharpe > 0)
                neg_mask = np.isfinite(sharpe) & (sharpe < 0)
                pos_max = float(np.nanmax(sharpe[pos_mask])) if np.any(pos_mask) else 0.0
                neg_min = float(np.nanmin(sharpe[neg_mask])) if np.any(neg_mask) else 0.0  # 最小值为负
                score = np.zeros_like(sharpe, dtype=float)
                if pos_max > 0:
                    score[pos_mask] = np.clip(sharpe[pos_mask] / pos_max, 0.0, 1.0)
                if neg_min < 0:
                    score[neg_mask] = -np.clip((-sharpe[neg_mask]) / abs(neg_min), 0.0, 1.0)
                im = ax.imshow(score, aspect='auto', origin=img_origin, cmap=_ret_cmap, vmin=-1, vmax=1)
            elif _metric == 'cum_return':
                # Always center cumulative return at 0 with symmetric bounds using the unified map
                vmin = float(np.nanmin(data)) if np.isfinite(data).any() else -1.0
                vmax = float(np.nanmax(data)) if np.isfinite(data).any() else 1.0
                if not np.isfinite(vmin):
                    vmin = -1.0
                if not np.isfinite(vmax):
                    vmax = 1.0
                bound = max(abs(vmin), abs(vmax))
                if bound == 0:
                    bound = 1e-9
                vmin, vmax = -bound, bound
                norm = TwoSlopeNorm(vmin=vmin, vcenter=0.0, vmax=vmax)
                im = ax.imshow(data, aspect='auto', origin=img_origin, cmap=_ret_cmap, norm=norm)
            elif _metric == 'sharpe':
                # 0-centered symmetric colors using unified map
                vmin = float(np.nanmin(data)) if np.isfinite(data).any() else -1.0
                vmax = float(np.nanmax(data)) if np.isfinite(data).any() else 1.0
                if not np.isfinite(vmin):
                    vmin = -1.0
                if not np.isfinite(vmax):
                    vmax = 1.0
                bound = max(abs(vmin), abs(vmax))
                if bound == 0:
                    bound = 1e-9
                vmin, vmax = -bound, bound
                norm = TwoSlopeNorm(vmin=vmin, vcenter=0.0, vmax=vmax)
                im = ax.imshow(data, aspect='auto', origin=img_origin, cmap=_ret_cmap, norm=norm)
            elif _metric == 'max_drawdown':
                # Typically <=0; still symmetric around 0
                vmin = float(np.nanmin(data)) if np.isfinite(data).any() else -1.0
                vmax = float(np.nanmax(data)) if np.isfinite(data).any() else 0.0
                if not np.isfinite(vmin):
                    vmin = -1.0
                if not np.isfinite(vmax):
                    vmax = 0.0
                bound = max(abs(vmin), abs(vmax))
                if bound == 0:
                    bound = 1e-9
                vmin, vmax = -bound, bound
                norm = TwoSlopeNorm(vmin=vmin, vcenter=0.0, vmax=vmax)
                im = ax.imshow(data, aspect='auto', origin=img_origin, cmap=_ret_cmap, norm=norm)
            elif _metric == 'win_rate':
                # In [0,1]; center at 0.5
                vmin, vmax = 0.0, 1.0
                norm = TwoSlopeNorm(vmin=vmin, vcenter=0.5, vmax=vmax)
                im = ax.imshow(data, aspect='auto', origin=img_origin, cmap=_ret_cmap, norm=norm)
            elif args.center_zero:
                # Generic center-at-zero handling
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
                    vmin = min(vmin, 0.0)
                    vmax = max(vmax, 0.0)
                    if vmin == vmax:
                        vmin -= 1e-9
                        vmax += 1e-9
                    im = ax.imshow(data, aspect='auto', origin=img_origin, cmap=_ret_cmap, vmin=vmin, vmax=vmax)
                elif vmin < 0.0 < vmax:
                    norm = TwoSlopeNorm(vmin=vmin, vcenter=0.0, vmax=vmax)
                    im = ax.imshow(data, aspect='auto', origin=img_origin, cmap=_ret_cmap, norm=norm)
                else:
                    if vmin >= 0:
                        vmin = 0.0
                    if vmax <= 0:
                        vmax = 0.0
                    if vmin == vmax:
                        vmin -= 1e-9
                        vmax += 1e-9
                    im = ax.imshow(data, aspect='auto', origin=img_origin, cmap=_ret_cmap, vmin=vmin, vmax=vmax)
            else:
                im = ax.imshow(data, aspect='auto', origin=img_origin, cmap=_ret_cmap)

            # X/Y ticks and labels
            x_all = list(mat.columns)
            step = args.xtick_step if args.xtick_step and args.xtick_step > 0 else max(1, int(len(x_all) / 20))
            xticks = list(range(0, len(x_all), step))
            ax.set_xticks(xticks)
            ax.set_xticklabels([x_all[i] for i in xticks], rotation=45, ha='right')
            ax.set_yticks(range(len(mat.index)))
            ax.set_yticklabels(mat.index)
            ax.set_xlabel('hold_min')
            ax.set_ylabel('threshold_usd')
            ax.set_title(f'Heatmap: {_metric} [{args.tz_label}]')
            cbar = fig.colorbar(im, ax=ax)
            cbar.ax.set_ylabel(_metric)
            fig.tight_layout()
            fig.savefig(os.path.join(args.out, f'heatmap_{_metric}_{name_tag}.png'))
            plt.close(fig)
            mat.to_csv(os.path.join(args.out, f'heatmap_{_metric}_{name_tag}.csv'))
            _log('Saved heatmap and grid metrics to ' + args.out)

        # --- Auto Top-K export ---
        try:
            topk = max(1, int(args.topk))
            # Use filtered df to avoid no-trade combos
            df_rank = plot_df.copy()
            # Composite score: sharpe - 0.5*|max_drawdown| + 0.2*win_rate
            if {'sharpe','max_drawdown','win_rate'}.issubset(df_rank.columns):
                import numpy as _np
                df_rank['score'] = df_rank['sharpe'] - 0.5*df_rank['max_drawdown'].abs() + 0.2*df_rank['win_rate']
                df_rank.sort_values('score', ascending=False).head(topk).to_csv(os.path.join(args.out, f'top_by_score_{name_tag}.csv'), index=False)
            def save_top(df_src, col, fname):
                if col in df_src.columns:
                    df_src.sort_values(col, ascending=False).head(topk).to_csv(os.path.join(args.out, fname), index=False)
            save_top(df_rank, 'sharpe', f'top_by_sharpe_{name_tag}.csv')
            save_top(df_rank, 'cum_return', f'top_by_cum_return_{name_tag}.csv')
            save_top(df_rank, 'win_rate', f'top_by_win_rate_{name_tag}.csv')
        except Exception as e:
            _log(f"Top-K export failed: {e}")

        # --- 3x3 best-neighborhood plot (by sharpe) ---
        try:
            if 'sharpe' in plot_df.columns:
                best = plot_df.sort_values('sharpe', ascending=False).iloc[0]
                b_thr = float(best.get('thr_disp', best['threshold'])); b_hm = int(best['hold_min'])
                thrs_sorted = sorted(plot_df.get('thr_disp', plot_df['threshold']).unique())
                hms_sorted = sorted(plot_df['hold_min'].unique())
                def neigh(vals, v):
                    if v not in vals:
                        # pick closest
                        vals_sorted = sorted(vals)
                        closest = min(vals_sorted, key=lambda x: abs(x - v))
                        v = closest
                    i = vals.index(v) if v in vals else sorted(vals).index(v)
                    # neighbors indices
                    idxs = [max(0, i-1), i, min(len(vals)-1, i+1)]
                    return [vals[j] for j in sorted(set(idxs))]
                thr_neigh = neigh(thrs_sorted, b_thr)
                hm_neigh = neigh(hms_sorted, b_hm)
                local = plot_df[plot_df['thr_disp'].isin(thr_neigh) & plot_df['hold_min'].isin(hm_neigh)].copy()
                if not local.empty:
                    matz = local.pivot_table(index='thr_disp', columns='hold_min', values='sharpe', aggfunc='mean')
                    if getattr(args, 'threshold_sign', 'both') == '-':
                        # 多单：正阈值，最小在下
                        matz = matz.sort_index(ascending=True)
                    elif getattr(args, 'threshold_sign', 'both') == '+':
                        # 空单：负阈值，最大的(靠近0)在上
                        matz = matz.sort_index(ascending=False)
                    else:
                        matz = matz.sort_index(ascending=True)
                    matz = matz.sort_index(axis=1)
                    import numpy as _np
                    import matplotlib.pyplot as _plt
                    from matplotlib.colors import TwoSlopeNorm as _TwoSlopeNorm, LinearSegmentedColormap as _LSC
                    z = _np.array(matz.values, dtype=float)
                    vmax = float(_np.nanmax(_np.abs(z))) if _np.isfinite(z).any() else 1.0
                    vmin = -vmax
                    figz, axz = _plt.subplots(figsize=(8,6))
                    # Unified diverging cmap: negative red→purple, positive green→blue
                    _neg = _LSC.from_list('neg', ['#6a0dad', '#e74c3c'])
                    _pos = _LSC.from_list('pos', ['#2ecc71', '#1f77b4'])
                    _negc = _neg(_np.linspace(0,1,128)); _posc = _pos(_np.linspace(0,1,128))
                    _ret_map_local = _LSC.from_list('ret_posneg', _np.vstack([_negc, _posc]))
                    imz = axz.imshow(z, aspect='auto', origin=img_origin, cmap=_ret_map_local, norm=_TwoSlopeNorm(vmin=vmin, vcenter=0.0, vmax=vmax))
                    axz.set_xticks(range(len(matz.columns)))
                    axz.set_xticklabels(matz.columns, rotation=45, ha='right')
                    axz.set_yticks(range(len(matz.index)))
                    axz.set_yticklabels(matz.index)
                    axz.set_xlabel('hold_min')
                    axz.set_ylabel('threshold_usd')
                    axz.set_title(f'Best neighborhood (3x3) by Sharpe [{args.tz_label}]')
                    figz.colorbar(imz, ax=axz).ax.set_ylabel('sharpe')
                    figz.tight_layout()
                    figz.savefig(os.path.join(args.out, f'heatmap_sharpe_best_3x3_{name_tag}.png'))
                    matz.to_csv(os.path.join(args.out, f'heatmap_sharpe_best_3x3_{name_tag}.csv'))
                    _plt.close(figz)
        except Exception as e:
            _log(f"3x3 best-neighborhood plotting failed: {e}")

        # --- 5x5 best-neighborhood plot using composite score ---
        try:
            if {'sharpe','max_drawdown','win_rate'}.issubset(plot_df.columns):
                df_sc = plot_df.copy()
                df_sc['score'] = df_sc['sharpe'] - 0.5*df_sc['max_drawdown'].abs() + 0.2*df_sc['win_rate']
                best = df_sc.sort_values('score', ascending=False).iloc[0]
                b_thr = float(best.get('thr_disp', best['threshold'])); b_hm = int(best['hold_min'])
                thrs_sorted = sorted(df_sc.get('thr_disp', df_sc['threshold']).unique())
                hms_sorted = sorted(df_sc['hold_min'].unique())
                def neigh5(vals, v):
                    # return up to 5 values centered on v (±2), clipped to bounds
                    if v not in vals:
                        closest = min(vals, key=lambda x: abs(x - v))
                        v = closest
                    i = vals.index(v)
                    idxs = list(range(max(0, i-2), min(len(vals)-1, i+2)+1))
                    return [vals[j] for j in idxs]
                thr_neigh = neigh5(thrs_sorted, b_thr)
                hm_neigh = neigh5(hms_sorted, b_hm)
                local = plot_df[plot_df['thr_disp'].isin(thr_neigh) & plot_df['hold_min'].isin(hm_neigh)].copy()
                if not local.empty:
                    mat5 = local.pivot_table(index='thr_disp', columns='hold_min', values='sharpe', aggfunc='mean')
                    if getattr(args, 'threshold_sign', 'both') == '-':
                        mat5 = mat5.sort_index(ascending=True)
                    elif getattr(args, 'threshold_sign', 'both') == '+':
                        mat5 = mat5.sort_index(ascending=False)
                    else:
                        mat5 = mat5.sort_index(ascending=True)
                    mat5 = mat5.sort_index(axis=1)
                    import numpy as _np
                    import matplotlib.pyplot as _plt
                    from matplotlib.colors import TwoSlopeNorm as _TwoSlopeNorm, LinearSegmentedColormap as _LSC
                    z = _np.array(mat5.values, dtype=float)
                    vmax = float(_np.nanmax(_np.abs(z))) if _np.isfinite(z).any() else 1.0
                    vmin = -vmax
                    fig5, ax5 = _plt.subplots(figsize=(9,7))
                    _neg = _LSC.from_list('neg', ['#6a0dad', '#e74c3c'])
                    _pos = _LSC.from_list('pos', ['#2ecc71', '#1f77b4'])
                    _negc = _neg(_np.linspace(0,1,128)); _posc = _pos(_np.linspace(0,1,128))
                    _ret_map_local = _LSC.from_list('ret_posneg', _np.vstack([_negc, _posc]))
                    im5 = ax5.imshow(z, aspect='auto', origin=img_origin, cmap=_ret_map_local, norm=_TwoSlopeNorm(vmin=vmin, vcenter=0.0, vmax=vmax))
                    ax5.set_xticks(range(len(mat5.columns)))
                    ax5.set_xticklabels(mat5.columns, rotation=45, ha='right')
                    ax5.set_yticks(range(len(mat5.index)))
                    ax5.set_yticklabels(mat5.index)
                    ax5.set_xlabel('hold_min')
                    ax5.set_ylabel('threshold_usd')
                    ax5.set_title(f'Best neighborhood (5x5) by Score (sharpe - 0.5*|dd| + 0.2*win) [{args.tz_label}]')
                    fig5.colorbar(im5, ax=ax5).ax.set_ylabel('sharpe')
                    fig5.tight_layout()
                    fig5.savefig(os.path.join(args.out, f'heatmap_sharpe_best_5x5_{name_tag}.png'))
                    mat5.to_csv(os.path.join(args.out, f'heatmap_sharpe_best_5x5_{name_tag}.csv'))
                    _plt.close(fig5)
        except Exception as e:
            _log(f"5x5 best-neighborhood plotting failed: {e}")
    elif args.hold_grid:
        _log("Detected hold-grid only. Running single-threshold across multiple holds...")
        hb.set_msg(f"Hold-grid only: threshold={args.threshold} running {len(_parse_list(args.hold_grid, int))} holds")
        grid = _parse_list(args.hold_grid, int)
        _dbg(f"Hold grid parsed: {grid}; threshold={args.threshold}")
        rows = []
        total = len(grid)
        for i, hm in enumerate(grid, 1):
            hb.set_msg(f"Hold-grid [{i}/{total}] threshold={args.threshold} hold_min={hm}")
            _dbg(f"Run backtest: hold_minutes={hm}, threshold={args.threshold}, fees_bps={args.fees_bps}, contrarian={args.contrarian}, thr_sign={args.threshold_sign}")
            port_ret, _ = run_minute_backtest(
                df,
                threshold_usd=args.threshold,
                fees_bps=args.fees_bps,
                hold_minutes=hm,
                contrarian=args.contrarian,
                long_liq_action=args.on_long_liq,
                short_liq_action=args.on_short_liq,
                threshold_sign=args.threshold_sign,
                use_factor2=args.use_factor2,
                ret_abs_threshold=args.ret_threshold,
                ret_direction=args.ret_direction,
                use_factor3=args.use_factor3,
                mkt_drop_threshold=args.mkt_drop,
                use_factor4=args.use_factor4,
                only_long=args.only_long,
                only_short=args.only_short,
                debug=bool(_DEBUG),
                debug_print=bool(_DEBUG),
                diag_out_dir=args.out if _DEBUG else None,
                diag_symbols=[args.plot_symbol] if _DEBUG and args.plot_symbol else None,
            )
            if _DEBUG:
                try:
                    thr_tag = int(args.threshold) if float(args.threshold).is_integer() else args.threshold
                    dbg_path = os.path.join(args.out, f"debug_intraday_th{thr_tag}_hm{hm}.csv")
                    _dbg(f"Diagnostics saved: {dbg_path}")
                except Exception:
                    pass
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
                pd.DataFrame(rows).to_csv(os.path.join(args.out, f'bt_stats_intraday_grid_{name_tag}.csv'), index=False)
        df_stats = pd.DataFrame(rows).sort_values('hold_min')
        df_stats.to_json(os.path.join(args.out, f'bt_stats_intraday_grid_{name_tag}.json'), orient='records', indent=2)
        df_stats.to_csv(os.path.join(args.out, f'bt_stats_intraday_grid_{name_tag}.csv'), index=False)
        print('Intraday backtest (grid) summary:')
        print(df_stats[['hold_min','cum_return']])
    else:
        _log("Detected single-run mode. Running one (threshold, hold_min) backtest...")
        hb.set_msg(f"Single-run thr={args.threshold} hold_min={args.hold_min}")
        _log(f"Params: threshold={args.threshold}, hold_min={args.hold_min}, fees_bps={args.fees_bps}, "
             f"on_long_liq={getattr(args,'on_long_liq',None)}, on_short_liq={getattr(args,'on_short_liq',None)}, "
             f"threshold_sign={getattr(args,'threshold_sign','both')}, only_long={args.only_long}, only_short={args.only_short}")
        _dbg(f"Calling run_minute_backtest with: thr={args.threshold}, hold={args.hold_min}, contrarian={args.contrarian}, factors=[f2={args.use_factor2}, f3={args.use_factor3}, f4={args.use_factor4}], ret_th={args.ret_threshold}, ret_dir={args.ret_direction}")
        port_ret, weights = run_minute_backtest(
            df,
            threshold_usd=args.threshold,
            fees_bps=args.fees_bps,
            hold_minutes=args.hold_min,
            contrarian=args.contrarian,
            long_liq_action=args.on_long_liq,
            short_liq_action=args.on_short_liq,
            threshold_sign=args.threshold_sign,
            use_factor2=args.use_factor2,
            ret_abs_threshold=args.ret_threshold,
            ret_direction=args.ret_direction,
            use_factor3=args.use_factor3,
            mkt_drop_threshold=args.mkt_drop,
            use_factor4=args.use_factor4,
            only_long=args.only_long,
            only_short=args.only_short,
            debug=bool(_DEBUG),
            debug_print=bool(_DEBUG),
            diag_out_dir=args.out if _DEBUG else None,
            diag_symbols=[args.plot_symbol] if _DEBUG and args.plot_symbol else None,
        )
        if _DEBUG:
            try:
                thr_tag = int(args.threshold) if float(args.threshold).is_integer() else args.threshold
                dbg_path = os.path.join(args.out, f"debug_intraday_th{thr_tag}_hm{args.hold_min}.csv")
                _dbg(f"Diagnostics saved: {dbg_path}")
            except Exception:
                pass
        weights_var = weights
        stats = {
            "cum_return": float((1 + port_ret).prod() - 1),
            "sharpe": float(emp.sharpe_ratio(port_ret)),
            "max_drawdown": float(emp.max_drawdown(port_ret)),
            "win_rate": float((port_ret > 0).sum() / max(1, port_ret.ne(0).sum())),
            "avg_win": float(port_ret[port_ret > 0].mean() if (port_ret > 0).any() else 0.0),
            "avg_loss": float(port_ret[port_ret < 0].mean() if (port_ret < 0).any() else 0.0),
        }
        pd.Series(stats).to_json(os.path.join(args.out, f"bt_stats_intraday_{name_tag}.json"), indent=2)
        _log("Saved stats json")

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
            # Convert time index to desired timezone for plotting
            try:
                if getattr(sub.index, 'tz', None) is None:
                    sub.index = sub.index.tz_localize('UTC')
                sub.index = sub.index.tz_convert(args.tz)
            except Exception:
                pass
            ax1.plot(sub.index, sub["close"], color="b", alpha=max(0.0, min(1.0, args.price_alpha)), label=f"{sym} close")
            ax2 = ax1.twinx()
            ax2.bar(sub.index, sub["net_flow_usd"], color="orange", alpha=0.3, label="net_flow_usd")
            ax1.set_title(f"{sym} close & net orderflow (1m) [{args.tz_label}]")
            ax1.legend(loc="upper left")
            ax2.legend(loc="upper right")
            fig.tight_layout()
            intraday_path = os.path.join(args.out, f"intraday_{sym}_{name_tag}.png")
            fig.savefig(intraday_path)
            plt.close(fig)

        if plot_kind in ('both','trades') and 'weights_var' in locals() and weights_var is not None:
            trades_path = os.path.join(args.out, f"trades_{sym}_{name_tag}.png")
            plot_trades_intraday(df, weights_var, sym, trades_path, price_alpha=max(0.0, min(1.0, args.price_alpha)), marker_size=max(1, args.marker_size), tz_label=args.tz_label, tz=args.tz)
            plt.close('all')
        # Print the saved paths for visibility
        if intraday_path:
            _log(f"Saved intraday plot: {intraday_path}")
        if trades_path:
            _log(f"Saved trades plot: {trades_path}")
    except Exception as e:
        _log(f"Plotting failed: {e}")

    if not args.hold_grid:
        _log("Intraday backtest stats:")
        print(pd.Series(stats))
    # Stop heartbeat once all outputs are saved/logged
    hb.stop()
    _log(f"Saved outputs to {args.out}")


if __name__ == "__main__":
    main()
