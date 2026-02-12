-- Per-decision audit trail (every served price, cache hits included).
-- ~5K decisions/s => up to 432M rows/day: columnar + ZSTD, monthly partitions, 2y TTL.
-- Bloom-filter skip indexes make `explain?request_id=` / quote lookups cheap
-- despite the time-ordered primary key.

CREATE TABLE IF NOT EXISTS pricing_decisions
(
    request_id            String CODEC(ZSTD(3)),
    quote_id              String CODEC(ZSTD(3)),
    region_id             LowCardinality(String),
    product_type          LowCardinality(String),
    decided_at            DateTime64(3, 'UTC') CODEC(Delta, ZSTD(1)),
    base_price            Float64 CODEC(Gorilla, ZSTD(1)),
    surge_multiplier      Float64 CODEC(Gorilla, ZSTD(1)),
    final_price           Float64 CODEC(Gorilla, ZSTD(1)),
    demand_score          Nullable(Float64),
    confidence            Nullable(Float64),
    factors               Map(String, Float64),
    model_version         LowCardinality(Nullable(String)),
    feature_snapshot_ref  Nullable(String),
    cached                Bool DEFAULT false,
    degraded              Bool DEFAULT false,
    INDEX idx_request_id request_id TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX idx_quote_id   quote_id   TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree
PARTITION BY toYYYYMM(decided_at)
ORDER BY (region_id, product_type, decided_at, request_id)
TTL toDateTime(decided_at) + INTERVAL 2 YEAR
SETTINGS index_granularity = 8192, ttl_only_drop_parts = 1;
