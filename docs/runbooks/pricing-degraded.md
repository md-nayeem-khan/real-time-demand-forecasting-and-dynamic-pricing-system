# Runbook: pricing degraded / unavailable

Alerts: `PricingDegradedHigh`, `PricingStaticFallback`, `PricingUnavailable`, `CircuitBreakerOpen`,
`PricingRulesStale`, `PricingAuditDropped`. Background: [docs/resilience.md](../resilience.md).

## 1. What is degraded?

```bash
TOKEN=$(curl -s -X POST localhost:8000/api/v1/auth/token -d grant_type=client_credentials \
        -d client_id=oncall-ops -d client_secret=oncall-ops-dev-secret | jq -r .access_token)
curl -s -H "Authorization: Bearer $TOKEN" localhost:8000/api/v1/admin/resilience | jq
```

* `breakers[].state == "open"`: names the dependency
* `rules.source == "defaults_file"` or a large `rules.age_seconds`: PostgreSQL problem
* Grafana: `pricing_decisions_total` by `tier`; `pricing_degraded_total` by `reason`

| reason / symptom | Likely cause | Action |
|---|---|---|
| `forecast_last_known_good`, `forecast_historical_average` | Forecast refresher or ml-inference down; Redis slow | Check `ForecastRefreshStalled`, ml-inference logs ([model-degradation.md](model-degradation.md)) |
| `forecast_static_base_price` | Redis (standalone) down, or no forecasts for > 10 min | Restore Redis; surge is OFF until then (prices = base) |
| `supply_unavailable` / `supply_stale` | Redis Cluster or the Flink supply job | Check `FlinkJobNotRunning`, Redis Cluster health |
| `rules_fallback` | PostgreSQL / PgBouncer down since pod start | Restore DB; pods recover within 30 s on their own |
| `PricingAuditDropped` | Kafka unavailable > buffer (10K decisions) | Restore Kafka; the dropped decisions are lost from the audit trail: record the window for compliance |
| 503 `PRICING_UNAVAILABLE` | Even the static tier failed: a region/product with no rule and no defaults | Check `config/pricing/default_rules.yaml` is in the image; check the request's region |

## 2. Stop surge everywhere (kill switch)

Freeze all surge at 1.0x. A global override needs two people:

```bash
ID=$(curl -s -H "Authorization: Bearer $TOKEN" -X POST localhost:8000/api/v1/admin/overrides \
      -H 'content-type: application/json' \
      -d '{"scope":"global","kind":"freeze","reason":"INC-123 pricing incident","ttl_minutes":120}' | jq -r .id)
# second on-call / pricing admin:
curl -s -H "Authorization: Bearer $TOKEN2" -X POST localhost:8000/api/v1/admin/overrides/$ID/approve
```

The freeze reaches every pod in about 1 s (rule-cache invalidation) and expires on its own after
its TTL. Revoke it with `POST /api/v1/admin/overrides/$ID/revoke` (a reason is required). When
the freeze is lifted, surge ramps back up by at most +0.3x per minute.

## 3. After recovery

Breakers half-open after `open_seconds` (5-15 s) and close after successful probes; nothing to
do by hand. Confirm `pricing_decisions_total{tier="fresh_forecast"}` dominates again.
