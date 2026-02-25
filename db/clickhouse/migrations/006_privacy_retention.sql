-- Privacy retention (issue #19, config/compliance/retention.yaml).
--
-- HOT (7 days): pseudonymous identifiers and free-form metadata. Column TTLs reset them to the
--   column default ('' / empty map) on the next merge after 7 days: the ROW stays (anonymous
--   demand history for 90 days, aggregates for 2 years) but can no longer be tied to a person.
-- COLD (2 years): aggregated / non-personal tables (demand_hourly, pricing_decisions,
--   model_performance) already carry 2-year table TTLs (002-004).

ALTER TABLE events_raw MODIFY COLUMN user_hash String CODEC(ZSTD(3)) TTL toDateTime(event_time) + INTERVAL 7 DAY;
ALTER TABLE events_raw MODIFY COLUMN metadata Map(String, String) CODEC(ZSTD(3)) TTL toDateTime(event_time) + INTERVAL 7 DAY;
ALTER TABLE supply_events_raw MODIFY COLUMN driver_hash String CODEC(ZSTD(3)) TTL toDateTime(event_time) + INTERVAL 7 DAY;
ALTER TABLE supply_events_raw MODIFY COLUMN metadata Map(String, String) CODEC(ZSTD(3)) TTL toDateTime(event_time) + INTERVAL 7 DAY;
-- user segments are profiles of a person: kept only while refreshed, at most 2 years
ALTER TABLE user_segments MODIFY TTL updated_at + INTERVAL 2 YEAR;
-- GDPR erasure looks rows up by user_hash: a bloom index avoids a full scan per request
ALTER TABLE events_raw ADD INDEX IF NOT EXISTS idx_user_hash user_hash TYPE bloom_filter(0.01) GRANULARITY 4;
