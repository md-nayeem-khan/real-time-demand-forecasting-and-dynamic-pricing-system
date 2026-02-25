# Resilience (issue #20)

Every call to an external dependency goes through a **Guard**:

```
timeout  ->  circuit breaker  ->  retry (idempotent reads only)
```

Code: [src/resilience/](../src/resilience/). Policy: [config/resilience.yaml](../config/resilience.yaml).
Tests: [tests/unit/test_resilience_policies.py](../tests/unit/test_resilience_policies.py) check the
policy file, the patterns, and that the degradation table below is what the pricing engine does.

## Patterns

| Pattern | Behaviour | Why |
|---|---|---|
| Timeout | A hard budget per call (10 ms for request-path Redis reads, 50 ms for inference, 500 ms for PostgreSQL). | A hung dependency becomes a failure the breaker can see, instead of a stuck request. |
| Circuit breaker | Opens when the failure rate reaches the threshold over the last N calls (and at least `min_calls` were seen). Slow calls count as failures. While open, calls fail fast. After `open_seconds`, a few half-open probes decide whether to close it. | A rate over a sliding window catches a dependency that fails 40% of the time, which a consecutive-failure counter would miss at 5K req/s. Failing fast frees the latency budget for the fallback. |
| Retry | Exponential backoff with jitter (full, equal or decorrelated). Only transient errors are retried (connection, timeout). It never retries an open circuit, and it is bounded by `deadline_ms`. | A retry that cannot finish inside the budget is worse than going straight to the fallback tier. |
| Fallback chain | Tiers are tried in order. A miss or an error falls through. The result records which tier served it and whether that is degraded. Only an all-tiers failure raises. | One dependency failing never fails a request. |

Breaker state per dependency: metric `circuit_breaker_state` (0 closed, 1 half-open, 2 open);
`GET /api/v1/admin/resilience` (scope `ops:read`); and `/ready`, which reports open breakers but
stays 200 (see below).

## Graceful degradation (pricing API)

| Dependency down | Behaviour | Response |
|---|---|---|
| Forecast store (Redis) | Ladder: `fresh_forecast` → `last_known_good` (≤ 10 min) → `historical_average` (hour of week) → `static_base_price` | 200, `degraded: true`, `fallback_tier` set |
| Feature store (Redis Cluster) | Supply factor neutral (0): never surge on missing or stale supply data | 200, `degraded: true` (`supply_unavailable` / `supply_stale`) |
| PostgreSQL | In-pod rule cache keeps serving the last good snapshot. A pod that never loaded rules uses [config/pricing/default_rules.yaml](../config/pricing/default_rules.yaml) | 200; `degraded: true` on the defaults file or a snapshot older than 5 min |
| Redis (cache) | L1 still works. Quotes, damping state and the explain fast path use pod-local memory. Rate limiting falls back to pod-local buckets | 200, not degraded |
| Kafka (audit) | Bounded in-memory buffer (10K). When full, the oldest records are dropped and counted in `pricing_audit_events_total{outcome="dropped"}` | 200, not degraded |
| ML inference | Forecasts stay in Redis for 180 s (3 missed refresh cycles), then the ladder above applies | 200 |
| ClickHouse | Only `explain` for decisions older than 15 min is affected | explain: 503 `EXPLAIN_UNAVAILABLE` |
| **Everything** | Even the static tier cannot answer (no rule at all) | **503 `PRICING_UNAVAILABLE`**, `Retry-After: 1` |

Readiness (`/ready`) is true as soon as rules are loaded, from PostgreSQL or the defaults file.
Every other dependency has a fallback, so pulling pods out of the Service for one of them would
turn a degradation into an outage.

## Damping state when a fallback serves

The surge state is stored per experiment arm in Redis (`surge:{region}:{product}:{arm}`). A
fallback tier still goes through damping, so falling back from 2.0× to the static tier ramps down
by 0.2× per minute rather than dropping to 1.0× at once. Lifting a freeze override ramps up by
+0.3× per minute.

## Failure drills (manual, local stack)

```bash
docker compose -f deployments/docker/docker-compose.yml stop redis      # forecast/cache down
curl -s -H "Authorization: Bearer $TOKEN" -X POST localhost:8000/api/v1/pricing/compute \
     -H 'content-type: application/json' -d '{"region_id":"sg-central","product_type":"standard_ride"}' | jq '.degraded,.fallback_tier'
# -> true, "static_base_price"; circuit_breaker_state{dependency="forecast_store"} == 2
docker compose -f deployments/docker/docker-compose.yml start redis     # breaker half-opens, then closes
```
