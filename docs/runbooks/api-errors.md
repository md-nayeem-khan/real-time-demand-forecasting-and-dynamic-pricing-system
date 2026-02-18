# Runbook: ApiErrorRateHigh / ErrorBudgetFastBurn / ErrorBudgetSlowBurn

**Alert:** 5xx ratio > 1% (5 min), or the 99.9% availability error budget is burning too fast.

## 1. Triage
1. *API* dashboard → **Requests by status**: which status? `503` from ingestion means Kafka produce failed even after retries and DLQ (a broker problem); `500` is a bug.
2. Kibana (`pricing-logs-*`): `log.level: error and service.name: <service>`. Group by `message`. Every log line has a `trace.id` you can paste into Jaeger.
3. Correlate with a deploy (`helm history pricing-system`).

## 2. Actions
- **Bad deploy** → `helm rollback pricing-system <rev>`.
- **Kafka unavailable** → see [kafka-lag.md](kafka-lag.md). Producers retry with jittered backoff, then park the message on `<topic>.dlq`. Check `KafkaProducerFailures`: if it is also firing, messages are being **lost**; escalate immediately.
- **Dependency down** → Redis outages should *not* cause 5xx (fail-open). If they do, that is a bug: capture the trace.

## 3. Burn-rate alerts
- *Fast burn* (14.4× over 1 h and 5 min): ~2% of the monthly budget gone per hour. Treat as an incident.
- *Slow burn* (6× over 6 h and 30 min): file a ticket and fix within the day.
