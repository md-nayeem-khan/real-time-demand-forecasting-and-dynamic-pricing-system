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
| ML: inference latency, accuracy and drift | Request P99 vs 50 ms and model P99 vs 10 ms, errors/timeouts, canary traffic split, online MAPE per horizon and region vs 15 %, prediction/input drift, retraining requests. |
| Business | Demand, conversion, top regions (ClickHouse) and ingestion throughput. |
| Data stores | Redis, Postgres, ClickHouse, Flink checkpoints. |

## Alerts (`prometheus/rules`)
* **SLO**: P99 > 50 ms; 5xx > 1 %; **multi-window multi-burn-rate** availability alerts (14.4x over 1 h *and* 5 min pages;
  6x over 6 h *and* 30 min opens a ticket). Requiring both windows stops pages that linger after recovery.
* **Streaming**: consumer lag > 50 K, under-replicated partitions, DLQ writes, *lost* messages (DLQ write also failed), producer queue backlog.
* **Features**: stale / missing features, monitor dead, null/outlier/drift.
* **ML serving**: inference down, error+timeout rate > 1 %, request P99 > 50 ms, model P99 > 10 ms, forecasts not refreshed for 3 min.
* **ML quality**: online MAPE > 18 % (pooled) or > 30 % (one region), prediction or input drift, retraining requested or failing, model monitor dead.
* **Infra**: target down, Redis memory, Postgres connections, Flink job/checkpoints.

Critical -> PagerDuty immediately, warning -> grouped and repeated every 4 h; a firing critical inhibits the matching warning.
The PagerDuty key is read from a file materialised from `PAGERDUTY_ROUTING_KEY`; unset locally means a no-op receiver
(alerts remain visible at http://localhost:9093). Every alert with a `runbook` annotation links a file under `docs/runbooks`.

## Model performance monitoring (issue #12)
`python -m src.monitoring.service` (Compose profile `inference`, port 8005). It never runs a model. Every 20 s it reads
the served forecasts (Redis) and the feature store:

* **Online accuracy.** A forecast is stored with the end of the demand window its features describe (`as_of_ms`), so
  it is known which minute each horizon predicts. When that minute's `demand_1m` window closes, the observed
  `booking_count_1min` (the training target) is joined and the APE kept for a rolling hour. The result is
  `ml_model_online_mape{model_version, region_id, horizon}`, with `region_id="_all"` pooled; `ml_model_mape` is the
  pooled value.
* **Drift.** PSI against references shipped *inside each model version* (`prediction_reference.json`,
  `feature_reference.json`, written by `src.inference.publish`). The window is a rolling **7 days**, kept as hourly
  counts on the reference bins, and nothing is published until it is 90 % full. Shorter windows were measured to be
  "drifted" from the all-days reference by the calendar alone: replaying unchanged data, 4 h windows gave PSI ≈ 5 and
  a single weekend day 0.3–0.65 per region (weekdays ≈ 0.1). Calendar and location inputs are not drift-checked. Drift
  is therefore a slow, days-scale signal; online accuracy (1 h window) is the fast one.
* **Retraining.** Only for the champion, only after a breach lasts 5 min, at most once per 24 h (cooldown claimed in
  Redis, so replicas never double-fire). The request goes to `RETRAIN_WEBHOOK_URL` as a GitHub `repository_dispatch`
  (`.github/workflows/retrain.yml`: train, validation gates, publish). Without a URL it is logged and counted as
  `dry_run`. A new model still has to pass the canary rollout; a degrading *canary* is rolled back, not retrained.

Latency and error rates are the inference server's own metrics (`ml_inference_request_duration_seconds`,
`ml_inference_duration_seconds` for pure model time, `ml_inference_requests_total{outcome}`).

## Tracing
Services export all spans to the OTel Collector, which does **tail sampling**: 100 % of error traces, 100 % of traces
slower than 100 ms, 1 % of the rest. The decision is made in the collector because only it sees the whole trace.
Log lines carry `trace_id`/`span_id`, so Kibana -> Jaeger is one click.

## Logging
`src/common/logging.py` emits one JSON object per line with `service`, `env`, `trace_id` and PII keys redacted.
Logstash maps them to ECS-style fields (`log.level`, `service.name`, `trace.id`), scrubs anything that looks like an e-mail
address as a second line of defence, and writes daily `pricing-logs-*` indices with a strict template.

## Not verified here
PagerDuty delivery (needs a real integration key), production ELK sizing, and the retrain webhook against a real GitHub repository. Everything else is covered by the contract tests above or by running the Compose profiles locally.
