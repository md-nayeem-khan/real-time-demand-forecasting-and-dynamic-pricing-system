"""Where training data comes from: synthetic (dev/CI), Parquet (offline feature store on S3/MinIO),
or ClickHouse (per-minute rollup of the raw event tables)."""

from __future__ import annotations

import pandas as pd

from src.features.regions import load_region_rows
from src.ml.config import TrainConfig
from src.ml.data.synthetic import generate_demand

CLICKHOUSE_MINUTE_SQL = """
WITH
  u AS (
    SELECT toStartOfMinute(event_time) AS ts, region_id, product_type,
           countIf(event_type = 'booking') AS booking_count_1min,
           countIf(event_type = 'search')  AS search_count_1min,
           countIf(event_type = 'cancel')  AS cancel_count_1min
    FROM events_raw FINAL
    WHERE event_time >= %(start)s AND event_time < %(end)s
    GROUP BY ts, region_id, product_type),
  s AS (
    SELECT toStartOfMinute(event_time) AS ts, region_id, product_type,
           uniqExactIf(driver_hash, status = 'available') AS available_drivers,
           uniqExactIf(driver_hash, status = 'busy')      AS busy_drivers
    FROM supply_events_raw FINAL
    WHERE event_time >= %(start)s AND event_time < %(end)s
    GROUP BY ts, region_id, product_type)
SELECT u.ts AS ts, u.region_id AS region_id, u.product_type AS product_type,
       u.booking_count_1min AS demand, u.booking_count_1min, u.search_count_1min, u.cancel_count_1min,
       s.available_drivers, s.busy_drivers
FROM u LEFT JOIN s USING (ts, region_id, product_type)
ORDER BY region_id, ts
"""


def load_clickhouse(settings, start, end) -> pd.DataFrame:
    import clickhouse_connect

    client = clickhouse_connect.get_client(
        host=settings.clickhouse_host,
        port=settings.clickhouse_port,
        username=settings.clickhouse_user,
        password=settings.clickhouse_password,
        database=settings.clickhouse_database,
    )
    df = client.query_df(CLICKHOUSE_MINUTE_SQL, parameters={"start": start, "end": end})
    df["ts"] = pd.to_datetime(df["ts"], utc=True)
    df["utilization_ratio"] = df["busy_drivers"] / (
        df["busy_drivers"] + df["available_drivers"]
    ).clip(lower=1)
    g = df.groupby("region_id", sort=False)
    df["booking_count_5min"] = g["booking_count_1min"].transform(
        lambda s: s.rolling(5, min_periods=1).sum()
    )
    df["search_volume_5min"] = g["search_count_1min"].transform(
        lambda s: s.rolling(5, min_periods=1).sum()
    )
    df["booking_count_15min"] = g["booking_count_1min"].transform(
        lambda s: s.rolling(15, min_periods=1).sum()
    )
    c15 = g["cancel_count_1min"].transform(lambda s: s.rolling(15, min_periods=1).sum())
    df["cancel_rate_15min"] = (c15 / df["booking_count_15min"].clip(lower=1)).clip(upper=1.0)
    for c in ("weather_temp", "traffic_index", "event_score"):
        df[c] = float(
            "nan"
        )  # joined from external_events_raw in a follow-up; XGBoost handles NaN natively
    return df


def load_raw(cfg: TrainConfig, settings=None, start=None, end=None) -> pd.DataFrame:
    if cfg.source == "synthetic":
        return generate_demand(load_region_rows(), days=cfg.days, seed=cfg.seed)
    if cfg.source == "parquet":
        if not cfg.path:
            raise ValueError("--path is required for the parquet source")
        return pd.read_parquet(cfg.path)
    if cfg.source == "clickhouse":
        from src.common.config import get_settings

        return load_clickhouse(settings or get_settings(), start, end)
    raise ValueError(f"unknown source {cfg.source!r}")
