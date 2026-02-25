-- Explainability columns for the pricing audit trail (issue #14).
-- Mirrors the optional fields added to schemas/avro/pricing_decision.avsc: with them a single
-- row answers "why this price?" (tier, rule version, constraints, experiment arm, override, SHAP)
-- without joining PostgreSQL history. ADD COLUMN on MergeTree is metadata-only: old parts read
-- the defaults.

ALTER TABLE pricing_decisions ADD COLUMN IF NOT EXISTS raw_multiplier Nullable(Float64);
ALTER TABLE pricing_decisions ADD COLUMN IF NOT EXISTS currency LowCardinality(Nullable(String));
ALTER TABLE pricing_decisions ADD COLUMN IF NOT EXISTS forecast_tier LowCardinality(Nullable(String));
ALTER TABLE pricing_decisions ADD COLUMN IF NOT EXISTS horizon_minutes Nullable(Int32);
ALTER TABLE pricing_decisions ADD COLUMN IF NOT EXISTS contributions Map(String, Float64);
ALTER TABLE pricing_decisions ADD COLUMN IF NOT EXISTS constraints_applied Array(LowCardinality(String));
ALTER TABLE pricing_decisions ADD COLUMN IF NOT EXISTS degraded_reasons Array(LowCardinality(String));
ALTER TABLE pricing_decisions ADD COLUMN IF NOT EXISTS rule_id Nullable(Int64);
ALTER TABLE pricing_decisions ADD COLUMN IF NOT EXISTS rule_version Nullable(Int32);
ALTER TABLE pricing_decisions ADD COLUMN IF NOT EXISTS experiment_id LowCardinality(Nullable(String));
ALTER TABLE pricing_decisions ADD COLUMN IF NOT EXISTS variant LowCardinality(Nullable(String));
ALTER TABLE pricing_decisions ADD COLUMN IF NOT EXISTS override_id Nullable(String);
ALTER TABLE pricing_decisions ADD COLUMN IF NOT EXISTS valid_until Nullable(DateTime64(3, 'UTC'));
ALTER TABLE pricing_decisions ADD COLUMN IF NOT EXISTS explanation Nullable(String) CODEC(ZSTD(3));
ALTER TABLE pricing_decisions ADD COLUMN IF NOT EXISTS shap_json Nullable(String) CODEC(ZSTD(3));
-- Experiment analysis scans one experiment's rows: a set index skips the other granules.
ALTER TABLE pricing_decisions ADD INDEX IF NOT EXISTS idx_experiment experiment_id TYPE set(100) GRANULARITY 4;
