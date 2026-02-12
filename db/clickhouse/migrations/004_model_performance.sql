-- Model accuracy over time (written by the monitoring job, issue #12; by the
-- validation pipeline for offline backtests, issue #10).

CREATE TABLE IF NOT EXISTS model_performance
(
    evaluated_at   DateTime('UTC'),
    model_name     LowCardinality(String),
    model_version  LowCardinality(String),
    region_id      LowCardinality(String),
    horizon_min    UInt16,
    source         LowCardinality(String),   -- 'backtest' | 'online'
    n_samples      UInt32,
    mape           Float64,
    rmse           Float64,
    mae            Float64
)
ENGINE = MergeTree
PARTITION BY toYYYYMM(evaluated_at)
ORDER BY (model_name, region_id, horizon_min, evaluated_at)
TTL evaluated_at + INTERVAL 2 YEAR;

CREATE TABLE IF NOT EXISTS user_segments
(
    user_hash    String,
    segment      LowCardinality(String),
    updated_at   DateTime('UTC')
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY user_hash;
