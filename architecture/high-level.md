# High-Level System Architecture

## Overview

This document describes the high-level architecture of the Real-Time Demand Forecasting & Dynamic Pricing System. The system follows a **stream-first, event-driven architecture** with clear separation of concerns across data ingestion, feature computation, ML inference, pricing logic, and API serving.

---

## Architectural Principles

### 1. **Event-Driven Architecture**
- All state changes represented as immutable events
- Services communicate via message queues (Kafka)
- Enables replay, debugging, and audit trails

### 2. **Stateless Services**
- API servers maintain no local state
- Enables horizontal scaling and fault tolerance
- State stored in external systems (Redis, PostgreSQL)

### 3. **Separation of Concerns**
- **Data Layer**: Event ingestion and storage
- **Processing Layer**: Feature computation and stream processing
- **ML Layer**: Model training and inference
- **Business Logic Layer**: Pricing rules and optimization
- **API Layer**: Request handling and response formatting

### 4. **Polyglot Persistence**
- Different data storage technologies optimized for specific use cases
- Redis for hot cache, PostgreSQL for transactional, ClickHouse for analytics

### 5. **Observability First**
- Metrics, logs, and traces instrumented from day one
- Distributed tracing across all services
- Real-time dashboards for business and technical metrics

---

## Component Diagram

```
┌─────────────────────────────────────────────────────────────────────────┐
│                          CLIENT APPLICATIONS                            │
│  (Mobile Apps, Web Portals, Partner APIs, Internal Dashboards)          │
└────────────────────────────────┬────────────────────────────────────────┘
                                 │
                                 │ HTTPS/TLS
                                 ▼
┌─────────────────────────────────────────────────────────────────────────┐
│                         API GATEWAY / LOAD BALANCER                     │
│            (AWS ALB / NGINX / Cloudflare) + Rate Limiting               │
└────────────────────────────────┬────────────────────────────────────────┘
                                 │
                    ┌────────────┴────────────┐
                    │                         │
                    ▼                         ▼
┌───────────────────────────┐   ┌────────────────────────────────┐
│    PRICING API SERVICE    │   │   INTERNAL ADMIN API           │
│      (FastAPI/Python)     │   │  (Management, Monitoring)      │
│  - Compute Price          │   │  - Model Management            │
│  - Get Forecast           │   │  - Pricing Rules Config        │
│  - Explain Decision       │   │  - Feature Store Admin         │
│  - Health Checks          │   │  - Audit Log Queries           │
└──────────┬────────────────┘   └────────────┬───────────────────┘
           │                                  │
           │                                  │
           ├──────────────┬───────────────────┴──────────┬────────────────┐
           │              │                              │                │
           ▼              ▼                              ▼                ▼
┌──────────────────┐ ┌──────────────────┐ ┌──────────────────┐ ┌─────────────────┐
│ PRICING ENGINE   │ │ FORECAST SERVICE │ │ FEATURE STORE    │ │ RULE SERVICE    │
│  (gRPC Service)  │ │  (gRPC Service)  │ │  (Redis Cluster) │ │  (PG-backed)    │
│ - Apply Rules    │ │ - Get Forecast   │ │ - Online Store   │ │ - Min/Max Caps  │
│ - Surge Calc     │ │ - Multi-Horizon  │ │ - Feature Fetch  │ │ - Region Rules  │
│ - Explainability │ │ - Confidence     │ │ - TTL Management │ │ - A/B Config    │
└──────────┬───────┘ └──────────┬───────┘ └──────────┬───────┘ └─────────┬───────┘
           │                    │                    │                   │
           │                    │                    │                   │
           │                    ▼                    │                   │
           │         ┌──────────────────┐            │                   │
           │         │ ML INFERENCE     │            │                   │
           │         │  (ONNX Runtime)  │◄───────────┘                   │
           │         │ - XGBoost Model  │ Feature Retrieval              │
           │         │ - Prophet Model  │                                │
           │         │ - Model Registry │                                │
           │         └──────────┬───────┘                                │
           │                    │                                        │
           │                    │ Read Models                            │
           │                    ▼                                        │
           │         ┌──────────────────────────────────────────────┐    │
           │         │      MODEL REGISTRY (MLflow / S3)            │    │
           │         │  - Model Versioning                          │    │
           │         │  - A/B Test Config                           │    │
           │         │  - Metadata & Lineage                        │    │
           │         └──────────────────────────────────────────────┘    │
           │                                                             │
           ├─────────────────────────────────────────────────────────────┘
           │ Audit (config → PG; decisions → Kafka → ClickHouse)
           ▼
┌──────────────────────────────────────────────────────────────────────── ──┐
│                        AUDIT & METADATA STORE                             │
│        PostgreSQL (config audit) + ClickHouse (decision audit)            │
│  - Pricing Decisions → Kafka → ClickHouse (up to 432M rows/day —          │
│    far too hot for OLTP; see Data Storage Strategy for the math)          │
│  - Configuration & Rule Changes → PostgreSQL (low volume, ACID)           │
│  - Model Deployment Metadata → PostgreSQL                                 │
└───────────────────────────────────────────────────────────────────────────┘


════════════════════════════════════════════════════════════════════════════
                           STREAMING DATA PIPELINE
════════════════════════════════════════════════════════════════════════════

┌──────────────────────────────────────────────────────────────────────────┐
│                          EVENT SOURCES                                   │
│  User Actions | Bookings | Cancellations | Supply Updates | External APIs│
└────────────────────────────┬─────────────────────────────────────────────┘
                             │
                             │ HTTP / SDK
                             ▼
┌─────────────────────────────────────────────────────────────────────── ───┐
│                    EVENT INGESTION SERVICE                                │
│                    (FastAPI / Kafka Producer)                             │
│  - Event Validation                                                       │
│  - Schema Enforcement (Avro/Protobuf)                                     │
│  - Deduplication (Idempotency Keys)                                       │
│  - Rate Limiting                                                          │
└────────────────────────────┬────────────────────────────────────────── ───┘
                             │
                             │ Produce Events
                             ▼
┌──────────────────────────────────────────────────────────────────── ──────┐
│                      KAFKA / REDPANDA CLUSTER                             │
│  Topics:                                                                  │
│  - user-events (booking, search, cancel)                                  │
│  - supply-events (driver location, availability)                          │
│  - external-events (weather, traffic, events)                             │
│  - demand-signals (aggregated demand metrics)                             │
│  - pricing-decisions (audit trail)                                        │
│                                                                           │
│  Partitions: By region_id, 12/topic; hot regions sub-keyed (data-flow)    │
│  Replication: Factor 3 for durability                                     │
└─────────────┬──────────────────────────────┬──────────────────────── ─────┘
              │                              │
              │ Consume                      │ Consume
              ▼                              ▼
┌────────────────────────────┐  ┌───────────────────────────────────────┐
│  FEATURE COMPUTATION       │  │   ANALYTICS PIPELINE                  │
│   (Apache Flink / Spark)   │  │   (Kafka Connect → ClickHouse)        │
│ - Real-time Aggregation    │  │ - Historical Data Warehousing         │
│ - Windowing (1min, 5min)   │  │ - Business Intelligence               │
│ - Feature Engineering      │  │ - Data Science Exploration            │
│ - State Management         │  │ - Regulatory Reporting                │
└──────────┬─────────────────┘  └───────────────────────────────────────┘
           │
           │ Write Features
           ▼
┌───────────────────────────────────────────────────────────────────── ─────┐
│                         FEATURE STORE                                     │
│                    Online: Redis Cluster                                  │
│                    Offline: S3 + Parquet / Feast                          │
│  - Time-based features (hour, day_of_week, season)                        │
│  - Demand features (rolling_avg_7d, trend, seasonality)                   │
│  - Supply features (available_drivers, utilization)                       │
│  - External features (weather, traffic_index, events)                     │
└────────────────────────────────┬──────────────────────────────────── ─────┘
                                 │
                                 │ Training Pipeline
                                 ▼
┌───────────────────────────────────────────────────────────────────── ─────┐
│                       MODEL TRAINING PIPELINE                             │
│                      (Offline / Batch - Airflow)                          │
│  1. Data Extraction (S3/ClickHouse → Training Dataset)                    │
│  2. Feature Engineering (Offline Feature Store)                           │
│  3. Model Training (XGBoost, Prophet, LightGBM)                           │
│  4. Model Evaluation (Validation Set, Metrics)                            │
│  5. Model Registration (MLflow → Model Registry)                          │
│  6. Canary Deployment (10% traffic → gradual rollout)                     │
│                                                                           │
│  Schedule: Weekly, in each super-region's lowest-traffic window           │
│  Infrastructure: Spot instances (cost optimization)                       │
└───────────────────────────────────────────────────────────────────────────┘


════════════════════════════════════════════════════════════════════════════
                     OBSERVABILITY & MONITORING STACK
════════════════════════════════════════════════════════════════════════════

┌───────────────────────────────────────────────────────────────────── ─────┐
│                         PROMETHEUS + GRAFANA                              │
│  - RED Metrics (Rate, Errors, Duration)                                   │
│  - Business Metrics (Revenue, Conversion, Surge %)                        │
│  - Infrastructure Metrics (CPU, Memory, Network)                          │
│  - Kafka Metrics (Consumer Lag, Throughput)                               │
│  - Model Metrics (Inference Latency, Accuracy)                            │
└───────────────────────────────────────────────────────────────────────────┘

┌───────────────────────────────────────────────────────────────────── ─────┐
│                    ELK STACK / LOKI (LOGGING)                             │
│  - Structured Logs (JSON format)                                          │
│  - Correlation IDs (trace requests across services)                       │
│  - Error Logs (with stack traces)                                         │
│  - Audit Logs (pricing decisions, config changes)                         │
└───────────────────────────────────────────────────────────────────────────┘

┌───────────────────────────────────────────────────────────────────── ─────┐
│                  JAEGER / OPENTELEMETRY (TRACING)                         │
│  - Distributed Tracing (end-to-end request flow)                          │
│  - Latency Breakdown (per service hop)                                    │
│  - Error Propagation Tracking                                             │
│  - Sampling: 1% baseline; 100% of errors and slow requests (>100ms)       │
└───────────────────────────────────────────────────────────────────────────┘

┌───────────────────────────────────────────────────────────────────── ─────┐
│                       ALERTING (PagerDuty)                                │
│  - SLO Violations (P99 latency > 50ms)                                    │
│  - Error Rate Spikes (> 1%)                                               │
│  - Price Sanity: >20% of quotes at max cap for 5 min, or regional mean    │
│    surge jump >50% vs 1h baseline — catches bad models in MINUTES         │
│  - Model Accuracy: 7-day rolling MAPE > 18% for 3 consecutive days        │
│  - Infrastructure Issues (pod crashes, OOM)                               │
└───────────────────────────────────────────────────────────────────────────┘
```

---

## Request Flow: Price Computation

### Standard Request Flow

```
1. User initiates booking request
   ↓
2. Mobile/Web App → API Gateway (rate limit check)
   ↓
3. API Gateway → Pricing API Service
   ↓
4. Pricing API extracts request context:
   - region_id: "sg-central"
   - timestamp: 2026-01-11T10:30:00Z
   - product_type: "standard_ride"
   ↓
5. [PARALLEL] Pricing API calls:
   a Forecast Service (gRPC) → Read latest PRE-COMPUTED forecast
      - Single Redis read: forecast:sg-central:standard:5min
      - Forecasts are refreshed every 60s by the background
        Forecast Refresher (see below) — NO model inference
        happens on the request path
      - Return: {demand_score: 0.87, confidence: 0.94, computed_at: ...}
   
   b Rule Cache (in-pod, backed by PostgreSQL) → Get pricing rules
      - Return: {base_price: 12.0, min_multiplier: 0.8, max_multiplier: 3.0}

   c Feature Store (Redis) → Current supply snapshot
      - available_drivers, utilization (for the supply factor)
   ↓
6. Pricing Engine computes optimal price:
   - surge_multiplier = f(demand_score, supply_score, rules)
     with per-interval damping (see Data Flow: Pricing Algorithm)
   - final_price = base_price * surge_multiplier
   - factor_breakdown = {demand: 0.45, supply: -0.12, ...}
   ↓
7. Write decision audit (async, non-blocking):
   - Kafka: pricing-decisions topic → ClickHouse (every served price,
     including cache hits, is audited — see Data Storage Strategy)
   ↓
8. Cache result + store quote (async, non-blocking):
   - Redis: SET price:sg-central:standard EX 60 {price_data}  (TTL ±10% jitter)
   - Redis: SET quote:{quote_id} EX 150 {price, context}      (for FR-8 checkout validation)
   ↓
9. Return response to client:
   {
     "price": 15.75,
     "surge_multiplier": 1.31,
     "quote_id": "01JH2K...",
     "valid_until": "2026-01-11T10:32:00Z",
     "factors": {...},
     "trace_id": "abc123"
   }
```

**Latency Budget Breakdown (cache-miss path):**
- API Gateway: 2ms
- Pricing API processing: 3ms
- [parallel] Forecast store read (gRPC + Redis): 3ms | Supply features (Redis): 1ms | Rule cache: <1ms → max = 3ms
- Pricing computation (incl. damping lookup): 2ms
- Response serialization: 2ms
- **Total P50: ~12ms; P99: ~35ms** (budget 50ms — headroom absorbs GC pauses, retries, and tail effects; parallel calls contribute max(), not sum())

### Background Forecast Refresh Loop

The component that makes pre-computed serving possible (satisfies FR-3):

```
Every 60s (high-demand regions) / 300s (others), per (region, product):
1. Forecast Refresher reads latest features from Feature Store
2. Batch ML inference (ONNX): all horizons in one call (~50 inferences/s
   fleet-wide: 200 regions × 3 products × 5 horizons / 60s)
3. Write forecasts to Redis: forecast:{region}:{product}:{horizon} EX 180
4. Emit forecast-updated event (observability + cache warmers)

Failure mode: if a refresh cycle fails, the previous forecast remains
valid (TTL 180s = 3 missed cycles) before the fallback ladder engages.
```

---

## Data Flow: Event Ingestion to Feature Store

```
1. User performs action (e.g., booking, search, cancel)
   ↓
2. Mobile/Web App → Event Ingestion API
   POST /api/v1/events
   {
     "event_type": "booking",
     "region_id": "sg-central",
     "timestamp": "2026-01-11T10:30:00Z",
     "user_id": "hashed_abc123",
     "metadata": {...}
   }
   ↓
3. Event Ingestion Service validates:
   - Schema validation (Avro/Protobuf)
   - Deduplication (idempotency_key)
   - Rate limiting (per user)
   ↓
4. Produce to Kafka:
   Topic: user-events
   Partition: hash(region_id) % num_partitions
   Key: region_id
   Value: {event_data}
   ↓
5. Flink Stream Processor consumes:
   - Event-time windowing (tumbling 1-minute windows)
   - Aggregate by region_id:
     * booking_count_1min
     * search_count_1min
     * cancel_rate_1min
   - Join with supply-events stream:
     * available_drivers
     * driver_utilization
   ↓
6. Flink computes features:
   - rolling_avg_7d (from state store)
   - demand_trend (current vs. historical)
   - seasonality_score (hourly patterns)
   ↓
7. Write to Feature Store (idempotent — replayed events overwrite with identical values):
   - Redis: HMSET features:sg-central:standard_ride {...} EX 120
   - S3 (offline): Parquet files for training
   ↓
8. Feature Store serves:
   - Forecast Refresher (background batch inference)
   - Pricing Engine (supply snapshot on the request path)
   - Training Pipeline (offline batch)
```

---

## Data Storage Strategy

### Hot Data (Redis)
- **Use Case**: Real-time feature serving, forecast store, price/quote cache
- **TTL**: 30-180 seconds (features 120s, forecasts 180s, prices 60s, quotes 150s)
- **Size**: ~50GB (features + forecasts + price/quote entries across active regions)
- **Eviction**: LRU policy

### Warm Data (PostgreSQL)
- **Use Case**: Pricing rules, configs, model deployment metadata, config/rule-change audit
- **Backup**: Daily snapshots, point-in-time recovery
- **Size**: ~50GB — deliberately small. Decision-level audit does NOT live here: at 5K decisions/s that would be ~432M rows/day (>1TB per 30 days), so per-decision audit flows Kafka → ClickHouse instead
- **Queries**: Indexed on region_id, effective_date

### Cold Data (ClickHouse / BigQuery)
- **Use Case**: Historical analytics, decision-level audit trail, model training data
- **Retention**: Raw events 90 days; aggregates and pricing decisions 2 years
- **Size**: ~15TB (raw events ~60GB/day compressed × 90 days ≈ 5.4TB; decision audit ~11GB/day compressed × 2 years ≈ 8TB; aggregates are small)
- **Compression**: Columnar storage (10:1 ratio)

### Archive (S3 Glacier)
- **Use Case**: Regulatory compliance (7 years)
- **Access**: Rare (audit requests)

---

## Security Architecture

### Network Security
- **Perimeter**: VPC with private subnets
- **Ingress**: Only API Gateway publicly accessible
- **Inter-service**: gRPC with mTLS (mutual TLS)
- **Egress**: Restricted to approved external APIs

### Authentication & Authorization
- **External API**: OAuth2 + JWT tokens
- **Internal Services**: Workload identity (SPIFFE/SPIRE)
- **Database**: Connection pooling with IAM roles
- **Kafka**: SASL/SCRAM authentication

### Data Protection
- **In Transit**: TLS 1.3 for all external, mTLS internal
- **At Rest**: AES-256 encryption (KMS-managed keys)
- **PII**: Hashed/anonymized user IDs, no raw PII in logs

### Secrets Management
- **HashiCorp Vault** or AWS Secrets Manager
- Automatic secret rotation (90 days)
- Audit logs for secret access

---

## Deployment Architecture

### Kubernetes Clusters
- **Production**: 3 clusters (us-east-1, eu-west-1, ap-southeast-1)
- **Staging**: 1 cluster (cost optimization)
- **Development**: Local (Docker Compose)

### Namespaces
- `pricing`: pricing API + engine, ingestion API, ML inference, forecast refresher, monitors, report CronJobs (one Helm release)
- `streaming`: Redpanda (Kafka), Flink, Kafka Connect
- `data`: Redis, Redis Cluster, PostgreSQL (CloudNativePG) + PgBouncer, ClickHouse
- `observability`: Prometheus, Alertmanager, Grafana, OTel collector
- `ingress-nginx`: the only namespace allowed to reach the services (NetworkPolicy)

Diagrams at every zoom level, including network topology: [c4-model.md](c4-model.md).

### Scaling Strategy
```yaml
# Horizontal Pod Autoscaler
apiVersion: autoscaling/v2
kind: HorizontalPodAutoscaler
metadata:
  name: pricing-api-hpa
spec:
  scaleTargetRef:
    apiVersion: apps/v1
    kind: Deployment
    name: pricing-api
  minReplicas: 5
  maxReplicas: 50
  metrics:
  - type: Resource
    resource:
      name: cpu
      target:
        type: Utilization
        averageUtilization: 70
  - type: Resource
    resource:
      name: memory
      target:
        type: Utilization
        averageUtilization: 80
  - type: Pods
    pods:
      metric:
        name: http_requests_per_second
      target:
        type: AverageValue
        averageValue: "1000"
```

---

## Capacity Planning

### Design Load (derived in [Capacity Derivation](../docs/problem-statement.md))

| Component | Sustained | Peak | Peak Factor |
|-----------|-----------|------|-------------|
| **API Requests** | 5K/s | 12K/s | 2.4x |
| **Kafka Events** | 22K/s | 50K/s | 2.3x |
| **Redis Ops** | 6K/s | 15K/s | 2.5x |
| **PostgreSQL QPS** | 200/s | 500/s | 2.5x |
| **ML Inference (background refresher)** | 50/s | 200/s | 4x |

Notes: PostgreSQL QPS is low because rules are cached in-pod (60s TTL) and decision audit bypasses it entirely. ML inference is off the request path — its load is `regions × products × horizons / refresh interval`, independent of API traffic; the 95% combined cache hit rate means only ~250/s of API requests even reach the pricing computation. Redis demand dropped ~10x when inference left the request path (no more per-request feature fetches); the cluster is nonetheless provisioned at ~150K ops/s — headroom that covers the 2-year 10x growth projection without resizing.

### Infrastructure Cost (Monthly)

| Component | Cost | Percentage |
|-----------|------|------------|
| Compute (K8s) | $12K | 40% |
| Data Storage | $5K | 17% |
| Kafka/Streaming | $6K | 20% |
| Redis | $4K | 13% |
| Monitoring | $3K | 10% |
| **Total** | **$30K** | **100%** |

---

## Disaster Recovery

### Backup Strategy
- **Database**: Daily full backup, 5-minute PITR
- **Redis**: No backups — intentionally. All Redis data is cache with 30-180s TTLs; after total loss it is rebuilt within ~5 minutes by the Forecast Refresher and Flink replay from Kafka. Snapshotting a cache whose contents expire in minutes would be cargo-cult DR.
- **Kafka**: Topic replication (3x), retention 7 days
- **Models**: Versioned in S3 with immutability

### Recovery Objectives (scoped — these are different failure domains)
- **Pod/AZ failover**: < 30 seconds, automatic (K8s + load balancer) — this is the NFR-3 "automatic failover" target
- **Database primary failover**: 1-2 minutes (managed RDS/Cloud SQL promotion)
- **Full region loss**: RTO 15 minutes (DNS failover + standby warm-up)
- **RPO**: 5 minutes (database), 1 minute (events)

### Failover Procedure
1. DNS failover to healthy region (Route53 health checks)
2. Promote read replica to primary (database)
3. Scale up pods in target region
4. Verify end-to-end smoke tests
5. Monitor for anomalies

---

## Related Documentation

- [C4 Model](c4-model.md) - Context, containers, components, deployment and network topology
- [Sequence Diagrams](sequence-diagrams.md) - Detailed interaction flows
- [Data Flow](data-flow.md) - Deep dive into data pipelines
- [Multi-Region Active-Active](multi-region.md) - Proposed evolution of the region-loss story below
- [Troubleshooting](../docs/troubleshooting.md) - Diagnostic commands by symptom
- [Trade-offs](../docs/trade-offs.md) - Design decisions
- [Failure Scenarios](../docs/failure-scenarios.md) - Fault tolerance
