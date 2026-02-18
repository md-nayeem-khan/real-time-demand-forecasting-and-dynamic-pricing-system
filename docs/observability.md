# Observability

Metrics (Prometheus), traces (OpenTelemetry -> Jaeger), logs (structlog JSON -> Filebeat -> Logstash -> Elasticsearch),
dashboards (Grafana) and paging (Alertmanager -> PagerDuty). `make up-observability` / `make up-logging`.

## Metrics: one definition, three consumers
`src/common/metrics.py` defines every metric once. Alert rules and dashboards reference them by name, and
`tests/unit/test_observability_contract.py` **fails CI if a rule or dashboard queries a metric that does not exist**
(or a renamed one), if an alert lacks a severity/summary, if a runbook link is dead, or if the generated dashboards are stale.
External metrics (Redpanda, Redis, Postgres, ClickHouse, Flink) are allow-listed by prefix.

RED metrics for every HTTP service come from one ASGI middleware. Route labels are the route *template*
(`/api/v1/events`), never the raw URL, so cardinality stays bounded.

## Dashboards (`deployments/observability/grafana/dashboards`, generated)
`python scripts/gen_grafana_dashboards.py` regenerates them (CI runs `--check`).
| Dashboard | Answers |
|---|---|
| API: latency, errors, throughput | Are we inside the P99 < 50 ms / 99.9 % SLO? Which route/service? Error-budget burn. |
| Kafka / Redpanda | Consumer lag, under-replicated partitions, producer delivery/DLQ/queue depth. |
| Feature store: freshness and quality | Per-group update lag vs its threshold, stale/missing counts, null/outlier/drift. |
| ML: inference latency and accuracy | P99 vs the 10 ms budget, rolling MAPE vs 15 %. |
| Business | Demand, conversion, top regions (ClickHouse) and ingestion throughput. |
| Data stores | Redis, Postgres, ClickHouse, Flink checkpoints. |

## Alerts (`prometheus/rules`)
* **SLO**: P99 > 50 ms; 5xx > 1 %; **multi-window multi-burn-rate** availability alerts (14.4x over 1 h *and* 5 min pages;
  6x over 6 h *and* 30 min opens a ticket). Requiring both windows stops pages that linger after recovery.
* **Streaming**: consumer lag > 50 K, under-replicated partitions, DLQ writes, *lost* messages (DLQ write also failed), producer queue backlog.
* **Features/ML**: stale / missing features, monitor dead, null/outlier/drift, MAPE > 18 %, inference P99 > 10 ms.
* **Infra**: target down, Redis memory, Postgres connections, Flink job/checkpoints.

Critical -> PagerDuty immediately, warning -> grouped and repeated every 4 h; a firing critical inhibits the matching warning.
The PagerDuty key is read from a file materialised from `PAGERDUTY_ROUTING_KEY`; unset locally means a no-op receiver
(alerts remain visible at http://localhost:9093). Every alert with a `runbook` annotation links a file under `docs/runbooks`.

## Tracing
Services export all spans to the OTel Collector, which does **tail sampling**: 100 % of error traces, 100 % of traces
slower than 100 ms, 1 % of the rest. The decision is made in the collector because only it sees the whole trace.
Log lines carry `trace_id`/`span_id`, so Kibana -> Jaeger is one click.

## Logging
`src/common/logging.py` emits one JSON object per line with `service`, `env`, `trace_id` and PII keys redacted.
Logstash maps them to ECS-style fields (`log.level`, `service.name`, `trace.id`), scrubs anything that looks like an e-mail
address as a second line of defence, and writes daily `pricing-logs-*` indices with a strict template.

## Not verified here
PagerDuty delivery (needs a real integration key) and production ELK sizing. Everything else is covered by the contract tests above or by running the Compose profiles locally.
