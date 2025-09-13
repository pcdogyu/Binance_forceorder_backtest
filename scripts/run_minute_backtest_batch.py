#!/usr/bin/env python
from __future__ import annotations

import argparse
import os
import re
import subprocess
from typing import List


def parse_list(txt: str, cast):
    parts = re.split(r"[\s,;，、]+", txt.strip()) if isinstance(txt, str) else []
    out = []
    for p in parts:
        if not p:
            continue
        try:
            out.append(cast(p))
        except Exception:
            pass
    # de-dup preserve order
    return list(dict.fromkeys(out))


def gen_thresholds(start: float, end: float, step_pct: float) -> List[int]:
    vals: List[int] = []
    x = float(start)
    while x <= end * (1 + 1e-12):
        vals.append(int(round(x)))
        x *= 1.0 + (step_pct / 100.0)
        if step_pct <= 0:
            break
    return vals

def gen_thresholds_abs(start: float, end: float, step_abs: float) -> List[int]:
    vals: List[int] = []
    x = float(start)
    step = float(step_abs)
    # If step is zero, return just the start rounded
    if step == 0:
        return [int(round(x))]
    # Ensure step direction matches start->end
    if end > start and step < 0:
        step = abs(step)
    if end < start and step > 0:
        step = -abs(step)
    # Increase or decrease until reaching end (inclusive with small epsilon)
    if step > 0:
        while x <= end + 1e-12:
            vals.append(int(round(x)))
            x += step
    else:
        while x >= end - 1e-12:
            vals.append(int(round(x)))
            x += step
    return vals


def parse_args():
    ap = argparse.ArgumentParser(description="Batch wrapper for run_minute_backtest.py")
    ap.add_argument("--symbols", help="Comma-separated symbols, e.g., BTCUSDT,ETHUSDT")
    ap.add_argument("--days", type=int, default=30, help="Backtest lookback days (integer). Ignored when --lookback is provided.")
    ap.add_argument("--lookback", default=None, help="Flux lookback for start, e.g., -6h, -2d, 2025-01-01. Overrides --days.")
    # liquidation side mapping: long_liq(SELL dominant)->prefer short; short_liq(BUY dominant)->prefer long
    ap.add_argument("--side", choices=["long_liq", "short_liq", "both"], default="both",
                    help="Which liquidation side you focus on: long_liq(SELL), short_liq(BUY), or both")
    ap.add_argument("--position", choices=["auto", "long", "short", "both"], default="auto",
                    help="Positioning: auto(derive from --side), or force long/short/both")
    ap.add_argument("--signal-sign", choices=["+","-","both"], default=None,
                    help="Threshold sign semantics: '+'=多单爆仓(SELL 主导, long_liq), '-'=空单爆仓(BUY 主导, short_liq), 'both'=两侧")
    ap.add_argument("--on-long-liq", choices=["long","short","none"], default=None,
                    help="当空单爆仓(BUY 主导, 仅使用 net_flow_usd>0 且幅度>=|阈值|)时的动作；如未提供将交互式询问")
    ap.add_argument("--on-short-liq", choices=["long","short","none"], default=None,
                    help="当多单爆仓(SELL 主导, 仅使用 net_flow_usd<0 且幅度>=|阈值|)时的动作；如未提供将交互式询问")

    # thresholds
    ap.add_argument("--thr-start", type=float, default=5000, help="Threshold start (USD)")
    ap.add_argument("--thr-end", type=float, default=100000, help="Threshold end (USD)")
    ap.add_argument("--thr-mode", choices=["pct","abs"], default=None,
                    help="阈值步进方式：pct=按百分比等比增长，abs=按固定间隔增长；留空则交互式选择")
    ap.add_argument("--thr-step-pct", type=float, default=5.0, help="pct 模式的步长%，例 5 表示每步 +5%")
    ap.add_argument("--thr-step-abs", type=float, default=5000.0, help="abs 模式的步长美元")
    ap.add_argument("--threshold-grid", default=None, help="显式阈值列表，设置后覆盖 start/end/step 配置")

    # holds
    ap.add_argument("--hold-grid", default=None,
                    help="Hold minutes grid list. 若省略，会交互式询问最小/最大/间隔(分钟)")
    ap.add_argument("--fees-bps", type=float, default=5.0)

    # plotting defaults (heatmap run)
    # If neither --metric nor --metrics is provided, the inner runner
    # will default to generating both cum_return and sharpe heatmaps.
    ap.add_argument("--metric", default=None, help="Single metric to plot (overridden by --metrics)")
    ap.add_argument("--metrics", default=None, help="Comma-separated metrics to plot, e.g. cum_return,sharpe")
    ap.add_argument("--color-scheme", default="retsharpe")
    ap.add_argument("--center-zero", action="store_true")
    ap.add_argument("--symmetric-zero", action="store_true")
    ap.add_argument("--fig-w", type=float, default=20.0)
    ap.add_argument("--fig-h", type=float, default=10.0)
    ap.add_argument("--xtick-step", type=int, default=2)
    ap.add_argument("--min-active-minutes", type=int, default=1)

    # single-run plot options
    ap.add_argument("--plot-kind", choices=["both", "trades", "intraday", "none"], default="both")
    ap.add_argument("--price-alpha", type=float, default=0.9)
    ap.add_argument("--marker-size", type=int, default=80)

    ap.add_argument("--out", default="auto")
    ap.add_argument("--progress", action="store_true")
    # debug default ON; allow --no-debug to turn off
    ap.add_argument("--debug", action="store_true", default=True, help="默认打开调试日志；使用 --no-debug 关闭")
    ap.add_argument("--no-debug", action="store_false", dest="debug")
    return ap.parse_args()


def main():
    args = parse_args()

    # interactive prompts if missing
    if args.symbols:
        symbols = args.symbols
    else:
        inp = input("请输入币对（逗号分隔，例如 BTCUSDT,ETHUSDT）[默认 BTCUSDT]: ").strip()
        symbols = inp or "BTCUSDT"
    symbols_list = parse_list(symbols, str)

    # decide only-long/only-short based on side/position (legacy)
    only_long = False
    only_short = False
    if args.position == "long":
        only_long = True
    elif args.position == "short":
        only_short = True
    elif args.position == "auto":
        if args.side == "short_liq":  # BUY dominant -> 看多
            only_long = True
        elif args.side == "long_liq":  # SELL dominant -> 看空
            only_short = True
        # both -> do nothing

    # Interactive mapping for liquidation side and action
    # Step 1: choose sign(s)
    if args.signal_sign:
        sign_choice = args.signal_sign
    else:
        # 先展示说明，再提示输入
        print("说明: 阈值可以输入正数或负数，程序会按符号自动取正/负并比较：")
        print("  '+' → 仅使用 net_flow_usd>0 的样本，触发条件：净爆仓幅度 >= |阈值| (空单爆仓/BUY 主导)")
        print("  '-' → 仅使用 net_flow_usd<0 的样本，触发条件：净爆仓幅度 >= |阈值| (多单爆仓/SELL 主导)")
        # Note: '+'=空单爆仓(BUY 主导), '-'=多单爆仓(SELL 主导)
        sign_choice = input("阈值符号选择 [+/-/both，默认 +]（+ 表示空单爆仓，- 表示多单爆仓）: ").strip() or "+"
    sign_choice = sign_choice if sign_choice in ['+','-','both'] else '+'
    # Step 2: choose actions per included side (unless 'both')
    on_long_liq = args.on_long_liq
    on_short_liq = args.on_short_liq
    if sign_choice == 'both':
        # 不再询问动作；批处理会自动展开四种组合
        print("已选择 both，将自动生成：空单爆仓开多/开空，多单爆仓开多/开空 四种组合，不再询问动作。")
        on_long_liq = None
        on_short_liq = None
    else:
        # 询问空/多侧动作
        if sign_choice == '+' and on_long_liq is None:
            x = input("空单爆仓(BUY主导)触发时动作 [long/short/none，默认 short]（long=开多, short=开空, none=不交易）: ").strip().lower() or 'short'
            if x not in ['long','short','none']:
                x = 'short'
            on_long_liq = x
        if sign_choice == '-' and on_short_liq is None:
            y = input("多单爆仓(SELL主导)触发时动作 [long/short/none，默认 short]（long=开多, short=开空, none=不交易）: ").strip().lower() or 'short'
            if y not in ['long','short','none']:
                y = 'short'
            on_short_liq = y
    # If user chose only one sign, disable the other side
    if sign_choice == '+':
        # 仅多单爆仓侧生效
        on_short_liq = 'none'
    elif sign_choice == '-':
        # 仅空单爆仓侧生效
        on_long_liq = 'none'
    # Step 3: choose position filter (only ask when position is 'auto')
    if args.position == 'auto':
        pos_inp = input("只做多/只做空/多空都做 [long/short/both，默认 both]（long=仅做多, short=仅做空, both=都做）: ").strip().lower() or 'both'
        if pos_inp == 'long':
            only_long, only_short = True, False
        elif pos_inp == 'short':
            only_long, only_short = False, True
        else:
            only_long, only_short = False, False

    # thresholds
    if args.threshold_grid:
        thr_vals = parse_list(args.threshold_grid, float)
    else:
        # 交互式：阈值起始/结束 + 步进方式（百分比或固定间隔）
        try:
            s = input(f"阈值起始(USD) [默认 {int(args.thr_start)}]（可正可负，最终按符号比较）: ").strip()
            if s:
                args.thr_start = float(s)
            s = input(f"阈值结束(USD) [默认 {int(args.thr_end)}]（可正可负，最终按符号比较）: ").strip()
            if s:
                args.thr_end = float(s)
            mode = args.thr_mode or input("阈值步进方式 [pct/abs，默认 pct]（pct=百分比，abs=固定间隔）: ").strip().lower() or 'pct'
            if mode not in ('pct','abs'):
                mode = 'pct'
            args.thr_mode = mode
            if mode == 'pct':
                s = input(f"阈值步长(百分比) [默认 {args.thr_step_pct}%]（按等比递增）: ").strip()
                if s:
                    args.thr_step_pct = float(s)
                # Generate thresholds on absolute magnitudes to avoid negative growth loops,
                # then apply sign later based on sign_choice
                start_abs = abs(float(args.thr_start))
                end_abs = abs(float(args.thr_end))
                if start_abs > end_abs:
                    start_abs, end_abs = end_abs, start_abs
                if args.thr_step_pct is None or args.thr_step_pct <= 0:
                    args.thr_step_pct = 5.0
                thr_vals = gen_thresholds(start_abs, end_abs, args.thr_step_pct)
            else:
                s = input(f"阈值间隔(USD) [默认 {int(args.thr_step_abs)}]（固定间隔，符号可正可负）: ").strip()
                if s:
                    args.thr_step_abs = float(s)
                # Normalize to absolute domain for generation; sign applied after
                start_abs = abs(float(args.thr_start))
                end_abs = abs(float(args.thr_end))
                if start_abs > end_abs:
                    start_abs, end_abs = end_abs, start_abs
                step_abs = abs(float(args.thr_step_abs)) if args.thr_step_abs else 5000.0
                thr_vals = gen_thresholds_abs(start_abs, end_abs, step_abs)
        except Exception:
            # 回退到百分比方式
            start_abs = abs(float(args.thr_start))
            end_abs = abs(float(args.thr_end))
            if start_abs > end_abs:
                start_abs, end_abs = end_abs, start_abs
            step_pct = args.thr_step_pct if args.thr_step_pct and args.thr_step_pct > 0 else 5.0
            thr_vals = gen_thresholds(start_abs, end_abs, step_pct)
    # Normalize threshold list by selected sign for clearer intent
    if sign_choice == '-':
        thr_vals = [-abs(float(x)) for x in thr_vals]
    elif sign_choice == '+':
        thr_vals = [abs(float(x)) for x in thr_vals]
    thr_grid_str = ",".join(str(int(float(x))) for x in thr_vals)

    if args.hold_grid is None:
        # 交互式询问持仓分钟最小/最大/间隔（宽松解析，容忍如“420...”输入）
        def _parse_int_loose(s: str, default: int) -> int:
            s = (s or "").strip()
            if not s:
                return default
            try:
                return int(s)
            except Exception:
                m = re.search(r"-?\d+", s)
                return int(m.group(0)) if m else default

        try:
            smin = input("持仓最小分钟 [默认 1]: ").strip()
            hmin = _parse_int_loose(smin, 1)
            smax = input("持仓最大分钟 [默认 480]: ").strip()
            hmax = _parse_int_loose(smax, 480)
            sstep = input("持仓间隔分钟 [默认 5]: ").strip()
            hstep = _parse_int_loose(sstep, 5)

            # 基本校验与修正
            if hmin < 1:
                hmin = 1
            if hstep <= 0:
                hstep = 5
            if hmax < hmin:
                hmax = hmin

            hold_vals = list(range(hmin, hmax + 1, hstep))
            if not hold_vals:
                # 兜底：生成一个单点网格
                hold_vals = [hmin]
        except Exception:
            # 回退默认网格（扩展至 480 分钟）
            hold_vals = [1,2,3,4,5,10,15,20,25,30,45,60,90,120,180,240,300,360,420,480]
    else:
        hold_vals = parse_list(args.hold_grid, int)
    hold_grid_str = ",".join(str(x) for x in hold_vals)

    def build_base_cmd():
        # Resolve start string: prefer lookback, otherwise days
        start_str = args.lookback if args.lookback else f"-{int(args.days)}d"
        c = [
            "python3", "-m", "scripts.run_minute_backtest",
            f"--start={start_str}",
            "--symbols", ",".join(symbols_list),
            f"--threshold-grid={thr_grid_str}",
            f"--hold-grid={hold_grid_str}",
            "--fees-bps", str(args.fees_bps),
            # metrics passed below (prefer --metrics)
            "--color-scheme", args.color_scheme,
            "--fig-w", str(args.fig_w),
            "--fig-h", str(args.fig_h),
            "--xtick-step", str(args.xtick_step),
            "--min-active-minutes", str(args.min_active_minutes),
            "--out", args.out,
            "--plot-symbol", symbols_list[0],
        ]
        # Prefer multi-metric if provided; otherwise pass single metric; otherwise rely on inner default (cum_return+sharpe)
        if args.metrics:
            c += ["--metrics", args.metrics]
        elif args.metric:
            c += ["--metric", args.metric]
        if args.debug:
            c.append("--debug")
        if args.center_zero:
            c.append("--center-zero")
        if args.symmetric_zero:
            c.append("--symmetric-zero")
        if args.progress:
            c.append("--progress")
        if only_long:
            c.append("--only-long")
        if only_short:
            c.append("--only-short")
        # plotting prefs for single-run outputs (if later used)
        c += ["--plot-kind", args.plot_kind, "--price-alpha", str(args.price_alpha), "--marker-size", str(args.marker_size)]
        return c

    env = os.environ.copy(); env['PYTHONPATH'] = os.getcwd()

    if sign_choice == 'both':
        # Expand to four runs: 多单爆仓开多/开空，空单爆仓开多/开空
        combos = [
            ('+', 'long', None),   # 空单爆仓(BUY) 开多
            ('+', 'short', None),  # 空单爆仓(BUY) 开空
            ('-', None, 'long'),   # 多单爆仓(SELL) 开多
            ('-', None, 'short'),  # 多单爆仓(SELL) 开空
        ]
        for sgn, act_plus, act_minus in combos:
            cmd = build_base_cmd()
            cmd += [f"--threshold-sign={sgn}"]
            # Disable the other side explicitly with 'none'
            if sgn == '+':
                cmd += ["--on-long-liq", act_plus or 'none', "--on-short-liq", 'none']
            else:
                cmd += ["--on-long-liq", 'none', "--on-short-liq", act_minus or 'none']
            print("Running:", " ".join(cmd))
            subprocess.run(cmd, check=False, env=env)
    else:
        # Single run for selected sign
        cmd = build_base_cmd()
        cmd += [f"--threshold-sign={sign_choice}"]
        if on_long_liq is not None:
            cmd += ["--on-long-liq", on_long_liq]
        if on_short_liq is not None:
            cmd += ["--on-short-liq", on_short_liq]
        print("Running:", " ".join(cmd))
        subprocess.run(cmd, check=False, env=env)


if __name__ == "__main__":
    main()
