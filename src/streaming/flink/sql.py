"""Flink SQL for the real-time feature job -- generated, pure Python, unit-testable.

Pipelines (all event-time, 30s watermark; 5s for supply, which changes fast):
  supply_realtime  TUMBLE 30s      -> Redis group supply_realtime
  demand_1m        TUMBLE 1 min    -> Redis group demand_1m
  demand_5m        TUMBLE 5 min    -> Redis group demand_5m
  demand_15m       HOP 15m / 1m    -> Redis group demand_15m   (sliding)
  demand-signals   1-min user aggregates WINDOW-LEFT-JOIN 1-min supply aggregates, enriched
                   with region tier -> Kafka topic demand-signals (exactly-once, transactional)

Each Redis pipeline is `INSERT INTO blackhole SELECT write_features('<group>', ...)`: a Python
UDF performs an idempotent, monotonic write (see redis_udf.py). The column list of every
SELECT is asserted against config/features/feature_groups.yaml by tests/unit/test_flink_sql.py,
so the job and the registry cannot drift apart.
"""

from __future__ import annotations

from dataclasses import dataclass

from src.features.registry import FeatureRegistry

WM_DEMAND = 30
WM_SUPPLY = 5

USER_COLS = (
    "event_id STRING, event_type STRING, region_id STRING, product_type STRING, "
    "event_time TIMESTAMP_LTZ(3), ingested_at TIMESTAMP_LTZ(3), user_hash STRING, "
    "idempotency_key STRING, `metadata` MAP<STRING, STRING>"
)
SUPPLY_COLS = (
    "event_id STRING, region_id STRING, product_type STRING, "
    "event_time TIMESTAMP_LTZ(3), ingested_at TIMESTAMP_LTZ(3), driver_hash STRING, "
    "status STRING, idempotency_key STRING, `metadata` MAP<STRING, STRING>"
)

WINDOW_END_MS = "CAST(UNIX_TIMESTAMP(CAST(window_end AS STRING)) * 1000 AS BIGINT)"


@dataclass(frozen=True)
class FeaturePipeline:
    group: str
    select_sql: str  # SELECT <region>, <product>, <window_end_ms>, <features...> FROM ...
    feature_columns: list[str]  # order of the features in the SELECT (after the 3 key columns)


def source_ddl(
    table: str,
    topic: str,
    columns: str,
    watermark_s: int,
    group_id: str,
    bootstrap: str,
    registry_url: str,
) -> str:
    return f"""
CREATE TABLE {table} (
  {columns},
  WATERMARK FOR event_time AS event_time - INTERVAL '{watermark_s}' SECOND
) WITH (
  'connector' = 'kafka',
  'topic' = '{topic}',
  'properties.bootstrap.servers' = '{bootstrap}',
  'properties.group.id' = '{group_id}',
  'properties.isolation.level' = 'read_committed',
  'scan.startup.mode' = 'group-offsets',
  'properties.auto.offset.reset' = 'earliest',
  'format' = 'avro-confluent',
  'avro-confluent.url' = '{registry_url}'
)"""


def _count(cond: str) -> str:
    return f"CAST(SUM(CASE WHEN {cond} THEN 1 ELSE 0 END) AS BIGINT)"


def _tumble(table: str, size: str) -> str:
    return f"TABLE(TUMBLE(TABLE {table}, DESCRIPTOR(event_time), INTERVAL {size}))"


def _hop(table: str, slide: str, size: str) -> str:
    return f"TABLE(HOP(TABLE {table}, DESCRIPTOR(event_time), INTERVAL {slide}, INTERVAL {size}))"


GROUP_BY = "GROUP BY region_id, product_type, window_start, window_end"


def pipelines(registry: FeatureRegistry) -> list[FeaturePipeline]:
    def cols(group: str) -> list[str]:
        return list(registry.groups[group].features)

    return [
        FeaturePipeline(
            "supply_realtime",
            f"""SELECT region_id, product_type, {WINDOW_END_MS} AS window_end_ms,
  CAST(COUNT(DISTINCT CASE WHEN status = 'available' THEN driver_hash END) AS BIGINT) AS available_drivers,
  CAST(COUNT(DISTINCT CASE WHEN status = 'busy' THEN driver_hash END) AS BIGINT) AS busy_drivers,
  CAST(CASE WHEN COUNT(DISTINCT CASE WHEN status IN ('available','busy') THEN driver_hash END) = 0 THEN 0.0
       ELSE CAST(COUNT(DISTINCT CASE WHEN status = 'busy' THEN driver_hash END) AS DOUBLE)
            / COUNT(DISTINCT CASE WHEN status IN ('available','busy') THEN driver_hash END) END AS DOUBLE) AS utilization_ratio
FROM {_tumble("supply_events", "'30' SECOND")}
{GROUP_BY}""",
            cols("supply_realtime"),
        ),
        FeaturePipeline(
            "demand_1m",
            f"""SELECT region_id, product_type, {WINDOW_END_MS} AS window_end_ms,
  {_count("event_type = 'booking'")} AS booking_count_1min,
  {_count("event_type = 'search'")} AS search_count_1min,
  {_count("event_type = 'cancel'")} AS cancel_count_1min
FROM {_tumble("user_events", "'1' MINUTE")}
{GROUP_BY}""",
            cols("demand_1m"),
        ),
        FeaturePipeline(
            "demand_5m",
            f"""SELECT region_id, product_type, {WINDOW_END_MS} AS window_end_ms,
  {_count("event_type = 'search'")} AS search_volume_5min,
  {_count("event_type = 'booking'")} AS booking_count_5min
FROM {_tumble("user_events", "'5' MINUTE")}
{GROUP_BY}""",
            cols("demand_5m"),
        ),
        FeaturePipeline(
            "demand_15m",
            f"""SELECT region_id, product_type, {WINDOW_END_MS} AS window_end_ms,
  CAST(CASE WHEN SUM(CASE WHEN event_type = 'booking' THEN 1 ELSE 0 END) = 0
            THEN (CASE WHEN SUM(CASE WHEN event_type = 'cancel' THEN 1 ELSE 0 END) = 0 THEN 0.0 ELSE 1.0 END)
            ELSE CASE WHEN CAST(SUM(CASE WHEN event_type = 'cancel' THEN 1 ELSE 0 END) AS DOUBLE)
                           / SUM(CASE WHEN event_type = 'booking' THEN 1 ELSE 0 END) > 1.0 THEN 1.0
                      ELSE CAST(SUM(CASE WHEN event_type = 'cancel' THEN 1 ELSE 0 END) AS DOUBLE)
                           / SUM(CASE WHEN event_type = 'booking' THEN 1 ELSE 0 END) END END AS DOUBLE) AS cancel_rate_15min,
  {_count("event_type = 'booking'")} AS booking_count_15min
FROM {_hop("user_events", "'1' MINUTE", "'15' MINUTE")}
{GROUP_BY}""",
            cols("demand_15m"),
        ),
    ]


def region_tier_case(region_tiers: dict[str, str], col: str = "region_id") -> str:
    """Region enrichment as a pure projection (no join state): unknown regions -> 'standard'."""
    whens = " ".join(f"WHEN '{r}' THEN '{t}'" for r, t in sorted(region_tiers.items()))
    return f"CASE {col} {whens} ELSE 'standard' END" if whens else "'standard'"


def demand_signals_sql(region_tiers: dict[str, str]) -> str:
    """1-min user aggregates window-joined with 1-min supply aggregates -> demand-signals."""
    return f"""SELECT
  d.region_id, d.product_type, d.window_start, d.window_end,
  d.booking_count, d.search_count, d.cancel_count,
  COALESCE(s.available_drivers, CAST(0 AS BIGINT)) AS available_drivers,
  COALESCE(s.busy_drivers, CAST(0 AS BIGINT)) AS busy_drivers,
  CAST(d.booking_count AS DOUBLE) / CASE WHEN COALESCE(s.available_drivers, CAST(0 AS BIGINT)) < 1
                                         THEN CAST(1 AS BIGINT) ELSE s.available_drivers END AS supply_demand_ratio,
  {region_tier_case(region_tiers, "d.region_id")} AS region_tier
FROM (
  SELECT region_id, product_type, window_start, window_end,
    {_count("event_type = 'booking'")} AS booking_count,
    {_count("event_type = 'search'")} AS search_count,
    {_count("event_type = 'cancel'")} AS cancel_count
  FROM {_tumble("user_events", "'1' MINUTE")}
  {GROUP_BY}
) d
LEFT JOIN (
  SELECT region_id, product_type, window_start, window_end,
    CAST(COUNT(DISTINCT CASE WHEN status = 'available' THEN driver_hash END) AS BIGINT) AS available_drivers,
    CAST(COUNT(DISTINCT CASE WHEN status = 'busy' THEN driver_hash END) AS BIGINT) AS busy_drivers
  FROM {_tumble("supply_events", "'1' MINUTE")}
  {GROUP_BY}
) s
ON d.region_id = s.region_id AND d.product_type = s.product_type
   AND d.window_start = s.window_start AND d.window_end = s.window_end"""


def demand_signals_sink_ddl(
    bootstrap: str, registry_url: str, topic: str = "demand-signals"
) -> str:
    return f"""
CREATE TABLE demand_signals_sink (
  region_id STRING, product_type STRING, window_start TIMESTAMP_LTZ(3), window_end TIMESTAMP_LTZ(3),
  booking_count BIGINT, search_count BIGINT, cancel_count BIGINT,
  available_drivers BIGINT, busy_drivers BIGINT, supply_demand_ratio DOUBLE, region_tier STRING
) WITH (
  'connector' = 'kafka',
  'topic' = '{topic}',
  'properties.bootstrap.servers' = '{bootstrap}',
  'properties.transaction.timeout.ms' = '900000',
  'key.format' = 'raw',
  'key.fields' = 'region_id',
  'value.format' = 'avro-confluent',
  'value.avro-confluent.url' = '{registry_url}',
  'sink.delivery-guarantee' = 'exactly-once',
  'sink.transactional-id-prefix' = 'flink-demand-signals',
  'sink.partitioner' = 'default'
)"""


BLACKHOLE_DDL = "CREATE TABLE redis_sink (written INT) WITH ('connector' = 'blackhole')"


def redis_insert(p: FeaturePipeline) -> str:
    args = ", ".join(
        ["'" + p.group + "'", "region_id", "product_type", "window_end_ms", *p.feature_columns]
    )
    return f"INSERT INTO redis_sink SELECT write_features({args}) FROM ({p.select_sql}) AS t"
