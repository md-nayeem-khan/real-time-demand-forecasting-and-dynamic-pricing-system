# Failure Scenarios & Resilience Strategies

## Overview

This document catalogs potential failure scenarios, their impact on system operations, and the mitigation strategies implemented to ensure high availability, data consistency, and graceful degradation. Each scenario includes detection mechanisms, automated responses, and manual intervention procedures.

---

## 1. Kafka Broker Failure

### Scenario Description
One or more Kafka brokers become unavailable due to hardware failure, network partition, or resource exhaustion.

### Impact Assessment

| Severity | Component | Impact |
|----------|-----------|--------|
| **High** | Event Ingestion | Producers cannot write to affected partitions |
| **Medium** | Stream Processing | Consumer rebalancing causes temporary lag |
| **Low** | Pricing API | No direct impact (operates on cached data) |

### Symptoms & Detection

**Monitoring Alerts:**
- Kafka broker down (Prometheus: `kafka_server_replica_manager_under_replicated_partitions > 0`)
- Producer send errors spike (Prometheus: `kafka_producer_send_errors_total`)
- Consumer lag increases (Prometheus: `kafka_consumer_lag > 10000`)

**Logs:**
```
ERROR [Producer] Connection refused to broker kafka-2:9092
WARN [Consumer] Rebalancing in progress
```

**Time to Detection:** < 30 seconds (automated alerting)

---

### Mitigation Strategies

#### Design-Time Protections

1. **Multi-Broker Replication**
   - Replication factor: 3 — data survives the loss of 2 brokers; the cluster stays *writable* through the loss of 1 (min ISR 2 means a second concurrent loss blocks acks=all producers until recovery)
   - Min in-sync replicas (ISR): 2 (ensures durability)
   - Partitions distributed across availability zones

2. **Producer Configuration**
   - `acks=all` with `min.insync.replicas=2` — no acknowledged event can be lost to a single broker failure
   - `enable.idempotence=true` — broker-side dedup of producer retries (no duplicate events from resends)
   - Retries with exponential backoff + jitter; `delivery.timeout.ms=120000`
   - Local buffering absorbs short broker unavailability; buffer-full triggers backpressure to the ingestion API (503 to event producers, never silent drops)

3. **Consumer Group Rebalancing**
   - Multiple consumers in group (auto-rebalance)
   - Static group membership (reduce rebalance storms)
   - Heartbeat interval: 3s, session timeout: 10s

#### Runtime Responses

**Automatic Recovery:**
1. Kafka controller triggers leader election for affected partitions
2. Consumers detect rebalance and reconnect to new leaders
3. Producers retry failed sends with exponential backoff

**Operational Procedures:**
1. **Immediate (0-5 min):**
   - PagerDuty alert to on-call engineer
   - Automated runbook execution (check broker logs, restart if crashed)
   - Traffic rerouted to healthy brokers

2. **Short-term (5-30 min):**
   - Restart failed broker with increased resources
   - Manually reassign partitions if auto-rebalancing stuck
   - Monitor consumer lag recovery

3. **Long-term (>30 min):**
   - Replace failed broker if hardware issue
   - Post-incident review and capacity planning

**Graceful Degradation:**
- Feature computation delayed by 2-5 minutes (acceptable per DA-3 assumption)
- Pricing API continues serving last-known-good forecasts via the fallback ladder (up to 10 min)
- No user-facing impact if recovery within 5 minutes

---

### Validation & Testing

**Chaos Engineering Tests:**
- Monthly: Kill random broker during peak traffic
- Quarterly: Simulate full AZ failure

**Success Criteria:**
- Zero data loss (verified via offset tracking)
- Consumer lag recovery < 10 minutes
- No pricing API errors during failure

---

## 2. Model Inference Timeout / Service Crash

### Scenario Description
ML inference service becomes slow (>10ms P99) or crashes due to memory leak, OOM, or high load. Because inference runs in the **background forecast refresh loop** (not the request path), the immediate effect is that served forecasts stop refreshing and age toward their 180s TTL — API latency is unaffected.

### Impact Assessment

| Severity | Component | Impact |
|----------|-----------|--------|
| **High** | Forecast Freshness | Forecasts stale after 180s (3 missed refresh cycles); fallback ladder engages |
| **High** | Revenue | Potential 5-10% revenue loss if prolonged (prices stop tracking demand) |
| **Low** | User Experience | No latency impact; responses marked `degraded=true` once fallbacks engage |

### Symptoms & Detection

**Monitoring Alerts:**
- Inference latency spike (Prometheus: `inference_duration_seconds_p99 > 0.01` — the 10ms NFR)
- Model service HTTP 5xx errors (Prometheus: `http_requests_total{status=~"5.."}`)
- Memory usage threshold (Prometheus: `container_memory_usage_bytes > 8GB`)
- Forecast staleness (Prometheus: `forecast_age_seconds > 180` for any active region)

**Logs:**
```
ERROR [Refresher] Model inference timeout after 200ms — cycle skipped
WARN  [API] Forecast for sg-central:standard is stale (age 195s), using fallback
```

**Time to Detection:** < 15 seconds

---

### Mitigation Strategies

#### Design-Time Protections

1. **Circuit Breaker Pattern**

   **States:**
   - **Closed**: Normal operation, requests pass through
   - **Open**: After 5 failures, stop sending requests for 30s
   - **Half-Open**: After 30s, try 1 request to test recovery

2. **Timeout Configuration** (inner timeouts must nest inside outer budgets)
   - Forecast store read (request path): 10ms — leaves 40ms of the 50ms API budget for the fallback ladder
   - Refresher → inference call (background): 200ms — generous because it is off the request path; a timed-out cycle is simply retried next interval
   - Client timeout: 200ms (user-facing outer bound)

3. **Bulkhead Pattern**
   - Separate thread pools for critical vs. non-critical requests
   - Resource isolation prevents cascading failures

#### Runtime Responses

**Fallback Hierarchy** (canonical ladder — same one in Trade-offs #10):
1. Pre-computed forecast from the forecast store (≤ 2 min old — normal operation)
2. Last-known-good forecast (up to 10 min old, response marked `degraded=true`)
3. Historical average for this hour/region (from warm cache)
4. Static base price, surge_multiplier = 1.0 (never fail the request)

**Automatic Recovery:**

1. **Health Checks & Auto-Restart**
   - Kubernetes liveness probe: `GET /health` every 10s
   - Restart pod if 3 consecutive failures
   - Readiness probe ensures pod ready before traffic routing

2. **Horizontal Pod Autoscaler (HPA)** — inference/refresher service (the pricing API scales separately at 5-50 pods per NFR-4)
   ```yaml
   minReplicas: 3
   maxReplicas: 20
   metrics:
   - type: Resource
     resource:
       name: cpu
       target:
         type: Utilization
         averageUtilization: 70
   ```

3. **Memory Leak Protection**
   - Pod memory limit: 8GB
   - OOMKilled pods automatically restarted
   - Preemptive restart every 24 hours to clear leaks

**Operational Procedures:**

1. **Immediate (0-2 min):**
   - Circuit breaker opens, traffic uses fallbacks
   - Auto-scaling triggers if load-related
   - PagerDuty alert to on-call

2. **Short-term (2-15 min):**
   - Rollback to previous model version if recent deployment
   - Manually scale up replicas if auto-scaling insufficient
   - Analyze logs for error patterns

3. **Long-term (>15 min):**
   - Emergency model retraining if model degradation suspected
   - Capacity planning if infrastructure undersized
   - Post-incident root cause analysis

---

### Validation & Testing

**Load Testing:**
- Weekly: Sustained 10K req/s for 1 hour
- Monthly: Burst to 25K req/s for 5 minutes

**Chaos Engineering:**
- Quarterly: Terminate random inference pods during peak traffic
- Verify fallback activation and recovery time

**Success Criteria:**
- Fallback activation within 2 seconds of forecast-store read failure or staleness detection
- User-facing error rate < 0.1%
- Revenue impact < 2% during degraded mode

---

## 3. Feature Store / Redis Unavailability

### Scenario Description
Redis cluster becomes unavailable or experiences high latency due to network issues, memory exhaustion, or failover.

### Impact Assessment

| Severity | Component | Impact |
|----------|-----------|--------|
| **High** | Feature Retrieval | Cannot fetch real-time features |
| **High** | Pricing Cache | Increased latency, DB overload |
| **Medium** | Forecast Quality | Degraded accuracy without fresh features |

### Symptoms & Detection

**Monitoring Alerts:**
- Redis cluster down (Prometheus: `redis_up == 0`)
- High latency (Prometheus: `redis_command_duration_seconds_p99 > 0.01`)
- Memory evictions (Prometheus: `redis_evicted_keys_total > 1000`)

**Time to Detection:** < 30 seconds

---

### Mitigation Strategies

#### Design-Time Protections

1. **Multi-Layer Cache**
   ```
   L1 Cache: In-memory LRU (per API pod)
     ↓ miss
   L2 Cache: Redis cluster
     ↓ miss
   L3 Source: PostgreSQL + recompute
   ```

2. **Default Feature Values**
   - Every feature has a defined neutral default: `demand_trend = 0`, `available_drivers = region median`, `weather = seasonal norm`, `event_score = 0`
   - Defaults produce a surge multiplier of ~1.0 (neutral) rather than an error — degraded pricing is conservative, never wild
   - Responses computed on defaults are marked `degraded=true` and counted in the degradation-rate metric

3. **Redis High Availability**
   - Redis Sentinel for automatic failover
   - 6-node cluster: 3 masters + 3 replicas (matches the sizing in [Data Flow](../architecture/data-flow.md))
   - Read replicas for query offloading

#### Runtime Responses

**Automatic Recovery:**

1. **Connection Retry Logic**
   - Exponential backoff 50ms → 1s with jitter, max 3 attempts per request
   - Connection pool health checks evict dead connections; reconnect storms are rate-limited

2. **Circuit Breaker for Redis**
   - After 10 failures, stop querying Redis for 60s
   - Use L1 cache + default features during circuit open

3. **Sentinel Failover**
   - Sentinel detects master failure within 5s
   - Promotes replica to master automatically
   - Client library handles reconnection

**Graceful Degradation:**
- Serve last-known features from per-pod L1 cache for up to 10 minutes (degradation TTL)
- Beyond L1: neutral default features (above) — never an error to the caller
- Forecast quality flag propagates to responses (`degraded=true`); alert fires if >5% of responses are degraded for 10 minutes

**Operational Procedures:**

1. **Immediate:**
   - Sentinel triggers automatic failover
   - Monitor failover completion (<10s expected)

2. **Short-term:**
   - Investigate root cause (memory, network, config)
   - Scale Redis cluster if memory pressure
   - Manually failback after issue resolved

3. **Long-term:**
   - Capacity planning for feature volume growth
   - Review TTL policies to reduce memory usage

---

### Validation & Testing

**Chaos Engineering:**
- Monthly: Kill Redis master during peak traffic
- Verify sentinel failover time < 10s
- Check feature retrieval success rate >99%

---

## 4. Database (PostgreSQL) Failure

### Scenario Description
Primary PostgreSQL instance fails or experiences slow queries (>100ms P99).

### Impact Assessment

| Severity | Component | Impact |
|----------|-----------|--------|
| **Medium** | Pricing Rules | Rule *changes* blocked during failover; reads keep working from caches |
| **Low** | Config Audit | Config-change audit writes queue and retry (decision audit is unaffected — it never touches PostgreSQL) |
| **Low** | API (reads) | Cached data serves most requests |

### Mitigation Strategies

#### Design-Time Protections

1. **Primary-Replica Setup**
   - 1 primary (writes) + 2 replicas (reads)
   - Automatic failover with AWS RDS/Cloud SQL

2. **Read-Write Splitting**
   - Reads (rule fetches, admin queries) → replicas; writes (rule changes, config audit) → primary
   - Rule reads are additionally cached in-pod (60s TTL), so PostgreSQL sees ~200 QPS, not request-rate traffic

3. **Connection Pooling**
   - PgBouncer in transaction mode; ~10 connections per pod, hard cap 200 total
   - Prevents connection exhaustion during pod scale-out (50 pods × uncapped connections would exceed PostgreSQL limits)

#### Runtime Responses

1. **Failover (RDS):**
   - Automatic promotion of replica to primary (60-120s)
   - DNS update to point to new primary

2. **Fallback for Reads:**
   - In-pod rule cache normally refreshes every 60s; during an outage the stale-serve window extends to 1 hour
   - Reads can tolerate staleness — rules change quarterly (BA-4)

3. **Fallback for Writes:**
   - Decision audit is unaffected — it flows Kafka → ClickHouse and never touches PostgreSQL
   - Config/rule-change writes queue and retry against the promoted primary

**Degradation:**
- Rule *reads* keep working from in-pod caches (60s TTL, extended during outage)
- Rule *changes* are briefly unavailable (1-2 min failover window) — acceptable per BA-4 (rules change quarterly, not minutely)

---

## 5. External API Failure (Weather, Events, Traffic)

### Scenario Description
Third-party APIs (weather, traffic, events) become unavailable or rate-limited.

### Impact Assessment

| Severity | Component | Impact |
|----------|-----------|--------|
| **Low** | Forecast Accuracy | 3-5% accuracy degradation |
| **Low** | User Experience | No user-facing impact |

### Mitigation Strategies

1. **Circuit Breaker**
   - After 5 failures, stop querying for 5 minutes
   - Use cached values during circuit open

2. **Default Values**
   - Weather → seasonal norm for the region/hour; traffic_index → hour-of-day median; event_score → 0
   - Missing external signals shrink the event/weather factor contributions toward neutral instead of erroring — the forecast degrades by the documented 3-5% accuracy, nothing else changes

3. **Non-Blocking Enrichment**
   - External data enriches forecast but not required
   - Async calls with timeout (2s max)

---

## 6. Multi-Region Outage

### Scenario Description
Entire AWS region (e.g., us-east-1) becomes unavailable.

### Impact Assessment

| Severity | Component | Impact |
|----------|-----------|--------|
| **Critical** | All Services | Region-specific pricing unavailable |
| **High** | Revenue | 100% revenue loss for that region |

### Mitigation Strategies

**Current state** (full active-active is future work — see [Future Improvements #6](future-improvements.md)):

1. **Regional Isolation**
   - Each geographic super-region (US/EU/APAC) runs an independent stack (SA-5); an outage in one never cascades to the others
   - What replicates across regions: model artifacts and configuration (via S3/CI) — **never user data** (data residency, SP-1/SA-5)

2. **Standby Failover Within the Jurisdiction**
   - A warm standby cluster in a second cloud region *inside the same data-residency jurisdiction* (e.g., us-east-1 → us-west-2)
   - Route53 health checks (30s interval) trigger DNS failover
   - Standby starts in **base-price mode** (static prices, no surge) while Kafka consumers rebuild feature/forecast state from the replicated event stream

3. **What Is Lost and Accepted**
   - Up to RPO of in-flight events (1 min) and recent feature state — rebuilt from Kafka replay
   - Surge pricing is suspended in the failed-over region until state is warm (~10-15 min); base prices keep the marketplace operating

**Recovery Time:**
- DNS failover: 1-5 minutes
- Full pricing capability (state warm): 10-15 minutes → matches the 15-minute RTO in [Disaster Recovery](../architecture/high-level.md)

---

## 7. DDoS Attack / Traffic Spike

### Scenario Description
Sudden traffic spike (10x normal) due to DDoS attack or legitimate viral event.

### Mitigation Strategies

1. **Rate Limiting**
   - Token bucket: 1,000 req/min per user, 5,000 req/min per IP (consistent with the API layer config)
   - Edge enforcement first (WAF/CDN rules) so abusive traffic never reaches origin
   - Adaptive shedding under overload: anonymous/read-only traffic is dropped before authenticated quote requests

2. **Auto-Scaling**
   - HPA scales pods from 5 to 50 within 2 minutes
   - Cluster autoscaler adds nodes within 5 minutes

3. **CDN / WAF**
   - CloudFlare / AWS CloudFront for DDoS protection
   - Rate limiting at edge (before hitting API)

4. **Priority Queuing**
   - Premium users get higher priority
   - Shed low-priority traffic during overload

---

## 8. Model Drift / Accuracy Degradation

### Scenario Description
Model accuracy degrades over time due to changing demand patterns.

### Detection (two speeds — minutes for damage, days for drift)

**Fast: real-time price-sanity alarms** (catch a *bad model* before accuracy metrics can):
- \>20% of quotes hitting the max cap for 5 minutes → page
- Regional mean surge jumps >50% vs. its 1-hour baseline → page
- Surge distribution shift (KS test vs. trailing 24h) → warn
- These fire within **minutes** of a bad model reaching traffic — they are the primary defense, since MAPE needs ground truth that only exists after the forecast horizon elapses

**Slow: accuracy monitoring** (catch gradual *drift*):
- Ground truth: actual demand per (region, product, minute) is computed from the event stream once each horizon elapses, joined to logged predictions in ClickHouse
- Daily model performance report; 7-day rolling MAPE per region
- Alert if 7-day rolling MAPE > 18% for 3 consecutive days (target is < 15%; 18% is the alert threshold, consistent with the [alerting stack](../architecture/high-level.md))

### Mitigation

1. **Kill Switch First** (FR-9)
   - Freeze surge or pin multipliers via the Admin API — propagates in < 5s
   - This is the immediate response to a misbehaving model; retraining comes after

2. **Model Rollback**
   - Instant switch to the previous registered version (kept warm in the inference LRU cache)

3. **Automated Retraining**
   - Trigger emergency retraining if drift detected
   - Retraining completes within 4 hours

4. **A/B Testing**
   - New model tested on 10% traffic before full rollout
   - Automatic rollback if performance worse

---

## Failure Impact Matrix

| Failure Scenario | Detection Time | Recovery Time | User Impact | Revenue Impact | Mitigation Effectiveness |
|------------------|----------------|---------------|-------------|----------------|------------------------|
| Kafka Broker Failure | <30s | 2-5 min | None (if <5min) | 0% | ✅ Excellent |
| Inference Timeout (background) | <15s | <2 min | None (forecast TTL absorbs) | <2% | ✅ Excellent |
| Redis Unavailability | <30s | <10s | Low (L1 + defaults) | <1% | ✅ Excellent |
| Database Failure | <60s | 1-2 min | Low (cached rules) | <5% | ✅ Good |
| External API Failure | <60s | N/A (degraded) | None | <3% | ✅ Good |
| Full Region Outage | <5 min | 15 min (RTO) | High (region, base-price mode) | Partial (region, surge suspended) | ⚠️ Moderate |
| DDoS Attack | <1 min | Varies | Medium (delays) | 10-30% | ⚠️ Moderate |
| Bad Model (mispricing) | **Minutes** (price-sanity alarms) | <5 min (kill switch / rollback) | Medium | <5% | ✅ Good |
| Model Drift (gradual) | 1-3 days (MAPE) | 4-24 hours (retrain) | Low | 5-15% | ⚠️ Moderate |

---

## Resilience Testing Strategy

### Chaos Engineering Schedule

**Weekly:**
- Random pod termination (pricing API, inference service)
- Network latency injection (100ms delay)

**Monthly:**
- Kafka broker failure
- Redis cluster failover
- Database replica lag simulation

**Quarterly:**
- Full AZ failure
- Multi-region failover
- DDoS simulation (load testing)

### Game Days

**Bi-annual:** Full disaster recovery drill
- Scenario: Primary region down
- Team practices failover procedures
- RTO/RPO validation

---

## Related Documentation

- [Problem Statement](problem-statement.md) - Requirements driving resilience needs
- [System Assumptions](assumptions.md) - Assumptions about failure rates
- [Trade-offs](trade-offs.md) - Design decisions favoring availability
