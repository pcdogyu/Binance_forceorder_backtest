from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional
import pandas as pd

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
        return InfluxDBClient(url=self.cfg.url, token=self.cfg.token, org=self.cfg.org)

    def query_df(self, flux: str) -> pd.DataFrame:
        with self.client() as c:
            tables = c.query_api().query_data_frame(org=self.cfg.org, query=flux)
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
