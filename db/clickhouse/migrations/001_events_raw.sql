-- Raw event tables (fed by Kafka Connect from user-events / supply-events / external-events).
--
-- ReplacingMergeTree(ingested_at) keyed on (..., event_id): the pipeline is
-- at-least-once, so a replayed event inserts the same sorting key again and is
-- collapsed at merge time -> effectively-once storage. Query with FINAL (or
-- argMax) when exact counts matter; dashboards tolerate the brief overlap.
-- Partition = day so the 90-day TTL drops whole parts (ttl_only_drop_parts) -- no row-level rewrites.
-- LowCardinality + Delta/ZSTD codecs: ~10:1 compression, matching the capacity plan.

CREATE TABLE IF NOT EXISTS events_raw
(
    event_id         String CODEC(ZSTD(3)),
    event_type       LowCardinality(String),
    region_id        LowCardinality(String),
    product_type     LowCardinality(String),
    event_time       DateTime64(3, 'UTC') CODEC(Delta, ZSTD(1)),
    ingested_at      DateTime64(3, 'UTC') CODEC(Delta, ZSTD(1)),
    user_hash        String CODEC(ZSTD(3)),
    idempotency_key  Nullable(String) CODEC(ZSTD(3)),
    metadata         Map(String, String) CODEC(ZSTD(3))
)
ENGINE = ReplacingMergeTree(ingested_at)
PARTITION BY toYYYYMMDD(event_time)
ORDER BY (region_id, event_type, event_time, event_id)
TTL toDateTime(event_time) + INTERVAL 90 DAY
SETTINGS index_granularity = 8192, ttl_only_drop_parts = 1;

CREATE TABLE IF NOT EXISTS supply_events_raw
(
    event_id         String CODEC(ZSTD(3)),
    region_id        LowCardinality(String),
    product_type     LowCardinality(String),
    event_time       DateTime64(3, 'UTC') CODEC(Delta, ZSTD(1)),
    ingested_at      DateTime64(3, 'UTC') CODEC(Delta, ZSTD(1)),
    driver_hash      String CODEC(ZSTD(3)),
    status           LowCardinality(String),
    idempotency_key  Nullable(String) CODEC(ZSTD(3)),
    metadata         Map(String, String) CODEC(ZSTD(3))
)
ENGINE = ReplacingMergeTree(ingested_at)
PARTITION BY toYYYYMMDD(event_time)
ORDER BY (region_id, status, event_time, event_id)
TTL toDateTime(event_time) + INTERVAL 90 DAY
SETTINGS index_granularity = 8192, ttl_only_drop_parts = 1;

CREATE TABLE IF NOT EXISTS external_events_raw
(
    event_id         String CODEC(ZSTD(3)),
    region_id        LowCardinality(String),
    kind             LowCardinality(String),
    event_time       DateTime64(3, 'UTC') CODEC(Delta, ZSTD(1)),
    ingested_at      DateTime64(3, 'UTC') CODEC(Delta, ZSTD(1)),
    value            Float64 CODEC(Gorilla, ZSTD(1)),
    idempotency_key  Nullable(String) CODEC(ZSTD(3)),
    metadata         Map(String, String) CODEC(ZSTD(3))
)
ENGINE = ReplacingMergeTree(ingested_at)
PARTITION BY toYYYYMMDD(event_time)
ORDER BY (region_id, kind, event_time, event_id)
TTL toDateTime(event_time) + INTERVAL 90 DAY
SETTINGS index_granularity = 8192, ttl_only_drop_parts = 1;
