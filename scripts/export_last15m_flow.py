#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
from datetime import datetime
try:
    from zoneinfo import ZoneInfo
except Exception:  # Python <3.9 fallback (unlikely here)
    ZoneInfo = None
import pandas as pd
import numpy as np

from src.config import InfluxConfig
from src.influx_client import InfluxConnector
from src.intraday import build_minute_orderflow


def parse_args():
    ap = argparse.ArgumentParser(description="Export last-N minutes net_flow_usd table from InfluxDB")
    # Default改为最近1分钟；也支持位置参数 minutes 覆盖
    ap.add_argument("--start", default="-1m", help="Flux start, e.g. -1m/-30m or 2025-01-01T00:00:00Z")
    ap.add_argument("--end", default="now()", help="Flux stop, e.g. now() or 2025-01-01T00:15:00Z")
    ap.add_argument("--symbols", default="BTCUSDT", help="Comma-separated symbols, e.g. BTCUSDT,ETHUSDT")
    ap.add_argument("--measurement", default="force_orders", help="Influx measurement name")
    ap.add_argument("--out", default="auto", help="Output target: 'auto' uses directory naming output_<coin>_netflow_YYYYMMDD-HHMM; a directory path saves CSV inside; a .csv path saves directly")
    ap.add_argument("--include-total", action="store_true", help="Append TOTAL column summing across symbols")
    ap.add_argument("--tz", default="Asia/Shanghai", help="Timezone for output index (e.g., Asia/Shanghai for UTC+8)")
    ap.add_argument("minutes", nargs="?", type=int, default=None, help="Optional: fetch last <minutes> instead of --start")
    return ap.parse_args()


def main():
    args = parse_args()
    symbols = [s.strip() for s in str(args.symbols).split(',') if s.strip()]
    # Resolve window: positional minutes overrides --start
    start = f"-{int(args.minutes)}m" if args.minutes is not None else args.start
    ic = InfluxConnector(InfluxConfig())
    print(f"[export_last15m_flow] Fetching 1m orderflow: symbols={symbols}, start={start}, end={args.end}, measurement={args.measurement}")
    # Use raw to构建 BUY/SELL 金额与净额
    raw = ic.fetch_force_orders(start=start, stop=args.end, measurement=args.measurement, symbols=symbols)
    if raw is None or len(raw) == 0:
        raise SystemExit("No data in the specified time range.")
    df = raw.reset_index().rename(columns={"_time": "ts"})
    df["ts"] = pd.to_datetime(df.get("ts"), utc=True)
    # 若为 tidy 格式，展开字段
    if {"_field", "_value"}.issubset(df.columns):
        df = df.pivot_table(index=["ts", "symbol", "side"], columns="_field", values="_value", aggfunc="last").reset_index()
    # 推导金额（与 src.intraday._derive_amount_usd 同口径）
    amt = None
    for c in ["usd", "quoteQty", "quote_qty", "notional", "amount_usd"]:
        if c in df.columns:
            amt = pd.to_numeric(df[c], errors="coerce")
            break
    if amt is None:
        price_col = None
        for c in ["avg_price", "price"]:
            if c in df.columns:
                price_col = c
                break
        qty_col = None
        for c in ["quantity", "cum_qty", "last_qty", "qty"]:
            if c in df.columns:
                qty_col = c
                break
        if price_col and qty_col:
            amt = pd.to_numeric(df[price_col], errors="coerce") * pd.to_numeric(df[qty_col], errors="coerce")
        else:
            raise SystemExit("Unable to derive USD notional from order flow (need usd/quoteQty/notional or price*quantity)")
    if "side" not in df.columns:
        raise SystemExit("Order flow missing 'side' column; cannot split BUY/SELL")
    side = df["side"].astype(str).str.upper()
    df["minute"] = df["ts"].dt.floor("min")
    # 汇总分钟×币对×方向的美元金额
    g = df.groupby(["minute", "symbol", side])  # side 参与 groupby
    agg = df.assign(amount_usd=amt).groupby(["minute", "symbol", "side"], as_index=False)["amount_usd"].sum()
    # 透视出 BUY/SELL 列
    wide = agg.pivot_table(index=["minute", "symbol"], columns="side", values="amount_usd", aggfunc="sum").fillna(0.0)
    # 兼容缺列
    for col in ("BUY", "SELL"):
        if col not in wide.columns:
            wide[col] = 0.0
    wide = wide.sort_index()
    # 生成多张宽表：每张表列为各 symbol
    buy_w = wide["BUY"].unstack("symbol").sort_index().fillna(0.0)
    sell_w = wide["SELL"].unstack("symbol").sort_index().fillna(0.0)
    net_w = buy_w - sell_w
    if df.empty:
        raise SystemExit("No data in the specified time range.")

    # 拼装导出表：为每个 symbol 输出三列（空单爆仓金额BUY / 多单爆仓金额SELL / 净爆仓）
    def _flatten(df_src: pd.DataFrame, suffix: str) -> pd.DataFrame:
        cols = {c: f"{c}_{suffix}" for c in df_src.columns}
        out = df_src.rename(columns=cols)
        return out
    table = pd.DataFrame(index=net_w.index)
    table = table.join(_flatten(buy_w, "空单爆仓金额(BUY)"), how="left")
    table = table.join(_flatten(sell_w, "多单爆仓金额(SELL)"), how="left")
    table = table.join(_flatten(net_w, "净爆仓金额(BUY-SELL)"), how="left")
    if args.include_total:
        table["TOTAL_空单爆仓金额(BUY)"] = buy_w.sum(axis=1)
        table["TOTAL_多单爆仓金额(SELL)"] = sell_w.sum(axis=1)
        table["TOTAL_净爆仓金额(BUY-SELL)"] = net_w.sum(axis=1)

    # Convert index timezone to desired output tz (default Asia/Shanghai, i.e., UTC+8)
    try:
        idx = table.index
        if getattr(idx, 'tz', None) is None:
            idx = idx.tz_localize('UTC')
        table.index = idx.tz_convert(args.tz)
    except Exception:
        pass

    # Prepare output directory and path
    coin = symbols[0] if symbols else 'multi'
    try:
        tzinfo = ZoneInfo(args.tz) if ZoneInfo else None
    except Exception:
        tzinfo = None
    ts_dir = datetime.now(tzinfo).strftime('%Y%m%d-%H%M') if tzinfo else datetime.now().strftime('%Y%m%d-%H%M')
    if args.out.lower() == "auto":
        out_dir = f"output_{coin}_netflow_{ts_dir}"
        os.makedirs(out_dir, exist_ok=True)
        out_path = os.path.join(out_dir, "net_flow_usd.csv")
    else:
        target = args.out
        # If it's an existing dir or ends with path sep, save inside with default name
        if target.endswith(os.sep) or os.path.isdir(target):
            os.makedirs(target, exist_ok=True)
            out_path = os.path.join(target, "net_flow_usd.csv")
        else:
            # If looks like a CSV file path, use directly; otherwise create dir and put default file
            if os.path.splitext(target)[1].lower() == ".csv":
                os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
                out_path = target
            else:
                os.makedirs(target, exist_ok=True)
                out_path = os.path.join(target, "net_flow_usd.csv")

    # Save with RFC3339-like timestamp formatting (pandas will keep timezone-aware index)
    table.to_csv(out_path, index_label="ts")
    print(f"[export_last15m_flow] Saved: {out_path}")
    try:
        print(f"Preview (full window, tz={args.tz}):")
        # 打印所有分钟记录（如果列很多，可自行筛选）
        pd.set_option('display.max_rows', None)
        pd.set_option('display.width', 200)
        print(table)
    except Exception:
        pass


if __name__ == "__main__":
    main()
