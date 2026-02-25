"""Prometheus metric definitions shared across services.

Keeping them in one module guarantees a single name/label contract between the
code, the alert rules (deployments/observability/prometheus/rules) and the
Grafana dashboards -- a renamed metric fails `tests/unit/test_observability_contract.py`.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest
from prometheus_client.exposition import CONTENT_TYPE_LATEST

REGISTRY = CollectorRegistry(auto_describe=True)

# Latency buckets tuned around the 50ms API SLO and the 10ms inference budget.
LATENCY_BUCKETS = (0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0)

# --- RED metrics (every HTTP service) ---------------------------------------
HTTP_REQUESTS = Counter(
    "http_requests_total",
    "HTTP requests",
    ["service", "method", "route", "status"],
    registry=REGISTRY,
)
HTTP_LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency",
    ["service", "method", "route"],
    buckets=LATENCY_BUCKETS,
    registry=REGISTRY,
)
HTTP_IN_FLIGHT = Gauge(
    "http_requests_in_flight", "In-flight HTTP requests", ["service"], registry=REGISTRY
)

# --- ingestion --------------------------------------------------------------
EVENTS_RECEIVED = Counter(
    "ingestion_events_total",
    "Events processed by the ingestion API",
    ["event_type", "outcome"],  # accepted|duplicate|invalid|rate_limited|failed
    registry=REGISTRY,
)

DEPENDENCY_DEGRADED = Counter(
    "dependency_degraded_total",
    "Times a non-critical dependency failed and the service continued in degraded mode",
    ["service", "dependency"],
    registry=REGISTRY,
)

# --- Kafka producer ---------------------------------------------------------
KAFKA_PRODUCED = Counter(
    "kafka_producer_messages_total",
    "Kafka messages by delivery outcome",
    ["topic", "outcome"],  # delivered|failed|dlq
    registry=REGISTRY,
)
KAFKA_DELIVERY_LATENCY = Histogram(
    "kafka_producer_delivery_seconds",
    "Produce -> broker ack latency",
    ["topic"],
    buckets=LATENCY_BUCKETS,
    registry=REGISTRY,
)
KAFKA_QUEUE_DEPTH = Gauge(
    "kafka_producer_queue_messages", "Messages waiting in the librdkafka queue", registry=REGISTRY
)
KAFKA_RETRIES = Counter(
    "kafka_producer_retries_total",
    "Application-level produce retries",
    ["topic"],
    registry=REGISTRY,
)
KAFKA_TXN = Counter(
    "kafka_producer_transactions_total",
    "Transactions by outcome",
    ["outcome"],  # committed|aborted
    registry=REGISTRY,
)

# --- Kafka consumer lag (src/streaming/lag_exporter.py: broker-version independent) ----
KAFKA_CONSUMER_LAG = Gauge(
    "kafka_consumer_group_lag",
    "Messages a consumer group is behind the end of the log, summed over a topic's partitions",
    ["group", "topic"],
    registry=REGISTRY,
)
KAFKA_LAG_EXPORTER_LAST_RUN = Gauge(
    "kafka_lag_exporter_last_run_timestamp_seconds",
    "Unix time of the last completed lag collection (alerts if the exporter itself dies)",
    registry=REGISTRY,
)

# --- feature store & quality -------------------------------------------------
FEATURE_LAG = Gauge(
    "feature_update_lag_seconds",
    "Seconds since a feature group was last written, per region",
    ["region_id", "product_type", "feature_group"],
    registry=REGISTRY,
)
FEATURE_STALE = Gauge(
    "feature_stale",
    "1 when the feature group exceeds its max staleness",
    ["region_id", "product_type", "feature_group"],
    registry=REGISTRY,
)
FEATURE_MISSING = Gauge(
    "feature_missing",
    "1 when no feature row exists at all for the key",
    ["region_id", "product_type"],
    registry=REGISTRY,
)
FEATURE_NULL_RATE = Gauge(
    "feature_null_rate", "Null/missing rate over the last window", ["feature"], registry=REGISTRY
)
FEATURE_OUTLIER_RATE = Gauge(
    "feature_outlier_rate", "Out-of-range / outlier rate", ["feature"], registry=REGISTRY
)
FEATURE_DRIFT_PSI = Gauge(
    "feature_drift_psi",
    "Population stability index vs the training reference",
    ["feature"],
    registry=REGISTRY,
)
FEATURE_CHECK_RUNS = Counter(
    "feature_quality_check_runs_total", "Quality check cycles", ["outcome"], registry=REGISTRY
)

# --- ML ---------------------------------------------------------------------
INFERENCE_LATENCY = Histogram(
    "ml_inference_duration_seconds",
    "Model execution time per micro-batch (horizon='all': one call predicts every horizon)",
    ["model", "horizon"],
    buckets=LATENCY_BUCKETS,
    registry=REGISTRY,
)
MODEL_MAPE = Gauge(
    "ml_model_mape",
    "Online MAPE of each served model version, all regions pooled (set by the model monitor)",
    ["model", "horizon"],
    registry=REGISTRY,
)


def render_metrics() -> tuple[bytes, str]:
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST


def instrument_asgi(app, service_name: str) -> None:
    """Attach RED middleware + /metrics to a FastAPI app."""
    from fastapi import Request, Response

    @app.middleware("http")
    async def _red(request: Request, call_next: Callable[[Request], Awaitable[Response]]):
        if request.url.path in ("/metrics", "/health", "/ready"):
            return await call_next(request)
        start = time.perf_counter()
        HTTP_IN_FLIGHT.labels(service_name).inc()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            HTTP_IN_FLIGHT.labels(service_name).dec()
            route = request.scope.get("route")
            route_path = getattr(
                route, "path", "unmatched"
            )  # template, not raw URL: bounded cardinality
            HTTP_REQUESTS.labels(service_name, request.method, route_path, str(status)).inc()
            HTTP_LATENCY.labels(service_name, request.method, route_path).observe(
                time.perf_counter() - start
            )

    @app.get("/metrics", include_in_schema=False)
    async def _metrics() -> Response:
        body, ctype = render_metrics()
        return Response(content=body, media_type=ctype)


FEATURE_MONITOR_LAST_RUN = Gauge(
    "feature_quality_last_run_timestamp_seconds",
    "Unix time of the last completed quality cycle (alerts if the monitor itself dies)",
    registry=REGISTRY,
)

# --- resilience (issue #20) ----------------------------------------------------
CIRCUIT_STATE = Gauge(
    "circuit_breaker_state",
    "Circuit breaker state per dependency: 0 closed, 1 half-open, 2 open",
    ["dependency"],
    registry=REGISTRY,
)
CIRCUIT_CALLS = Counter(
    "circuit_breaker_calls_total",
    "Calls through a circuit breaker",
    ["dependency", "outcome"],  # success|failure|slow|rejected
    registry=REGISTRY,
)
CIRCUIT_TRANSITIONS = Counter(
    "circuit_breaker_transitions_total",
    "Circuit breaker state changes",
    ["dependency", "state"],
    registry=REGISTRY,
)
RETRY_ATTEMPTS = Counter(
    "retry_attempts_total",
    "Retries of dependency calls",
    ["dependency", "outcome"],  # retry|exhausted
    registry=REGISTRY,
)
FALLBACK_TIER = Counter(
    "fallback_tier_total",
    "Fallback chain tier outcomes",
    ["chain", "tier", "outcome"],  # served|miss|error|exhausted
    registry=REGISTRY,
)

# --- ML inference service (issue #11) -------------------------------------------
BATCH_BUCKETS = (1, 2, 4, 8, 16, 32, 64, 128)
INFERENCE_REQUESTS = Counter(
    "ml_inference_requests_total",
    "Inference requests by model version, rollout variant and outcome",
    ["model_version", "variant", "outcome"],  # ok|cached|timeout|error
    registry=REGISTRY,
)
INFERENCE_REQUEST_LATENCY = Histogram(
    "ml_inference_request_duration_seconds",
    "End-to-end inference request latency (queueing + batching + model)",
    ["model_version", "variant"],
    buckets=LATENCY_BUCKETS,
    registry=REGISTRY,
)
INFERENCE_BATCH_SIZE = Histogram(
    "ml_inference_batch_size",
    "Rows per model invocation after micro-batching",
    ["model_version"],
    buckets=BATCH_BUCKETS,
    registry=REGISTRY,
)
INFERENCE_CACHE = Counter(
    "ml_inference_cache_total", "Prediction cache lookups", ["outcome"], registry=REGISTRY
)
MODEL_LOADED = Gauge(
    "ml_model_loaded",
    "1 for every model version loaded in memory",
    ["model_version"],
    registry=REGISTRY,
)
ROLLOUT_TRAFFIC = Gauge(
    "ml_rollout_traffic_percent",
    "Share of traffic routed to a model version",
    ["model_version", "role"],  # champion|canary
    registry=REGISTRY,
)
ROLLOUT_EVENTS = Counter(
    "ml_rollout_events_total",
    "Model rollout state changes",
    ["action"],  # start|advance|promote|rollback|abort
    registry=REGISTRY,
)
FORECAST_REFRESH = Counter(
    "forecast_refresh_total",
    "Forecast refresher cycles per (region, product)",
    ["outcome"],  # ok|missing_features|error
    registry=REGISTRY,
)
FORECAST_REFRESH_LAST = Gauge(
    "forecast_refresh_last_success_timestamp_seconds",
    "Unix time of the last refresher cycle that wrote at least one forecast",
    registry=REGISTRY,
)

# --- model performance monitoring (issue #12) -----------------------------------
MODEL_ONLINE_MAPE = Gauge(
    "ml_model_online_mape",
    "Online MAPE of served forecasts vs observed demand",
    ["model_version", "region_id", "horizon"],
    registry=REGISTRY,
)
MODEL_ONLINE_SAMPLES = Gauge(
    "ml_model_online_samples",
    "Forecast/actual pairs behind ml_model_online_mape",
    ["model_version", "region_id", "horizon"],
    registry=REGISTRY,
)
PREDICTION_DRIFT = Gauge(
    "ml_prediction_drift_psi",
    "PSI of recent predictions vs the training-time prediction distribution",
    ["model_version", "region_id"],
    registry=REGISTRY,
)
FEATURE_DRIFT_SHARE = Gauge(
    "ml_feature_drift_share",
    "Share of model input features whose PSI exceeds the drift threshold",
    ["model_version"],
    registry=REGISTRY,
)
RETRAIN_TRIGGERS = Counter(
    "ml_retrain_triggers_total",
    "Automated retraining requests",
    ["reason", "outcome"],
    registry=REGISTRY,
)
MODEL_MONITOR_LAST_RUN = Gauge(
    "ml_model_monitor_last_run_timestamp_seconds",
    "Unix time of the last completed model-monitor cycle",
    registry=REGISTRY,
)

# --- pricing (issues #13, #14) ----------------------------------------------------
MULTIPLIER_BUCKETS = (0.8, 0.9, 1.0, 1.1, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0, 4.0, 5.0)
PRICING_DECISIONS = Counter(
    "pricing_decisions_total",
    "Served pricing decisions",
    ["region_id", "tier", "cached"],  # tier = fallback tier that produced the forecast
    registry=REGISTRY,
)
SURGE_MULTIPLIER = Histogram(
    "pricing_surge_multiplier",
    "Distribution of served surge multipliers",
    ["region_id"],
    buckets=MULTIPLIER_BUCKETS,
    registry=REGISTRY,
)
PRICING_CONSTRAINTS = Counter(
    "pricing_constraint_applied_total",
    "Times a business / fairness constraint changed the multiplier",
    ["constraint"],
    registry=REGISTRY,
)
PRICING_DEGRADED = Counter(
    "pricing_degraded_total", "Degraded pricing responses", ["reason"], registry=REGISTRY
)
PRICE_CACHE = Counter(
    "pricing_cache_total", "Price cache lookups", ["layer", "outcome"], registry=REGISTRY
)
AUDIT_EVENTS = Counter(
    "pricing_audit_events_total",
    "Pricing decision audit records",
    ["outcome"],  # published|buffered|dropped|failed
    registry=REGISTRY,
)
RULE_CACHE_AGE = Gauge(
    "pricing_rules_cache_age_seconds",
    "Seconds since the in-pod rule cache last refreshed from PostgreSQL",
    registry=REGISTRY,
)

# --- experiments (issue #15) -------------------------------------------------------
EXPERIMENT_EVENTS = Counter(
    "experiment_events_total",
    "Experiment exposures and outcome events",
    ["experiment", "variant", "event"],  # exposure|impression|click|conversion
    registry=REGISTRY,
)
EXPERIMENT_REVENUE = Counter(
    "experiment_revenue_total",
    "Revenue attributed to experiment variants",
    ["experiment", "variant"],
    registry=REGISTRY,
)

# --- API security (issue #17) ------------------------------------------------------
AUTH_EVENTS = Counter(
    "auth_events_total",
    "Authentication / authorisation outcomes",
    ["event", "outcome"],  # token|refresh|verify|rbac  x  ok|denied|invalid|expired|reuse
    registry=REGISTRY,
)
RATE_LIMITED = Counter(
    "api_rate_limited_total",
    "Requests rejected by the API rate limiter",
    ["scope"],
    registry=REGISTRY,
)

# --- privacy & compliance (issue #19) ----------------------------------------------
PRIVACY_REQUESTS = Counter(
    "privacy_requests_total", "GDPR data-subject requests", ["kind", "outcome"], registry=REGISTRY
)
