#!/usr/bin/env python
from __future__ import annotations

import argparse
import sys
import pandas as pd

from src.config import InfluxConfig
import warnings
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
from src.influx_client import InfluxConnector


def parse_args():
    ap = argparse.ArgumentParser(description="Test InfluxDB connection and query a sample of force_orders")
    ap.add_argument("--start", default="-7d", help="Flux range start, e.g., -7d or 2024-01-01")
    ap.add_argument("--stop", default="now()", help="Flux range stop, e.g., now() or 2025-01-01")
    ap.add_argument("--measurement", default="force_orders", help="Measurement to query")
    ap.add_argument("--limit", type=int, default=5, help="Limit rows to fetch for sample output")
    return ap.parse_args()


def main():
    args = parse_args()
    cfg = InfluxConfig()
    print(f"Influx URL: {cfg.url}")
    print(f"Org: {cfg.org}")
    print(f"Bucket: {cfg.bucket}")

    try:
        ic = InfluxConnector(cfg)
        with ic.client() as c:
            ok = getattr(c, "ping", lambda: None)()
            print(f"Ping: {ok}")
            try:
                health = c.health()
                print(f"Health: {getattr(health, 'status', health)}")
            except Exception as e:
                print(f"Health check failed: {e}")

        flux = f"""
        from(bucket: "{cfg.bucket}")
          |> range(start: {args.start}, stop: {args.stop})
          |> filter(fn: (r) => r["_measurement"] == "{args.measurement}")
          |> limit(n: {args.limit})
        """
        df = ic.query_df(flux)
        print(f"Query returned shape: {df.shape}")
        if not df.empty:
            print(df.head(min(10, len(df))).to_string())
        else:
            print("No rows returned in the given time range.")

        return 0
    except Exception as e:
        print(f"Influx test failed: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
