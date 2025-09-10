#!/usr/bin/env python
from __future__ import annotations

import argparse
import os
import pandas as pd

from src.prices import fetch_klines_from_binance, save_prices_to_sqlite
import warnings
try:
    from urllib3.exceptions import NotOpenSSLWarning
    warnings.simplefilter("ignore", NotOpenSSLWarning)
except Exception:
    pass


def parse_args():
    ap = argparse.ArgumentParser(description="Fetch Binance klines and store into local SQLite DB")
    ap.add_argument("--symbols", required=True, help="Comma-separated symbols, e.g., BTCUSDT,ETHUSDT")
    ap.add_argument("--interval", default="1m", help="Kline interval, e.g., 1m, 5m, 1h, 1d")
    ap.add_argument("--start", required=True, help="Start time, e.g., 2024-01-01 or 2024-01-01T00:00:00Z")
    ap.add_argument("--end", default=None, help="End time, e.g., 2024-02-01 or now")
    ap.add_argument("--db", default="data/prices.sqlite")
    ap.add_argument("--table", default="klines")
    ap.add_argument("--out-csv-dir", default=None, help="Optional directory to also dump CSV per symbol")
    ap.add_argument("--chunk-hours", type=int, default=0, help="Split the time window into chunks of N hours to reduce API timeouts (0=off)")
    return ap.parse_args()


def main():
    args = parse_args()
    os.makedirs(os.path.dirname(args.db), exist_ok=True)
    if args.out_csv_dir:
        os.makedirs(args.out_csv_dir, exist_ok=True)

    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    total = 0
    for sym in symbols:
        print(f"Fetching {sym} {args.interval} from {args.start} to {args.end or 'now'} ...")
        df = fetch_klines_from_binance(sym, args.interval, start=args.start, end=args.end, chunk_hours=args.chunk_hours)
        if df.empty:
            print(f"No data for {sym}")
            continue
        save_prices_to_sqlite(df, db_path=args.db, table=args.table, interval=args.interval)
        if args.out_csv_dir:
            p = os.path.join(args.out_csv_dir, f"{sym}.csv")
            df.to_csv(p, index=False)
        print(f"Saved {len(df)} rows for {sym}")
        total += len(df)
    print(f"Done. Total rows: {total}. DB: {args.db}")


if __name__ == "__main__":
    main()
