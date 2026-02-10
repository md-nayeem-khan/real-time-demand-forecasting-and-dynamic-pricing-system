# Problem Statement

## Business Context

Modern digital marketplaces—ride-hailing platforms (Uber, Grab, Lyft), hospitality booking engines (Agoda, Booking.com), e-commerce platforms (Amazon, Alibaba), and food delivery services (DoorDash, Deliveroo)—operate in **highly dynamic, volatile environments** where demand patterns fluctuate dramatically based on:

- **Temporal factors**: Time of day, day of week, seasonality, holidays
- **Geographic factors**: Urban density, events, traffic conditions, weather
- **Market dynamics**: Supply availability, competitor pricing, user behavior
- **External shocks**: Concerts, sports events, weather emergencies, breaking news

### The Core Problem

**Static pricing models are fundamentally inadequate** for modern marketplaces because they:

1. **Fail to capture real-time demand shifts**, leading to lost revenue during high-demand periods
2. **Cannot dynamically balance supply and demand**, resulting in inefficient resource utilization
3. **Lack adaptability to market conditions**, causing suboptimal pricing decisions
4. **Miss revenue optimization opportunities** during peak demand windows
5. **Provide poor user experience** when supply is scarce but prices remain static

---

## Real-World Challenges

### 1. Revenue Optimization
- **Problem**: Fixed pricing leaves significant revenue on the table during demand spikes
- **Impact**: 20-40% potential revenue loss during peak periods
- **Example**: New Year's Eve surge in ride-hailing, concert venue proximity pricing

### 2. Supply-Demand Imbalance
- **Problem**: Static prices cannot incentivize supply to match demand fluctuations
- **Impact**: Customer wait times increase, supply saturation in low-demand zones
- **Example**: Driver allocation during rush hour vs. late night

### 3. Competitive Disadvantage
- **Problem**: Competitors with dynamic pricing capture more market share
- **Impact**: Lost customers to more responsive platforms
- **Example**: Hotel rooms during conventions, flight prices near departure dates

### 4. Operational Inefficiency
- **Problem**: Manual price adjustments are slow, inconsistent, and error-prone
- **Impact**: Missed opportunities, pricing inconsistencies across regions
- **Example**: Multi-region pricing coordination during simultaneous events

---

## Objective

Design and implement a **production-grade, distributed backend system** that addresses these challenges by:

### Primary Goals

1. **Real-Time Demand Forecasting**
   - Continuously predict short-term demand (1-60 minutes ahead)
   - Incorporate multiple signal types (historical, real-time, contextual)
   - Achieve forecast accuracy within acceptable business thresholds (MAPE < 15%)

2. **Dynamic Price Computation**
   - Calculate optimal prices within milliseconds of demand changes
   - Apply business rules and constraints (min/max prices, regulatory caps)
   - Support multiple pricing strategies (surge, discount, competitive)

3. **High-Scale Performance**
   - Handle burst traffic during demand spikes (10K+ requests/sec)
   - Maintain sub-50ms P99 latency for pricing API
   - Scale horizontally without service degradation

4. **Operational Reliability**
   - Achieve 99.9% availability with graceful degradation
   - Ensure effectively-once processing semantics for critical events (at-least-once delivery + idempotent, deduplicated sinks)
   - Provide explainable, auditable pricing decisions

---

## Functional Requirements

### FR-1: Event Ingestion
- **Requirement**: Ingest millions of demand signals per day from multiple sources
- **Sources**: User actions, bookings, cancellations, searches, supply updates, external events
- **Volume**: Peak load of 50K events/second
- **Latency**: End-to-end event processing < 5 seconds

### FR-2: Feature Engineering
- **Requirement**: Compute and maintain real-time feature vectors for forecasting
- **Features**: 
  - Time-based: hour, day_of_week, is_holiday, season
  - Location-based: region, urban_density, nearby_events
  - Historical: rolling_avg_demand (7d, 14d, 28d), trend, seasonality
  - Real-time: current_bookings, available_supply, search_volume
- **Freshness**: Features updated within 60 seconds of signal arrival

### FR-3: Demand Forecasting
- **Requirement**: Generate continuous demand forecasts for configurable time horizons
- **Granularity**: Per region, per product type
- **Horizons**: 1min, 5min, 15min, 30min, 60min
- **Update Frequency**: Every minute for high-demand regions, every 5 minutes for others
- **Serving Model**: Forecasts are **pre-computed** by a background refresh loop and served from the forecast store; the pricing request path never invokes model inference synchronously (see SA-1)

### FR-4: Price Computation
- **Requirement**: Calculate dynamic prices based on forecasted demand and business rules
- **Inputs**: Demand forecast, current supply, base price, pricing strategy
- **Constraints**: Min price, max price, regulatory caps, price change rate limits (max multiplier delta of +0.3/-0.2 per 60s interval, enforced by the damping step in the pricing algorithm — see [Data Flow](../architecture/data-flow.md))
- **Output**: Price multiplier, absolute price, confidence score, contributing factors, quote_id

### FR-5: Pricing API
- **Requirement**: Serve pricing decisions via low-latency REST/gRPC APIs
- **Endpoints**:
  - `POST /api/v1/pricing/compute` - Compute price for request
  - `GET /api/v1/forecast/demand` - Retrieve demand forecast
  - `GET /api/v1/pricing/explain` - Explain pricing decision
  - `POST /api/v1/events` - Ingest demand/supply events (idempotent via `idempotency_key`)
- **Versioning**: URL-versioned (`/v1`); breaking changes require a new major version with a 6-month deprecation window
- **Error Semantics**: Structured error body with machine-readable code; `429` on rate limit, `503` only when all fallback tiers are exhausted; degraded responses return `200` with `"degraded": true`
- **SLO**: P99 latency < 50ms, 99.9% availability

### FR-6: Model Management
- **Requirement**: Support versioning, A/B testing, and canary deployments of ML models
- **Capabilities**:
  - Multiple model versions deployed simultaneously
  - Traffic splitting for A/B experiments
  - Rollback mechanism for problematic models
  - Performance comparison dashboards

### FR-7: Explainability & Auditability
- **Requirement**: Provide transparent explanations for pricing decisions
- **Capabilities**:
  - Factor contribution scores (demand: +45%, supply: -12%, etc.)
  - Historical price tracking and audit logs — **every served price is audited, including cache hits** (decision audit flows through Kafka to ClickHouse; see [Data Flow](../architecture/data-flow.md))
  - Regulatory compliance reports
  - Debug mode for internal investigation

### FR-8: Price Quote Integrity
- **Requirement**: A price shown to a customer must be honored at checkout within its validity window
- **Mechanism**: Every price response carries a `quote_id` and `valid_until` (120s); booking requests reference the `quote_id`, and the booking service validates it against the quote store
- **Tolerance Policy**: If the quote has expired, re-quote; if the new price is within +5% of the quoted price, honor the original quote; otherwise require explicit user re-confirmation
- **Testable As**: No booking may complete at a price higher than its referenced quote without a recorded re-confirmation event

### FR-9: Manual Override & Kill Switch
- **Requirement**: Operations can override model-driven pricing within 5 minutes of decision, without a deployment
- **Capabilities**:
  - Freeze surge globally or per region (serve base price)
  - Pin a fixed multiplier per region/product
  - Roll back to a previous model version instantly
- **Controls**: RBAC-gated Admin API (`pricing-admin` role); global overrides require two-person approval; all overrides are audit-logged and auto-expire (default TTL 24h)
- **Precedence**: Manual override > business rules > model output
- **Propagation**: Override events publish to the `system-events` topic; API pods invalidate rule caches within 5 seconds

---

## Non-Functional Requirements

### NFR-1: Latency & Freshness
| Component | Target | Rationale |
|-----------|--------|-----------|
| Pricing API (P99) | < 50ms | Real-time user experience |
| Model Inference | < 10ms | Background refresh loop budget |
| Feature Retrieval | < 5ms | Hot cache performance |
| Forecast Generation | < 100ms | Background computation |
| **Price Propagation (end-to-end)** | **< 3 min worst case, ~2 min typical** | Demand spike → feature (window + watermark, ≤90s) → forecast refresh (≤60s) → price re-warm (~15s); see the [freshness budget](../architecture/data-flow.md) |
| Override Propagation | < 5s | Kill switch must act faster than the ML path |

### NFR-2: Throughput
- **Peak Load**: 10,000 pricing requests per second
- **Sustained Load**: 5,000 requests per second during business hours
- **Event Ingestion**: 50,000 events per second during traffic spikes

### NFR-3: Availability
- **Target**: 99.9% uptime (43.2 minutes downtime per month)
- **Recovery**: Automatic failover within 30 seconds for pod/AZ failures (full region loss has a 15-minute RTO — see [Disaster Recovery](../architecture/high-level.md))
- **Degradation**: Graceful degradation with cached prices during partial failures

### NFR-4: Scalability
- **Horizontal Scaling**: Auto-scale the pricing API from 5 to 50 pods based on CPU/memory/queue depth
- **Geographic Distribution**: Region-isolated deployments with regional data residency
- **Data Volume**: Tens of TB of historical event data in the warehouse (raw events retained 90 days, aggregates 2 years); curated training datasets are ~130GB (per-minute region × product demand series over 2 years)

### NFR-5: Data Consistency
- **Critical Path**: Effectively-once processing for booking/cancellation events — at-least-once Kafka delivery combined with idempotency-key deduplication at ingestion and idempotent feature-store writes
- **Feature Store**: Eventual consistency acceptable (< 60s staleness)
- **Pricing Cache**: Strong consistency not required, TTL-based expiration; quote integrity guaranteed via FR-8, not cache consistency

### NFR-6: Observability
- **Metrics**: 100% API instrumentation with RED metrics (Rate, Errors, Duration)
- **Logging**: Structured logs with correlation IDs for distributed tracing
- **Alerting**: Sub-5-minute detection of SLO violations (latency, error rate, price sanity)

### NFR-7: Security
- **Authentication**: OAuth2/JWT for API access
- **Authorization**: Role-based access control (RBAC)
- **Encryption**: TLS 1.3 in transit, AES-256 at rest
- **Compliance**: GDPR, CCPA data handling requirements

---

## Capacity Derivation (Back-of-Envelope)

The scale targets above are derived bottom-up from an assumed marketplace footprint, so that infrastructure parameters follow from the numbers rather than the reverse:

- **Marketplace footprint**: ~200 regions × 3 product types; ~5M bookings/day; ~100K active supply partners
- **User events**: ~30 funnel events per booking (searches, views, quotes) → ~150M user events/day
- **Supply events**: 100K drivers × 1 location ping / 5s → ~1.7B pings/day (**dominates event volume**)
- **Total event stream**: ~1.9B events/day ≈ **22K events/s average**, bursting to **50K/s** during peaks → matches FR-1
- **Pricing QPS**: ~300M quote-generating requests/day ≈ 3.5K/s average, ~3x peak factor → **10K req/s peak** → matches NFR-2
- **Kafka partitions**: 50K events/s peak ÷ ~4-5K events/s per-partition throughput target → **12 partitions per topic**
- **Forecast inference load**: 200 regions × 3 products × 5 horizons ÷ 60s refresh → **~50 batch inferences/s** (background, off the request path)
- **Redis ops**: 10K peak API req/s × ~40% L1 miss ≈ 4K L2 price reads, plus ~1.5K compute-path reads (forecast + supply features, request-coalesced), ~0.5K quote writes, and refresher/Flink writes → **~6K ops/s sustained, ~15K peak**. The 6-node cluster is provisioned at ~150K ops/s — deliberate 10x headroom that absorbs the 2-year 10x growth projection without resizing

---

## Technical Challenges

### Challenge 1: Real-Time ML Inference at Scale
- **Problem**: Traditional batch ML doesn't support millisecond-latency inference
- **Constraints**: Model complexity vs. inference speed trade-off
- **Approach**: Lightweight tree-based models, ONNX optimization, model quantization

### Challenge 2: Event-Time vs Processing-Time Semantics
- **Problem**: Out-of-order events in distributed streaming systems
- **Constraints**: Late-arriving data can skew demand calculations
- **Approach**: Watermarking, windowing strategies, idempotent processing

### Challenge 3: Cold Start Problem
- **Problem**: No historical data for new regions or product types
- **Constraints**: Cannot forecast demand without sufficient training data
- **Approach**: Transfer learning from similar regions, default conservative pricing

### Challenge 4: Feature Freshness vs. Consistency
- **Problem**: Real-time features may be inconsistent across services
- **Constraints**: Distributed caching introduces staleness
- **Approach**: Feature store with TTL-based expiration, version tagging

### Challenge 5: Model Drift Detection
- **Problem**: Demand patterns change over time, degrading model accuracy
- **Constraints**: Silent failures can lead to systematic mispricing
- **Approach**: Continuous monitoring, automated retraining triggers, A/B testing

### Challenge 6: Fault Tolerance in Streaming Pipelines
- **Problem**: Kafka broker failures, consumer crashes, network partitions
- **Constraints**: Must maintain effectively-once semantics for financial data (duplicates must be invisible in results, even though delivery is at-least-once)
- **Approach**: Idempotent consumers and sinks, transactional producers, checkpointing, ingestion-time deduplication

---

## Success Criteria

### Business Metrics (directional targets — validated post-launch via A/B measurement)
1. **Revenue Lift**: 15-25% increase in gross merchandise value (GMV) during peak periods
2. **Conversion Rate**: 10-15% improvement in booking conversion
3. **Supply Utilization**: 20-30% better supply-demand matching
4. **Customer Satisfaction**: NPS within ±2 points of pre-launch baseline while optimizing pricing

### Technical Metrics
1. **API Latency**: P99 < 50ms sustained for 30 days
2. **Availability**: 99.9% uptime over 90-day rolling window
3. **Forecast Accuracy**: MAPE < 15% for 1-hour ahead predictions
4. **Incident Response**: Mean time to recovery (MTTR) < 15 minutes

### Operational Metrics
1. **Deployment Frequency**: Daily deployments without downtime
2. **Rollback Time**: < 5 minutes for problematic releases
3. **On-Call Load**: < 2 pages per week outside business hours

---

## Out of Scope

Explicitly excluded from this system's scope (and from the docs in this repository):

- **Personalized / user-level pricing** — all pricing is region × product level (see SP-1); user segmentation is future work with its own compliance review
- **Payments, billing, and invoicing** — the system quotes prices; charging them is a downstream concern
- **Supply dispatch and matching** — driver allocation is a separate system; we only consume supply signals
- **Competitor price scraping/repricing** — competitive strategy inputs are out of scope for v1
- **Long-horizon forecasting (> 1 hour)** — strategic capacity planning is served by offline analytics, not this system
- **Real-time online learning** — models retrain offline weekly (SA-4); online learning is on the roadmap only
- **Client SDKs and mobile UX** — API consumers are responsible for presentation of prices and surge messaging

---

## Target Users & Stakeholders

### Primary Users
- **End Customers**: Receive transparent, fair pricing based on real-time conditions
- **Supply Partners**: Clear incentives to work during high-demand periods

### Internal Stakeholders
- **Pricing Teams**: Configure pricing strategies and business rules
- **Data Scientists**: Train, evaluate, and deploy forecasting models
- **Operations**: Monitor system health and respond to incidents
- **Finance**: Analyze pricing effectiveness and revenue impact
- **Compliance**: Ensure regulatory adherence and auditability

---

## Comparison with Industry Standards

| Company | Pricing Model | Key Insight |
|---------|---------------|-------------|
| **Uber** | Surge pricing with demand-based multipliers | Real-time demand spikes trigger 1.2-5.0x price increases |
| **Agoda** | Time-to-booking and occupancy-based dynamic pricing | Prices increase as availability decreases and booking date approaches |
| **Amazon** | Competitive pricing with ML-driven repricing | Millions of price changes per day based on competitor signals |
| **Grab** | GrabShare discount optimization | Dynamic discounts to incentivize shared rides during congestion |

**Our Approach**: Combines best practices from all above with additional focus on **explainability**, **regulatory compliance**, and **operational excellence**.

---

## Related Documentation

- [System Assumptions](assumptions.md) - Design constraints and business assumptions
- [Trade-offs Analysis](trade-offs.md) - Key architectural decisions
- [Failure Scenarios](failure-scenarios.md) - Fault tolerance strategies
