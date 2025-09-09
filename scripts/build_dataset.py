#!/usr/bin/env python
from __future__ import annotations

import argparse
import os
import pandas as pd

from src.config import InfluxConfig, RuntimeConfig
from src.influx_client import InfluxConnector
from src.etl import ETLParams, build_daily_dataset


def parse_args():
    ap = argparse.ArgumentParser(description="Build daily dataset from InfluxDB force orders + prices")
    ap.add_argument("--start", required=True, help="Start time (e.g., 2024-01-01)")
    ap.add_argument("--end", required=True, help="End time (e.g., 2025-01-01)")
    ap.add_argument("--symbols", required=True, help="Comma-separated symbols, e.g., BTCUSDT,ETHUSDT")
    ap.add_argument("--liq-threshold", type=float, default=50_000.0, help="USD threshold for big liquidations")
    ap.add_argument("--kline-source", choices=["influx", "csv"], default="influx")
    ap.add_argument("--kline-measurement", default="klines")
    ap.add_argument("--kline-interval", default="1d")
    ap.add_argument("--csv-price-dir", default="data/prices")
    ap.add_argument("--out", default="data/daily_dataset.parquet")
    return ap.parse_args()


def main():
    args = parse_args()
    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]

    etl = ETLParams(
        liq_threshold_usd=args.liq_threshold,
        kline_source=args.kline_source,
        kline_measurement=args.kline_measurement,
        kline_interval=args.kline_interval,
        csv_price_dir=args.csv_price_dir,
    )
    runtime = RuntimeConfig()
    # Influx is required to pull force orders; create connector unconditionally
    ic = InfluxConnector(InfluxConfig())

    df = build_daily_dataset(
        ic=ic,
        start=args.start,
        stop=args.end,
        symbols=symbols,
        etl=etl,
        runtime=runtime,
    )

    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    df.reset_index().to_parquet(args.out, index=False)
    print(f"Saved dataset: {args.out} rows={len(df)}")


if __name__ == "__main__":
    main()
