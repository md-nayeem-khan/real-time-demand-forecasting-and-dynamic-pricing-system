-- Business KPIs for the executive dashboard and the daily / weekly BI reports (issue #25).
--
-- Both rollups are maintained by materialized views at insert time. That matters for revenue:
-- the booking amount lives in events_raw.metadata, which the privacy TTL (006) wipes after 7 days,
-- so it must be captured as an aggregate on the way in. Like demand_hourly, the views see an
-- event replayed by the at-least-once pipeline twice (events_raw collapses it only at merge time):
-- the BI report reconciles the last 7 days exactly from events_raw FINAL.

-- Reference FX rates to show multi-currency revenue in one unit. Static rates for local / demo use;
-- production overwrites this table daily from the treasury feed (ReplacingMergeTree: newest wins).
CREATE TABLE IF NOT EXISTS fx_rates
(
    currency      LowCardinality(String),
    usd_per_unit  Float64,
    updated_at    DateTime('UTC') DEFAULT now()
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY currency;

INSERT INTO fx_rates (currency, usd_per_unit) VALUES
    ('USD', 1.0), ('SGD', 0.74), ('MYR', 0.21), ('IDR', 0.000062), ('THB', 0.028), ('BDT', 0.0083);

-- Bookings and booked revenue per hour. `amount` / `currency` are sent by the booking service in
-- the booking event's metadata (the confirmed quote price); bookings without them still count.
CREATE TABLE IF NOT EXISTS revenue_hourly
(
    hour             DateTime('UTC'),
    region_id        LowCardinality(String),
    product_type     LowCardinality(String),
    currency         LowCardinality(String),
    bookings         SimpleAggregateFunction(sum, UInt64),
    priced_bookings  SimpleAggregateFunction(sum, UInt64),
    revenue          SimpleAggregateFunction(sum, Float64)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(hour)
ORDER BY (region_id, product_type, currency, hour)
TTL hour + INTERVAL 2 YEAR;

CREATE MATERIALIZED VIEW IF NOT EXISTS revenue_hourly_mv TO revenue_hourly AS
SELECT
    toStartOfHour(event_time)                    AS hour,
    region_id,
    product_type,
    metadata['currency']                         AS currency,
    count()                                      AS bookings,
    countIf(metadata['amount'] != '')            AS priced_bookings,
    sum(toFloat64OrZero(metadata['amount']))     AS revenue
FROM events_raw
WHERE event_type = 'booking'
GROUP BY hour, region_id, product_type, currency;

-- Served prices per hour: average price / multiplier, surge exposure, degraded share.
-- A "surge minute" is a minute in which at least one served price carried a multiplier >= 1.5.
CREATE TABLE IF NOT EXISTS pricing_hourly
(
    hour                DateTime('UTC'),
    region_id           LowCardinality(String),
    product_type        LowCardinality(String),
    currency            LowCardinality(String),
    decisions           SimpleAggregateFunction(sum, UInt64),
    price_sum           SimpleAggregateFunction(sum, Float64),
    multiplier_sum      SimpleAggregateFunction(sum, Float64),
    multiplier_max      SimpleAggregateFunction(max, Float64),
    surge_decisions     SimpleAggregateFunction(sum, UInt64),
    degraded_decisions  SimpleAggregateFunction(sum, UInt64),
    surge_minutes       AggregateFunction(uniq, DateTime('UTC'))
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(hour)
ORDER BY (region_id, product_type, currency, hour)
TTL hour + INTERVAL 2 YEAR;

CREATE MATERIALIZED VIEW IF NOT EXISTS pricing_hourly_mv TO pricing_hourly AS
SELECT
    toStartOfHour(decided_at)                                         AS hour,
    region_id,
    product_type,
    ifNull(currency, '')                                              AS currency,
    count()                                                           AS decisions,
    sum(final_price)                                                  AS price_sum,
    sum(surge_multiplier)                                             AS multiplier_sum,
    max(surge_multiplier)                                             AS multiplier_max,
    countIf(surge_multiplier >= 1.5)                                  AS surge_decisions,
    countIf(degraded)                                                 AS degraded_decisions,
    uniqStateIf(toStartOfMinute(toDateTime(decided_at, 'UTC')), surge_multiplier >= 1.5) AS surge_minutes
FROM pricing_decisions
GROUP BY hour, region_id, product_type, currency;

-- One row per (hour, region, product): what the dashboard and the reports query.
CREATE VIEW IF NOT EXISTS business_kpis_hourly AS
SELECT
    d.hour                                              AS hour,
    d.region_id                                         AS region_id,
    d.product_type                                      AS product_type,
    d.searches                                          AS searches,
    d.bookings                                          AS bookings,
    d.cancels                                           AS cancels,
    d.bookings / greatest(d.searches, 1)                AS conversion,
    r.revenue_usd                                       AS revenue_usd,
    p.decisions                                         AS price_quotes,
    p.avg_multiplier                                    AS avg_multiplier,
    p.avg_price_usd                                     AS avg_price_usd,
    p.max_multiplier                                    AS max_multiplier,
    p.surge_minutes                                     AS surge_minutes,
    p.degraded_share                                    AS degraded_share
FROM
(
    SELECT hour, region_id, product_type, sum(searches) AS searches, sum(bookings) AS bookings,
           sum(cancels) AS cancels
    FROM demand_hourly GROUP BY hour, region_id, product_type
) AS d
LEFT JOIN
(
    SELECT rh.hour AS hour, rh.region_id AS region_id, rh.product_type AS product_type,
           sum(rh.revenue * fx.usd_per_unit) AS revenue_usd
    FROM revenue_hourly AS rh
    LEFT JOIN (SELECT currency, argMax(usd_per_unit, updated_at) AS usd_per_unit FROM fx_rates GROUP BY currency) AS fx
        ON rh.currency = fx.currency
    GROUP BY hour, region_id, product_type
) AS r USING (hour, region_id, product_type)
LEFT JOIN
(
    SELECT ph.hour AS hour, ph.region_id AS region_id, ph.product_type AS product_type,
           sum(ph.decisions) AS decisions,
           sum(ph.multiplier_sum) / greatest(sum(ph.decisions), 1) AS avg_multiplier,
           sum(ph.price_sum * fx.usd_per_unit) / greatest(sum(ph.decisions), 1) AS avg_price_usd,
           max(ph.multiplier_max) AS max_multiplier,
           uniqMerge(ph.surge_minutes) AS surge_minutes,
           sum(ph.degraded_decisions) / greatest(sum(ph.decisions), 1) AS degraded_share
    FROM pricing_hourly AS ph
    LEFT JOIN (SELECT currency, argMax(usd_per_unit, updated_at) AS usd_per_unit FROM fx_rates GROUP BY currency) AS fx
        ON ph.currency = fx.currency
    GROUP BY hour, region_id, product_type
) AS p USING (hour, region_id, product_type);
