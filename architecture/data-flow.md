# Data Flow Architecture

## Overview

This document provides a comprehensive view of data flows within the Real-Time Demand Forecasting & Dynamic Pricing System, covering ingestion, processing, storage, and consumption patterns. It illustrates how data moves through the system from various sources to end-user applications.

---

## End-to-End Data Flow Diagram

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                            DATA SOURCES                                     │
├─────────────────────────────────────────────────────────────────────────────┤
│                                                                             │
│  ┌─────────────┐  ┌─────────────┐  ┌─────────────┐  ┌──────────────────┐    │
│  │   User      │  │   Supply    │  │  External   │  │  System Events   │    │
│  │  Actions    │  │  Updates    │  │    APIs     │  │  (Internal)      │    │
│  │             │  │             │  │             │  │                  │    │
│  │ • Searches  │  │ • Driver    │  │ • Weather   │  │ • Model Updates  │    │
│  │ • Bookings  │  │   Location  │  │ • Traffic   │  │ • Config Changes │    │
│  │ • Cancels   │  │ • Availability │ • Events    │  │ • Price Changes  │    │
│  │ • Views     │  │ • Status    │  │ • Holidays  │  │ • Alerts         │    │
│  └──────┬──────┘  └──────┬──────┘  └──────┬──────┘  └────────┬─────────┘    │
│         │                │                │                  │              │
└─────────┼────────────────┼────────────────┼──────────────────┼───────────── ┘
          │                │                │                  │
          │                │                │                  │
          ▼                ▼                ▼                  ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│                         INGESTION LAYER                                     │
├─────────────────────────────────────────────────────────────────────────────┤
│                                                                             │
│   ┌───────────────────────────────────────────────────────────────────── ┐  │
│   │              Event Ingestion API (FastAPI)                           │  │
│   │  • Schema Validation (Avro/Protobuf)                                 │  │
│   │  • Deduplication (idempotency_key)                                   │  │
│   │  • Rate Limiting (per user, per region)                              │  │
│   │  • Enrichment (timestamp, region_id, metadata)                       │  │
│   └───────────────────────────┬───────────────────────────────────────── ┘  │
│                               │                                             │
│                               │ Produce Events                              │
│                               ▼                                             │
│   ┌──────────────────────────────────────────────────────────────────── ─┐  │
│   │                    Kafka / Redpanda Cluster                          │  │
│   │                                                                      │  │
│   │  Topics:                                                             │  │
│   │  ├─ user-events          (bookings, searches, cancels)               │  │
│   │  ├─ supply-events        (driver updates, availability)              │  │
│   │  ├─ external-events      (weather, traffic, event data)              │  │
│   │  ├─ demand-signals       (aggregated demand metrics)                 │  │
│   │  ├─ pricing-decisions    (audit trail of price computations)         │  │
│   │  └─ system-events        (config changes, model updates)             │  │
│   │                                                                      │  │
│   │  Configuration:                                                      │  │
│   │  • Partitions: 12 per topic (by region_id hash; peak 50K ev/s        │  │
│   │    ÷ ~4-5K ev/s per partition — see capacity derivation)             │  │
│   │  • Hot-region skew: regions sustaining >5K ev/s are sub-keyed        │  │
│   │    (region_id#0..N) to spread one hot region across partitions;      │  │
│   │    Flink re-aggregates sub-keys inside the window                    │  │
│   │  • Replication Factor: 3                                             │  │
│   │  • Min In-Sync Replicas: 2                                           │  │
│   │  • Retention: 7 days (compliance + replay capability)                │  │
│   │  • Compression: Snappy (balance speed/ratio)                         │  │
│   └───────────────────────┬─────────────────┬────────────────────────── ─┘  │
│                           │                 │                               │
└───────────────────────────┼─────────────────┼───────────────────────────────┘
                            │                 │
                            │ Consume         │ Consume
                            ▼                 ▼
┌──────────────────────────────────┐  ┌──────────────────────────────────────┐
│   STREAM PROCESSING LAYER        │  │     ANALYTICS PIPELINE               │
├──────────────────────────────────┤  ├──────────────────────────────────────┤
│                                  │  │                                      │
│  Apache Flink / Spark Streaming  │  │  Kafka Connect → ClickHouse          │
│                                  │  │                                      │
│  ┌────────────────────────────┐  │  │  ┌────────────────────────────────┐  │
│  │ Windowing Operations       │  │  │  │ Batch Ingestion                │  │
│  ├────────────────────────────┤  │  │  ├────────────────────────────────┤  │
│  │ • Tumbling: 1min, 5min     │  │  │  │ • Micro-batches (10K events)   │  │
│  │ • Sliding: 15min overlaps  │  │  │  │ • Bulk insert for efficiency   │  │
│  │ • Session: 30min inactivity│  │  │  │ • Schema evolution handling    │  │
│  └────────────────────────────┘  │  │  └────────────────────────────────┘  │
│                                  │  │                                      │
│  ┌────────────────────────────┐  │  │  ┌────────────────────────────────┐  │
│  │ Aggregation Logic          │  │  │  │ Data Warehouse Tables          │  │
│  ├────────────────────────────┤  │  │  ├────────────────────────────────┤  │
│  │ • booking_count_1min       │  │  │  │ • events_raw (90-day TTL)      │  │
│  │ • search_volume_5min       │  │  │  │ • demand_hourly (aggregated)   │  │
│  │ • cancel_rate_15min        │  │  │  │ • pricing_decisions (audit)    │  │
│  │ • available_drivers        │  │  │  │ • model_performance (metrics)  │  │
│  │ • utilization_ratio        │  │  │  │ • user_segments (cohorts)      │  │
│  └────────────────────────────┘  │  │  └────────────────────────────────┘  │
│                                  │  │                                      │
│  ┌────────────────────────────┐  │  │  ┌────────────────────────────────┐  │ 
│  │ Enrichment & Joins         │  │  │  │ Query Patterns                 │  │
│  ├────────────────────────────┤  │  │  ├────────────────────────────────┤  │
│  │ • Join user + supply events│  │  │  │ • Time-series analysis         │  │
│  │ • Lookup region metadata   │  │  │  │ • Cohort analysis              │  │
│  │ • Correlate weather data   │  │  │  │ • Revenue reporting            │  │
│  └────────────────────────────┘  │  │  │ • A/B test analysis            │  │
│                                  │  │  └────────────────────────────────┘  │
│  ┌────────────────────────────┐  │  │                                      │
│  │ Feature Engineering        │  │  │  Retention: raw 90d / agg 2yr        │
│  ├────────────────────────────┤  │  │  Compression: 10:1 (columnar)        │
│  │ • rolling_avg_demand_7d    │  │  │  Partitioning: By date + region      │
│  │ • demand_trend             │  │  │                                      │
│  │ • seasonality_score        │  │  └──────────────────────────────────────┘
│  │ • time_since_last_booking  │  │
│  │ • supply_demand_ratio      │  │
│  └────────────────────────────┘  │
│                                  │
│         Write Features ▼         │
│                                  │
└──────────────┬───────────────────┘
               │
               ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│                          STORAGE LAYER                                      │
├─────────────────────────────────────────────────────────────────────────────┤
│                                                                             │
│  ┌───────────────────────────────┐  ┌───────────────────────────────────┐   │
│  │   ONLINE FEATURE STORE        │  │   OFFLINE FEATURE STORE           │   │
│  │   (Redis Cluster)             │  │   (S3 + Parquet / Feast)          │   │
│  ├───────────────────────────────┤  ├───────────────────────────────────┤   │
│  │ Data Model:                   │  │ Data Model:                       │   │
│  │   Key: features:{region_id}   │  │   Path: s3://features/            │   │
│  │        :{product_type}        │  │          {entity}/{date}/         │   │
│  │     {                         │  │          features.parquet         │   │
│  │       "hour_of_day": 14,      │  │                                   │   │
│  │       "day_of_week": 5,       │  │ Partitioning:                     │   │
│  │       "rolling_avg_7d": 1250, │  │   • By entity (region_id)         │   │
│  │       "demand_trend": 0.87,   │  │   • By date (YYYY-MM-DD)          │   │
│  │       "available_drivers": 45,│  │                                   │   │
│  │       "weather_temp": 28.5    │  │ Format:                           │   │
│  │     }                         │  │   • Parquet (columnar)            │   │
│  │   TTL: 120 seconds            │  │   • Snappy compression            │   │
│  │                               │  │                                   │   │
│  │ Also holds (separate keys):   │  │ Usage:                            │   │
│  │  forecast:{region}:{product}  │  │   • Model training (batch)        │   │
│  │    :{horizon}      EX 180     │  │   • Backfill historical features  │   │
│  │  price:{region}:{product}     │  │   • Feature validation            │   │ 
│  │    EX 60 (±10% jitter)        │  │   • Data science exploration      │   │
│  │  quote:{quote_id}  EX 150     │  │                                   │   │
│  │                               │  │ Retention: 2 years                │   │
│  │ Configuration:                │  │                                   │   │
│  │   • Cluster: 6 nodes (3M+3R)  │  │                                   │   │
│  │   • Eviction: LRU             │  │                                   │   │
│  │   • Memory: 64GB/node, sized  │  │                                   │   │
│  │     for 150GB 1-yr growth     │  │                                   │   │
│  │   • Provisioned: 150K ops/s   │  │                                   │   │
│  │     (peak demand ~15K/s; 10x  │  │                                   │   │
│  │     headroom = 2-yr growth)   │  │                                   │   │
│  └───────────────────────────────┘  └───────────────────────────────────┘   │
│                                                                             │
│  ┌───────────────────────────────┐  ┌───────────────────────────────────┐   │
│  │   PRICING RULES & METADATA    │  │   MODEL ARTIFACTS                 │   │
│  │   (PostgreSQL)                │  │   (S3 + MLflow)                   │   │ 
│  ├───────────────────────────────┤  ├───────────────────────────────────┤   │ 
│  │ Tables:                       │  │ Storage:                          │   │ 
│  │   • pricing_rules             │  │   • s3://models/                  │   │
│  │     - region_id               │  │     {model_name}/                 │   │
│  │     - base_price              │  │     {version}/                    │   │ 
│  │     - min_multiplier          │  │     model.onnx                    │   │
│  │     - max_multiplier          │  │                                   │   │
│  │     - effective_date          │  │ Metadata (MLflow):                │   │
│  │                               │  │   • Model version                 │   │
│  │   • config_audit              │  │   • Training metrics (MAPE, etc.) │   │
│  │     - change_id, actor        │  │   • Hyperparameters               │   │
│  │     - change_type, approver   │  │   • Feature importance            │   │
│  │     - before/after (JSONB)    │  │   • Training dataset reference    │   │
│  │     - timestamp               │  │   • Deployment status             │   │
│  │    (per-DECISION audit lives  │  │                                   │   │
│  │     in ClickHouse via Kafka)  │  │ Versioning:                       │   │
│  │                               │  │   • Semantic versioning           │   │
│  │   • ab_test_configs           │  │   • Immutable artifacts           │   │
│  │     - experiment_id           │  │   • Rollback capability           │   │
│  │     - variants                │  │                                   │   │
│  │     - traffic_split           │  │                                   │   │
│  │                               │  │                                   │   │
│  │ Replication:                  │  │                                   │   │
│  │   • 1 Primary + 2 Replicas    │  │                                   │   │
│  │   • Read-write splitting      │  │                                   │   │
│  │   • Auto-failover (RDS/GCS)   │  │                                   │   │
│  └───────────────────────────────┘  └───────────────────────────────────┘   │
│                                                                             │
└─────────────────────────────────────────────────────────────────────────────┘
                                       │
                                       │ Read Features & Models
                                       ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│                        ML INFERENCE LAYER                                   │
├─────────────────────────────────────────────────────────────────────────────┤
│                                                                             │
│  ┌────────────────────────────────────────────────────────────────────────┐ │
│  │                     ML Inference Service (ONNX Runtime)                │ │
│  ├────────────────────────────────────────────────────────────────────────┤ │
│  │                                                                        │ │
│  │  Refresh Loop (BACKGROUND — never on the API request path):            │ │
│  │  1. Forecast Refresher triggers per (region, product) every 60s        │ │
│  │     (300s for low-demand regions) — ~50 batch inferences/s fleet-wide  │ │
│  │  2. Fetch features from Redis (online store)                           │ │
│  │     • Feature read: ~2ms                                               │ │
│  │     • Feature miss: skip cycle, previous forecast stays valid          │ │
│  │       (forecast TTL 180s = 3 missed cycles before fallback ladder);    │ │
│  │       alert if 3 consecutive cycles miss for a (region, product)       │ │
│  │  3. Load model from memory (warm cache)                                │ │
│  │     • Model loaded on startup                                          │ │
│  │     • LRU cache: 3 recent versions                                     │ │
│  │  4. Run batch inference (XGBoost → ONNX), all horizons per call        │ │
│  │     • Input: 50-100 features                                           │ │
│  │     • Output: demand_score, confidence                                 │ │
│  │     • Latency: ~4ms P50, ~8ms P99                                      │ │
│  │  5. Write forecast:{region}:{product}:{horizon} EX 180 to Redis        │ │
│  │     (the API's Forecast Service only ever READS these keys)            │ │
│  │                                                                        │ │
│  │  Model Management:                                                     │ │
│  │  • A/B Testing: Traffic split between model versions                   │ │
│  │  • Canary Rollout: Gradual traffic shift (10% → 50% → 100%)            │ │
│  │  • Shadow Mode: New model logs predictions without serving             │ │
│  │  • Rollback: Instant switch to previous version                        │ │
│  │                                                                        │ │
│  │  Optimization:                                                         │ │
│  │  • ONNX quantization (INT8) for faster inference                       │ │
│  │  • Batch inference (up to 32 requests) for throughput                  │ │
│  │  • Model warming: Pre-load on startup                                  │ │
│  │  • Feature preprocessing cache                                         │ │
│  │                                                                        │ │
│  └────────────────────────────────────────────────────────────────────────┘ │
│                                                                             │
└──────────────────────────────────┬──────────────────────────────────────────┘
                                   │
                                   │ Forecast (via forecast store —
                                   │ the layers below READ, never call)
                                   ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│                       BUSINESS LOGIC LAYER                                  │
├─────────────────────────────────────────────────────────────────────────────┤
│                                                                             │
│  ┌────────────────────────────────────────────────────────────────────────┐ │
│  │                        Pricing Engine Service                          │ │
│  ├────────────────────────────────────────────────────────────────────────┤ │
│  │                                                                        │ │
│  │  Inputs:                                                               │ │
│  │  • Demand forecast (read from the Forecast Store — pre-computed)       │ │
│  │  • Supply metrics (from Feature Store, same parallel Redis read)       │ │
│  │  • Pricing rules (from in-pod rule cache, PostgreSQL-backed)           │ │
│  │  • External factors (weather, events — via features)                   │ │
│  │                                                                        │ │
│  │  Pricing Algorithm:                                                    │ │
│  │  ┌──────────────────────────────────────────────────────────────────┐  │ │
│  │  │ 1. Base Price Retrieval                                          │  │ │
│  │  │    base_price = get_base_price(region_id, product_type)          │  │ │
│  │  │                                                                  │  │ │
│  │  │ 2. Demand Factor (signed, zero at baseline demand)               │  │ │
│  │  │    demand_factor = 2*sigmoid(k*(demand_score - d0)) - 1          │  │ │
│  │  │    # Range [-1,+1]; 0 when demand_score == baseline d0           │  │ │
│  │  │                                                                  │  │ │
│  │  │ 3. Supply Factor (signed: scarcity > 0, surplus < 0)             │  │ │
│  │  │    supply_factor = clip(demand / max(supply, eps) - 1, -1, 1)    │  │ │
│  │  │    # Scarcity raises price; surplus can LOWER it (e.g. -0.12)    │  │ │
│  │  │                                                                  │  │ │
│  │  │ 4. Time-of-Day Adjustment (signed, small)                        │  │ │
│  │  │    time_factor = time_adjustment_map[hour_of_day]                │  │ │
│  │  │    # Peak hours (7-9am, 5-7pm) = +0.2; overnight = -0.1          │  │ │
│  │  │                                                                  │  │ │
│  │  │ 5. External Event Factor (non-negative)                          │  │ │
│  │  │    event_factor = nearby_event_score          # range [0, 1]     │  │ │
│  │  │                                                                  │  │ │
│  │  │ 6. Composite Surge Multiplier (weights per-region config)        │  │ │
│  │  │    raw_mult = 1.0 + 0.8*demand_factor + 0.5*supply_factor        │  │ │
│  │  │                   + 0.2*time_factor + 0.3*event_factor           │  │ │
│  │  │    # Every factor is 0 at neutral conditions -> raw_mult = 1.0   │  │ │
│  │  │    # (all terms share the same 0-centered scale, so weights      │  │ │
│  │  │    #  are comparable and the sum is dimensionally consistent)    │  │ │
│  │  │                                                                  │  │ │
│  │  │ 7. Damping + Hysteresis (anti-oscillation; implements the        │  │ │
│  │  │    FR-4 price-change rate limit)                                 │  │ │
│  │  │    surge_mult = clip(raw_mult, prev_mult-0.2, prev_mult+0.3)     │  │ │
│  │  │    # Max change per 60s interval: +0.3 up / -0.2 down            │  │ │
│  │  │    if abs(surge_mult - prev_mult) < 0.05: keep prev_mult         │  │ │
│  │  │    # Ignore sub-0.05 wobble -> no flip-flopping at edges         │  │ │
│  │  │                                                                  │  │ │
│  │  │ 8. Business Constraints + Final Price                            │  │ │
│  │  │    surge_mult = clip(surge_mult, min_mult, max_mult)             │  │ │
│  │  │    # E.g. 0.8 - 3.0; min < 1.0 enables discount strategies,      │  │ │
│  │  │    # regulatory caps override max_mult per region                │  │ │
│  │  │    final_price = round_to_nearest(base_price*surge_mult, 0.25)   │  │ │
│  │  └──────────────────────────────────────────────────────────────────┘  │ │
│  │                                                                        │ │
│  │  Outputs:                                                              │ │
│  │  • final_price: Absolute price (e.g., $15.75)                          │ │
│  │  • surge_multiplier: Factor applied (e.g., 1.31x)                      │ │
│  │  • confidence: Forecast confidence (quantile-spread of the model's    │ │
│  │    prediction interval — narrows for stable regions/horizons)          │ │
│  │  • factors: Breakdown of contributing factors                          │ │
│  │    {                                                                   │ │
│  │      "demand": 0.45,                                                   │ │
│  │      "supply": -0.12,                                                  │ │
│  │      "time_of_day": 0.15,                                              │ │
│  │      "weather": 0.08,                                                  │ │
│  │      "events": 0.10                                                    │ │
│  │    }                                                                   │ │
│  │  • quote_id: Handle honored at checkout for 120s (FR-8)                │ │
│  │  • valid_until: Timestamp when price expires (e.g., 2min TTL)          │ │
│  │  • trace_id: Correlation ID for debugging                              │ │
│  │                                                                        │ │
│  │  Audit Trail (EVERY served price, cache hits included):                │ │
│  │  • Publish to Kafka (pricing-decisions topic) → ClickHouse             │ │
│  │    (cache-hit serves emit a lightweight decision event referencing     │ │
│  │     the original quote's factors — no gap in the audit trail)          │ │
│  │  • Include: request_id, quote_id, region, price, factors,              │ │
│  │    model_version, feature_snapshot_ref (for BA-1 reproducibility)      │ │
│  │                                                                        │ │
│  └────────────────────────────────────────────────────────────────────────┘ │
│                                                                             │
└──────────────────────────────────┬──────────────────────────────────────────┘
                                   │
                                   │ Price Response
                                   ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│                           API SERVING LAYER                                 │
├─────────────────────────────────────────────────────────────────────────────┤
│                                                                             │
│  ┌────────────────────────────────────────────────────────────────────────┐ │
│  │                       Pricing API (FastAPI)                            │ │
│  ├────────────────────────────────────────────────────────────────────────┤ │
│  │                                                                        │ │
│  │  Endpoints:                                                            │ │
│  │  • POST /api/v1/pricing/compute                                        │ │
│  │    Compute dynamic price for a request                                 │ │
│  │                                                                        │ │
│  │  • GET /api/v1/forecast/demand?region_id=...&horizon=60                │ │
│  │    Retrieve demand forecast                                            │ │
│  │                                                                        │ │
│  │  • GET /api/v1/pricing/explain?request_id=...                          │ │
│  │    Explain a past pricing decision                                     │ │
│  │                                                                        │ │
│  │  • POST /api/v1/events                                                 │ │
│  │    Ingest user/supply events (idempotent via idempotency_key)          │ │
│  │                                                                        │ │
│  │  • POST /api/v1/admin/overrides            [Admin API, RBAC-gated]     │ │
│  │    Freeze surge / pin multiplier / roll back model (FR-9);             │ │
│  │    global overrides require two-person approval; TTL 24h               │ │
│  │                                                                        │ │
│  │  Error Semantics:                                                      │ │
│  │  • 429 rate-limited; 503 only when ALL fallback tiers exhausted        │ │
│  │  • Degraded responses are 200 with "degraded": true                    │ │
│  │                                                                        │ │
│  │  Caching Strategy:                                                     │ │
│  │  ┌───────────────────────────────────────────────────────────────── ─┐ │ │
│  │  │ L1 Cache (In-Memory LRU):                                         │ │ │
│  │  │   • Per-pod cache                                                 │ │ │
│  │  │   • Size: 10K entries                                             │ │ │
│  │  │   • TTL: 30 seconds                                               │ │ │
│  │  │   • Hit Rate: ~60%                                                │ │ │
│  │  │                                                                   │ │ │
│  │  │ L2 Cache (Redis):                                                 │ │ │
│  │  │   • Shared across pods                                            │ │ │
│  │  │   • Key: price:{region}:{product}                                 │ │ │
│  │  │   • TTL: 60 seconds                                               │ │ │
│  │  │   • Hit Rate: ~95% (combined L1+L2)                               │ │ │
│  │  │                                                                   │ │ │
│  │  │ Cache Invalidation:                                               │ │ │
│  │  │   • TTL-based expiration (primary), ±10% jitter per key so        │ │ │
│  │  │     hot keys never expire in synchronized waves                   │ │ │
│  │  │   • Proactive refresh (background workers re-warm top-N hot       │ │ │
│  │  │     keys before expiry)                                           │ │ │
│  │  │   • Event-based invalidation (config/override changes via         │ │ │
│  │  │     system-events topic; propagates < 5s — the kill switch        │ │ │
│  │  │     does NOT wait for TTLs)                                       │ │ │
│  │  │                                                                   │ │ │
│  │  │ Stampede Protection:                                              │ │ │
│  │  │   • Per-key request coalescing (singleflight): on a miss, one     │ │ │
│  │  │     request computes, concurrent requests await its result        │ │ │
│  │  │   • Bounds compute load to (distinct keys × expiry rate), not     │ │ │
│  │  │     request rate — critical at surge onset when traffic peaks     │ │ │
│  │  └───────────────────────────────────────────────────────────────── ─┘ │ │
│  │                                                                        │ │
│  │  Rate Limiting:                                                        │ │
│  │  • Per User: 1000 requests/minute                                      │ │
│  │  • Per IP: 5000 requests/minute                                        │ │
│  │  • Global: 15K requests/second — just above the 12K/s peak design      │ │
│  │    load, so shedding starts BEFORE saturation, not at 4x past it       │ │
│  │  • Algorithm: Token bucket                                             │ │
│  │                                                                        │ │
│  │  Response Format:                                                      │ │
│  │  {                                                                     │ │
│  │    "price": 15.75,                                                     │ │
│  │    "base_price": 12.00,                                                │ │
│  │    "surge_multiplier": 1.31,                                           │ │
│  │    "demand_score": 0.87,                                               │ │
│  │    "confidence": 0.94,                                                 │ │
│  │    "factors": {                                                        │ │
│  │      "demand": 0.45,                                                   │ │
│  │      "supply": -0.12,                                                  │ │
│  │      "time_of_day": 0.15,                                              │ │
│  │      "weather": 0.08,                                                  │ │
│  │      "events": 0.10                                                    │ │
│  │    },                                                                  │ │
│  │    "quote_id": "01JH2K9X7QW3",                                         │ │
│  │    "valid_until": "2026-01-11T10:32:00Z",                              │ │
│  │    "trace_id": "abc123def456",                                         │ │
│  │    "model_version": "v42",                                             │ │
│  │    "cached": false,                                                    │ │
│  │    "degraded": false,                                                  │ │
│  │    "latency_ms": 12                                                    │ │
│  │  }                                                                     │ │
│  │                                                                        │ │
│  └────────────────────────────────────────────────────────────────────────┘ │
│                                                                             │
└──────────────────────────────────┬──────────────────────────────────────────┘
                                   │
                                   │ Response
                                   ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│                          DATA CONSUMERS                                     │
├─────────────────────────────────────────────────────────────────────────────┤
│                                                                             │
│  ┌─────────────┐  ┌─────────────┐  ┌─────────────┐  ┌──────────────────┐    │
│  │   Mobile    │  │     Web     │  │  Internal   │  │   Monitoring     │    │
│  │    Apps     │  │   Portal    │  │  Dashboards │  │   & Analytics    │    │
│  │             │  │             │  │             │  │                  │    │
│  │ • Book ride │  │ • Admin     │  │ • Ops team  │  │ • Grafana        │    │
│  │ • View price│  │   config    │  │ • Pricing   │  │ • ClickHouse     │    │
│  │ • Track     │  │ • Reports   │  │   team      │  │ • Jupyter        │    │
│  └─────────────┘  └─────────────┘  └─────────────┘  └──────────────────┘    │
│                                                                             │
└─────────────────────────────────────────────────────────────────────────────┘
```

---

## Data Flow Patterns

### Pattern 1: Hot Path (Real-Time Pricing)

```
User Request → API (2ms) → L1 Cache (hit: 60%)
                         ↓ (miss)
                         L2 Cache/Redis (hit: 95% combined)
                         ↓ (miss, ~250 req/s of 5K/s — coalesced per key)
                         Pricing Engine (compute)
                           ├─ Forecast store read (3ms — PRE-COMPUTED;
                           │  no model inference on this path)
                           └─ Rule cache read (<1ms, in-pod)
                         ↓
                         Response (total: ~12ms P50 on full miss)

Data Volume: 5K requests/sec sustained, 12K peak
Latency Target: P99 < 50ms (budgeted ~35ms)
```

---

### Pattern 2: Cold Path (Historical Analytics)

```
Kafka Events → Kafka Connect → ClickHouse
  (7-day retention)              (raw events 90 days;
                                  aggregates + decision audit 2 years)
                                      ↓
                                 Scheduled Queries
                                      ↓
                                 BI Dashboards
                                 (Grafana, Tableau)

Data Volume: 22K events/sec avg → ~1.9B events/day
Query Latency: Seconds to minutes (not real-time)
```

---

### Pattern 3: Model Training Pipeline

```
Weekly Trigger (Airflow)
   ↓
Extract Features (S3 Offline Store)
   ↓
Train Models (Spark on Spot Instances)
   ↓
Validate & Register (MLflow)
   ↓
Canary Deployment (10% → 50% → 100%)
   ↓
Production Inference

Data Volume: models train on per-minute aggregates, not raw events —
  200 regions × 3 products × 2 years of minutes ≈ 630M rows ≈ ~130GB
  (raw events would be ~40TB/2yr; aggregation is what makes weekly
   retraining cheap enough for spot instances)
Pipeline Duration: 8 hours (automated)
```

---

## End-to-End Freshness Budget

The system's true reaction time from a demand change to a changed served price — each stage's worst case, composed. This is the honest number behind "real-time":

| Stage | Typical | Worst Case | Bound By |
|-------|---------|------------|----------|
| Event → Kafka (ingestion) | < 1s | ~5s | FR-1 ingestion SLO |
| Kafka → feature in Redis (Flink 1-min tumbling window) | ~60s | ~90s | Window close + 30s watermark |
| Feature → refreshed forecast | ~30s | 60s | Refresher interval (60s) |
| Forecast → served price | ~10s | ~15s | Cache warmers re-warm hot price keys on the `forecast-updated` event — they do NOT wait for TTL expiry |
| **Total: demand spike → new served price** | **~2 min** | **< 3 min** | **Propagation NFR (NFR-1)** |

Why the last stage is seconds, not the 60s price TTL: *hot* keys (served from cache) are proactively re-warmed when a new forecast lands; *cold* keys have no cached price at all, so their next request computes directly from the latest forecast. The 60s TTL is only a backstop for keys that stop being warmed mid-lifecycle.

Two paths deliberately bypass this chain:
- **Manual overrides / kill switch (FR-9)**: propagate via `system-events` in **< 5 seconds** — safety never waits for the ML pipeline
- **Known events** (concerts, holidays): rule-based adjustments are configured ahead of time, so the price is already right when the spike arrives

---

## Data Volume & Growth Projections

| Metric | Current (Q1 2026) | 1-Year Projection | 2-Year Projection |
|--------|-------------------|-------------------|-------------------|
| **API Requests** | 5K/s | 15K/s (3x) | 50K/s (10x) |
| **Kafka Events** | 22K/s | 60K/s | 200K/s |
| **Redis Storage** | 50GB | 150GB | 500GB |
| **PostgreSQL** | 50GB | 150GB | 500GB |
| **ClickHouse** | 15TB | 40TB | 120TB |
| **S3 (Models + Features)** | 5TB | 15TB | 50TB |

*PostgreSQL stays small by design — it holds rules, configs, and config audit only; per-decision audit scales with traffic and therefore lives in ClickHouse (columnar, cheap at billions of rows).*

---

## Related Documentation

- [High-Level Architecture](high-level.md) - Component overview
- [Sequence Diagrams](sequence-diagrams.md) - Interaction flows
- [Trade-offs](../docs/trade-offs.md) - Design decisions

