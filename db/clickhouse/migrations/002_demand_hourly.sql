-- Hourly demand rollup, maintained incrementally by a materialized view.
-- SimpleAggregateFunction(sum) lets AggregatingMergeTree add partial rows at
-- merge time; uniqState keeps distinct users mergeable (query with uniqMerge).
-- Retention 2 years (aggregates are tiny compared to raw events).

CREATE TABLE IF NOT EXISTS demand_hourly
(
    hour          DateTime('UTC'),
    region_id     LowCardinality(String),
    product_type  LowCardinality(String),
    searches      SimpleAggregateFunction(sum, UInt64),
    views         SimpleAggregateFunction(sum, UInt64),
    bookings      SimpleAggregateFunction(sum, UInt64),
    cancels       SimpleAggregateFunction(sum, UInt64),
    users         AggregateFunction(uniq, String)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(hour)
ORDER BY (region_id, product_type, hour)
TTL hour + INTERVAL 2 YEAR;

CREATE MATERIALIZED VIEW IF NOT EXISTS demand_hourly_mv TO demand_hourly AS
SELECT
    toStartOfHour(event_time)           AS hour,
    region_id,
    product_type,
    countIf(event_type = 'search')      AS searches,
    countIf(event_type = 'view')        AS views,
    countIf(event_type = 'booking')     AS bookings,
    countIf(event_type = 'cancel')      AS cancels,
    uniqState(user_hash)                AS users
FROM events_raw
GROUP BY hour, region_id, product_type;
