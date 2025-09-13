from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional
import pandas as pd
import time

from influxdb_client import InfluxDBClient
from influxdb_client.client.write_api import SYNCHRONOUS
import warnings
try:
    from influxdb_client.client.warnings import MissingPivotFunction
    warnings.simplefilter("ignore", MissingPivotFunction)
except Exception:
    pass

from .config import InfluxConfig


@dataclass
class InfluxConnector:
    cfg: InfluxConfig

    def client(self) -> InfluxDBClient:
        if not self.cfg.token:
            raise RuntimeError("INFLUXDB_TOKEN not set; export token in environment")
        # Use configured timeout to avoid hanging too long per attempt
        return InfluxDBClient(url=self.cfg.url, token=self.cfg.token, org=self.cfg.org, timeout=self.cfg.timeout_ms)

    def query_df(self, flux: str) -> pd.DataFrame:
        """Query InfluxDB with simple retry + exponential backoff.

        Prints attempt logs to console so a user sees reconnect progress.
        """
        last_err: Optional[Exception] = None
        for attempt in range(1, max(1, int(self.cfg.max_retries)) + 1):
            try:
                with self.client() as c:
                    print(f"[Influx] Query attempt {attempt}/{self.cfg.max_retries}: org={self.cfg.org} url={self.cfg.url}")
                    tables = c.query_api().query_data_frame(org=self.cfg.org, query=flux)
                last_err = None
                break
            except Exception as e:
                last_err = e
                wait = self.cfg.retry_backoff_sec * (2 ** (attempt - 1))
                print(f"[Influx] Attempt {attempt} failed: {e.__class__.__name__}: {e}")
                if attempt < self.cfg.max_retries:
                    print(f"[Influx] Retrying in {wait:.1f}s ...")
                    try:
                        time.sleep(wait)
                    except Exception:
                        pass
                else:
                    print("[Influx] Exhausted retries.")
        if last_err is not None:
            # Re-raise the last error to preserve existing error handling
            raise last_err
        if isinstance(tables, list):
            df = pd.concat(tables, ignore_index=True) if tables else pd.DataFrame()
        else:
            df = tables
        # Normalize timestamp and tags
        if "_time" in df.columns:
            df["_time"] = pd.to_datetime(df["_time"], utc=True)
            df = df.set_index("_time").sort_index()
        return df

    def fetch_force_orders(
        self,
        start: str,
        stop: str,
        measurement: str = "force_orders",
        symbols: Optional[Iterable[str]] = None,
    ) -> pd.DataFrame:
        symbols_filter = "" if not symbols else " or ".join([f'r["symbol"] == "{s}"' for s in symbols])
        sym_clause = f"|> filter(fn: (r) => {symbols_filter})" if symbols_filter else ""
        flux = f"""
        from(bucket: "{self.cfg.bucket}")
          |> range(start: {start}, stop: {stop})
          |> filter(fn: (r) => r["_measurement"] == "{measurement}")
          {sym_clause}
        """
        df = self.query_df(flux)
        return df

    def fetch_klines(
        self,
        start: str,
        stop: str,
        measurement: str = "klines",
        interval: str = "1d",
        symbols: Optional[Iterable[str]] = None,
    ) -> pd.DataFrame:
        symbols_filter = "" if not symbols else " or ".join([f'r["symbol"] == "{s}"' for s in symbols])
        sym_clause = f"|> filter(fn: (r) => {symbols_filter})" if symbols_filter else ""
        flux = f"""
        from(bucket: "{self.cfg.bucket}")
          |> range(start: {start}, stop: {stop})
          |> filter(fn: (r) => r["_measurement"] == "{measurement}")
          |> filter(fn: (r) => r["interval"] == "{interval}")
          {sym_clause}
        """
        df = self.query_df(flux)
        return df
