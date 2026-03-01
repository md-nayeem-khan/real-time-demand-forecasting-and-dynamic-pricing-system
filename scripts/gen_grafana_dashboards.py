"""Generate the Grafana dashboards under deployments/observability/grafana/dashboards.

Dashboards are *generated* so the JSON stays consistent (shared layout, units, thresholds)
and reviewable as ~40 lines of Python per dashboard rather than thousands of lines of JSON.
The generated files are committed: Grafana provisions them from disk, no build step at runtime.

    python scripts/gen_grafana_dashboards.py          # (re)write the JSON files
    python scripts/gen_grafana_dashboards.py --check  # exit 1 if the committed JSON is stale (CI)
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "deployments/observability/grafana/dashboards"
PROM = {"type": "prometheus", "uid": "prometheus"}
CH = {"type": "grafana-clickhouse-datasource", "uid": "clickhouse"}

GREEN, YELLOW, RED = "green", "yellow", "red"


class Dash:
    def __init__(
        self, uid: str, title: str, tags: list[str], refresh: str = "15s", time_from: str = "now-1h"
    ) -> None:
        self.uid, self.title, self.tags, self.refresh = uid, title, tags, refresh
        self.time_from = time_from
        self.panels: list[dict] = []
        self._id = 0
        self._x = 0
        self._y = 0
        self._row_h = 0
        self.templating: list[dict] = []

    # ---- layout ---------------------------------------------------------------------
    def _place(self, w: int, h: int) -> dict:
        if self._x + w > 24:
            self._x, self._y, self._row_h = 0, self._y + self._row_h, 0
        pos = {"x": self._x, "y": self._y, "w": w, "h": h}
        self._x += w
        self._row_h = max(self._row_h, h)
        return pos

    def row(self, title: str) -> None:
        self._x, self._y, self._row_h = 0, self._y + self._row_h, 0
        self._id += 1
        self.panels.append(
            {
                "id": self._id,
                "type": "row",
                "title": title,
                "collapsed": False,
                "gridPos": {"x": 0, "y": self._y, "w": 24, "h": 1},
                "panels": [],
            }
        )
        self._y += 1

    def _panel(
        self,
        kind: str,
        title: str,
        targets: list[dict],
        w: int,
        h: int,
        unit: str,
        thresholds: list[tuple[float | None, str]] | None,
        description: str = "",
        ds: dict = PROM,
        extra_defaults: dict | None = None,
        options: dict | None = None,
    ) -> None:
        self._id += 1
        steps = [{"color": c, "value": v} for v, c in (thresholds or [(None, GREEN)])]
        defaults = {"unit": unit, "thresholds": {"mode": "absolute", "steps": steps}}
        defaults.update(extra_defaults or {})
        self.panels.append(
            {
                "id": self._id,
                "type": kind,
                "title": title,
                "description": description,
                "datasource": ds,
                "gridPos": self._place(w, h),
                "fieldConfig": {"defaults": defaults, "overrides": []},
                "options": options or {},
                "targets": [
                    {"datasource": ds, "refId": chr(65 + i), **t} for i, t in enumerate(targets)
                ],
            }
        )

    def timeseries(
        self, title, exprs, unit="short", w=12, h=8, threshold=None, desc="", stack=False
    ):
        """exprs: [(promql, legend)]. `threshold` draws a dashed SLO line."""
        defaults = {
            "custom": {
                "lineWidth": 1,
                "fillOpacity": 10,
                "stacking": {"mode": "normal" if stack else "none"},
                "thresholdsStyle": {"mode": "dashed" if threshold is not None else "off"},
            }
        }
        th = [(None, GREEN)] + ([(threshold, RED)] if threshold is not None else [])
        self._panel(
            "timeseries",
            title,
            [{"expr": e, "legendFormat": legend} for e, legend in exprs],
            w,
            h,
            unit,
            th,
            desc,
            extra_defaults=defaults,
            options={
                "legend": {
                    "displayMode": "table",
                    "placement": "bottom",
                    "calcs": ["lastNotNull", "max"],
                },
                "tooltip": {"mode": "multi", "sort": "desc"},
            },
        )

    def stat(self, title, expr, unit="short", w=6, h=4, thresholds=None, desc=""):
        self._panel(
            "stat",
            title,
            [{"expr": expr}],
            w,
            h,
            unit,
            thresholds,
            desc,
            options={
                "reduceOptions": {"calcs": ["lastNotNull"]},
                "colorMode": "background",
                "graphMode": "area",
            },
        )

    def table_sql(self, title, sql, w=12, h=8, unit="short"):
        self._panel(
            "table",
            title,
            [{"rawSql": sql, "format": 1, "queryType": "sql"}],
            w,
            h,
            unit,
            None,
            ds=CH,
        )

    def stat_sql(self, title, sql, unit="short", w=6, h=4, thresholds=None, desc=""):
        """Single-value ClickHouse panel; ``sql`` returns one row with one numeric column."""
        self._panel(
            "stat",
            title,
            [{"rawSql": sql, "format": 1, "queryType": "sql"}],
            w,
            h,
            unit,
            thresholds,
            desc,
            ds=CH,
            options={
                "reduceOptions": {"calcs": ["lastNotNull"]},
                "colorMode": "value",
                "graphMode": "none",
            },
        )

    def timeseries_sql(self, title, sql, w=12, h=8, unit="short"):
        self._panel(
            "timeseries",
            title,
            [{"rawSql": sql, "format": 0, "queryType": "timeseries"}],
            w,
            h,
            unit,
            None,
            ds=CH,
            extra_defaults={"custom": {"lineWidth": 1, "fillOpacity": 10}},
        )

    def variable(self, name: str, query: str, label: str | None = None) -> None:
        self.templating.append(
            {
                "name": name,
                "label": label or name,
                "type": "query",
                "datasource": PROM,
                "query": {"query": query, "refId": f"var_{name}"},
                "refresh": 2,
                "includeAll": True,
                "multi": True,
                "allValue": ".*",
                "current": {"text": "All", "value": "$__all"},
                "sort": 1,
            }
        )

    def build(self) -> dict:
        return {
            "uid": self.uid,
            "title": self.title,
            "tags": ["pricing-system", *self.tags],
            "timezone": "utc",
            "schemaVersion": 39,
            "version": 1,
            "editable": False,
            "refresh": self.refresh,
            "time": {"from": self.time_from, "to": "now"},
            "graphTooltip": 1,
            "panels": self.panels,
            "templating": {"list": self.templating},
            "annotations": {"list": []},
        }


# --------------------------------------------------------------------------------------
def api_overview() -> Dash:
    d = Dash("api-overview", "API: latency, errors, throughput", ["api", "slo"])
    d.variable("service", "label_values(http_requests_total, service)")
    S = 'service=~"$service"'
    d.row("Service level objectives")
    d.stat(
        "P99 latency (SLO < 50ms)",
        f"max(service:http_request_duration_seconds:p99_5m{{{S}}})",
        "s",
        thresholds=[(None, GREEN), (0.03, YELLOW), (0.05, RED)],
    )
    d.stat(
        "5xx ratio (SLO < 0.1%)",
        f"max(service:http_errors:ratio_rate5m{{{S}}})",
        "percentunit",
        thresholds=[(None, GREEN), (0.001, YELLOW), (0.01, RED)],
    )
    d.stat("Requests / s", f"sum(service:http_requests:rate5m{{{S}}})", "reqps")
    d.stat("In flight", f"sum(http_requests_in_flight{{{S}}})", "short")
    d.row("Latency")
    d.timeseries(
        "Latency percentiles",
        [
            (f"service:http_request_duration_seconds:p99_5m{{{S}}}", "p99 {{service}}"),
            (f"service:http_request_duration_seconds:p95_5m{{{S}}}", "p95 {{service}}"),
            (
                f"histogram_quantile(0.5, sum by (service, le) (rate(http_request_duration_seconds_bucket{{{S}}}[5m])))",
                "p50 {{service}}",
            ),
        ],
        "s",
        threshold=0.05,
        desc="Dashed line = 50ms P99 SLO",
    )
    d.timeseries(
        "P99 by route",
        [
            (
                f"histogram_quantile(0.99, sum by (route, le) (rate(http_request_duration_seconds_bucket{{{S}}}[5m])))",
                "{{route}}",
            )
        ],
        "s",
        threshold=0.05,
    )
    d.row("Traffic and errors")
    d.timeseries(
        "Requests by status",
        [(f"sum by (status) (rate(http_requests_total{{{S}}}[1m]))", "{{status}}")],
        "reqps",
        stack=True,
    )
    d.timeseries(
        "5xx ratio and error-budget burn",
        [
            (f"service:http_errors:ratio_rate5m{{{S}}}", "5m {{service}}"),
            (f"service:http_errors:ratio_rate1h{{{S}}}", "1h {{service}}"),
            (f"service:http_errors:ratio_rate6h{{{S}}}", "6h {{service}}"),
        ],
        "percentunit",
        threshold=0.001,
        desc="Dashed line = 0.1% (the 99.9% availability budget)",
    )
    d.row("Ingestion")
    d.timeseries(
        "Events by outcome",
        [("sum by (outcome) (rate(ingestion_events_total[1m]))", "{{outcome}}")],
        "ops",
        stack=True,
        desc="accepted / duplicate (idempotency hit) / invalid / rate_limited / failed",
    )
    d.timeseries(
        "Events by type",
        [
            (
                'sum by (event_type) (rate(ingestion_events_total{outcome="accepted"}[1m]))',
                "{{event_type}}",
            )
        ],
        "ops",
        stack=True,
    )
    d.timeseries(
        "Degraded-mode dependencies",
        [
            (
                "sum by (service, dependency) (increase(dependency_degraded_total[5m]))",
                "{{service}} w/o {{dependency}}",
            )
        ],
        "short",
        desc="Non-zero = the service is failing open (e.g. Redis down, idempotency off)",
    )
    return d


def kafka() -> Dash:
    d = Dash("kafka", "Kafka / Redpanda: lag, throughput, producers", ["kafka", "streaming"])
    d.row("Cluster health")
    d.stat(
        "Brokers up",
        'count(up{job="redpanda"} == 1)',
        "short",
        thresholds=[(None, RED), (2, YELLOW), (3, GREEN)],
    )
    d.stat(
        "Under-replicated partitions",
        "sum(redpanda_kafka_under_replicated_replicas)",
        "short",
        thresholds=[(None, GREEN), (1, RED)],
    )
    d.stat(
        "Max consumer lag",
        "max(kafka_consumer_group_lag)",
        "short",
        thresholds=[(None, GREEN), (10000, YELLOW), (50000, RED)],
    )
    d.stat(
        "Dead-lettered (1h)",
        'sum(increase(kafka_producer_messages_total{outcome="dlq"}[1h]))',
        "short",
        thresholds=[(None, GREEN), (1, YELLOW)],
    )
    d.row("Consumer lag")
    d.timeseries(
        "Max lag by consumer group",
        [("max by (group) (kafka_consumer_group_lag)", "{{group}}")],
        "short",
        threshold=50000,
        desc="Lag = how far behind real time the feature pipeline is running",
    )
    d.timeseries(
        "Lag by topic",
        [("sum by (topic) (kafka_consumer_group_lag)", "{{topic}}")],
        "short",
    )
    d.row("Broker throughput")
    d.timeseries(
        "Produce rate by topic",
        [
            (
                'sum by (redpanda_topic) (rate(redpanda_kafka_request_bytes_total{redpanda_request="produce"}[1m]))',
                "{{redpanda_topic}}",
            )
        ],
        "Bps",
        stack=True,
    )
    d.timeseries(
        "Consume rate by topic",
        [
            (
                'sum by (redpanda_topic) (rate(redpanda_kafka_request_bytes_total{redpanda_request="consume"}[1m]))',
                "{{redpanda_topic}}",
            )
        ],
        "Bps",
        stack=True,
    )
    d.row("Producers (application side)")
    d.timeseries(
        "Messages by delivery outcome",
        [("sum by (outcome) (rate(kafka_producer_messages_total[1m]))", "{{outcome}}")],
        "ops",
        stack=True,
        desc="delivered / failed (lost: needs paging) / dlq (poison message parked)",
    )
    d.timeseries(
        "Delivery latency (produce -> broker ack)",
        [
            (
                "histogram_quantile(0.99, sum by (topic, le) (rate(kafka_producer_delivery_seconds_bucket[5m])))",
                "p99 {{topic}}",
            ),
            (
                "histogram_quantile(0.5, sum by (topic, le) (rate(kafka_producer_delivery_seconds_bucket[5m])))",
                "p50 {{topic}}",
            ),
        ],
        "s",
    )
    d.timeseries(
        "Producer queue depth",
        [("max(kafka_producer_queue_messages)", "queued")],
        "short",
        threshold=50000,
    )
    d.timeseries(
        "Retries and transactions",
        [
            ("sum by (topic) (rate(kafka_producer_retries_total[5m]))", "retries {{topic}}"),
            ("sum by (outcome) (rate(kafka_producer_transactions_total[5m]))", "txn {{outcome}}"),
        ],
        "ops",
    )
    return d


def feature_freshness() -> Dash:
    d = Dash("feature-freshness", "Feature store: freshness and quality", ["features", "ml", "slo"])
    d.variable("region", "label_values(feature_update_lag_seconds, region_id)")
    d.variable("group", "label_values(feature_update_lag_seconds, feature_group)")
    sel = 'region_id=~"$region", feature_group=~"$group"'
    d.row("Freshness")
    d.stat(
        "Stale feature groups",
        f"count(feature_stale{{{sel}}} == 1) or vector(0)",
        "short",
        thresholds=[(None, GREEN), (1, YELLOW), (5, RED)],
        desc="Each group is judged against its own max staleness (config/features/feature_groups.yaml)",
    )
    d.stat(
        "Regions with no features",
        'count(feature_missing{region_id=~"$region"} == 1) or vector(0)',
        "short",
        thresholds=[(None, GREEN), (1, RED)],
    )
    d.stat(
        "Worst lag",
        f"max(feature_update_lag_seconds{{{sel}}})",
        "s",
        thresholds=[(None, GREEN), (30, YELLOW), (60, RED)],
    )
    d.stat(
        "Monitor last ran",
        "time() - feature_quality_last_run_timestamp_seconds",
        "s",
        thresholds=[(None, GREEN), (60, YELLOW), (120, RED)],
        desc="If this grows the staleness numbers above are frozen, not good news",
    )
    d.timeseries(
        "Update lag by feature group (max over regions)",
        [(f"max by (feature_group) (feature_update_lag_seconds{{{sel}}})", "{{feature_group}}")],
        "s",
        threshold=60,
        w=24,
        desc="Dashed line = 60s: the real-time supply staleness SLO",
    )
    d.timeseries(
        "Update lag by region",
        [
            (
                f"max by (region_id, feature_group) (feature_update_lag_seconds{{{sel}}})",
                "{{region_id}} / {{feature_group}}",
            )
        ],
        "s",
        w=24,
    )
    d.row("Data quality")
    d.timeseries(
        "Null rate by feature",
        [("feature_null_rate", "{{feature}}")],
        "percentunit",
        threshold=0.05,
    )
    d.timeseries(
        "Outlier rate by feature",
        [("feature_outlier_rate", "{{feature}}")],
        "percentunit",
        threshold=0.02,
    )
    d.timeseries(
        "Drift (PSI vs training reference)",
        [("feature_drift_psi", "{{feature}}")],
        "short",
        threshold=0.25,
        desc="PSI < 0.1 stable, 0.1-0.25 watch, > 0.25 retrain",
    )
    d.timeseries(
        "Quality check cycles",
        [("sum by (outcome) (rate(feature_quality_check_runs_total[5m]))", "{{outcome}}")],
        "ops",
    )
    return d


def ml_inference() -> Dash:
    d = Dash("ml-inference", "ML: inference latency, accuracy and drift", ["ml"])
    req_p99 = "histogram_quantile(0.99, sum by (model_version, le) (rate(ml_inference_request_duration_seconds_bucket[5m])))"
    d.row("Serving (budget: request P99 < 50ms, model P99 < 10ms)")
    d.stat(
        "Request P99",
        f"max({req_p99})",
        "s",
        thresholds=[(None, GREEN), (0.03, YELLOW), (0.05, RED)],
    )
    d.stat(
        "Model P99 (per batch)",
        "max(histogram_quantile(0.99, sum by (model, le) (rate(ml_inference_duration_seconds_bucket[5m]))))",
        "s",
        thresholds=[(None, GREEN), (0.007, YELLOW), (0.01, RED)],
    )
    d.stat("Requests / s", "sum(rate(ml_inference_requests_total[1m]))", "ops")
    d.stat(
        "Error + timeout rate",
        'sum(rate(ml_inference_requests_total{outcome=~"error|timeout"}[5m])) / sum(rate(ml_inference_requests_total[5m]))',
        "percentunit",
        thresholds=[(None, GREEN), (0.005, YELLOW), (0.01, RED)],
    )
    d.timeseries(
        "Request latency by model version",
        [
            (req_p99, "p99 {{model_version}}"),
            (
                "histogram_quantile(0.5, sum by (model_version, le) (rate(ml_inference_request_duration_seconds_bucket[5m])))",
                "p50 {{model_version}}",
            ),
            (
                "histogram_quantile(0.99, sum by (model, le) (rate(ml_inference_duration_seconds_bucket[5m])))",
                "model p99 {{model}}",
            ),
        ],
        "s",
        threshold=0.05,
        w=12,
    )
    d.timeseries(
        "Requests by outcome",
        [
            (
                "sum by (model_version, outcome) (rate(ml_inference_requests_total[5m]))",
                "{{model_version}} {{outcome}}",
            )
        ],
        "ops",
        w=12,
        stack=True,
    )
    d.timeseries(
        "Rollout traffic split",
        [("ml_rollout_traffic_percent", "{{model_version}} ({{role}})")],
        "percent",
        w=12,
    )
    d.timeseries(
        "Batch size (p50 / p99)",
        [
            (
                "histogram_quantile(0.5, sum by (model_version, le) (rate(ml_inference_batch_size_bucket[5m])))",
                "p50 {{model_version}}",
            ),
            (
                "histogram_quantile(0.99, sum by (model_version, le) (rate(ml_inference_batch_size_bucket[5m])))",
                "p99 {{model_version}}",
            ),
        ],
        w=12,
    )
    d.row("Online accuracy: served forecast vs observed bookings (target: MAPE < 15%)")
    d.stat(
        "Worst pooled MAPE",
        "max(ml_model_mape)",
        "percentunit",
        thresholds=[(None, GREEN), (0.15, YELLOW), (0.18, RED)],
    )
    d.stat(
        "Forecast/actual pairs (1h)",
        'sum(ml_model_online_samples{region_id="_all"})',
        desc="Below ~100 per horizon the MAPE is noise",
    )
    d.stat(
        "Model monitor last ran",
        "time() - ml_model_monitor_last_run_timestamp_seconds",
        "s",
        thresholds=[(None, GREEN), (60, YELLOW), (120, RED)],
    )
    d.stat(
        "Forecast refresh age",
        "time() - forecast_refresh_last_success_timestamp_seconds",
        "s",
        thresholds=[(None, GREEN), (90, YELLOW), (180, RED)],
        desc="Forecasts expire 180s after the last refresh",
    )
    d.timeseries(
        "Online MAPE by horizon (all regions)",
        [("ml_model_mape", "{{model}} h={{horizon}}")],
        "percentunit",
        threshold=0.15,
        w=12,
    )
    d.timeseries(
        "Online MAPE by region (5-minute horizon)",
        [
            (
                'ml_model_online_mape{horizon="5", region_id!="_all"}',
                "{{model_version}} {{region_id}}",
            )
        ],
        "percentunit",
        threshold=0.15,
        w=12,
    )
    d.row("Drift vs training (PSI: < 0.1 stable, 0.1-0.25 watch, > 0.25 drifted)")
    d.timeseries(
        "Prediction drift (5-minute forecasts)",
        [("ml_prediction_drift_psi", "{{model_version}} {{region_id}}")],
        threshold=0.25,
        w=8,
    )
    d.timeseries(
        "Share of drifted input features",
        [("ml_feature_drift_share", "{{model_version}}")],
        "percentunit",
        threshold=0.3,
        w=8,
    )
    d.timeseries(
        "Retraining requests",
        [
            (
                "sum by (reason, outcome) (increase(ml_retrain_triggers_total[1h]))",
                "{{reason}} {{outcome}}",
            )
        ],
        w=8,
    )
    d.timeseries_sql(
        "Model performance history (ClickHouse)",
        "SELECT toStartOfHour(evaluated_at) AS time, concat(model_name, ' h=', toString(horizon_min)) AS metric, avg(mape) AS value "
        "FROM model_performance WHERE $__timeFilter(evaluated_at) GROUP BY time, metric ORDER BY time",
        unit="percentunit",
    )
    return d


def business() -> Dash:
    d = Dash("business", "Business: demand and pricing", ["business"], refresh="1m")
    d.row("Demand (from ClickHouse)")
    d.timeseries_sql(
        "Events per hour by type",
        "SELECT hour AS time, 'searches' AS metric, sum(searches) AS value FROM demand_hourly "
        "WHERE $__timeFilter(hour) GROUP BY hour "
        "UNION ALL SELECT hour AS time, 'bookings' AS metric, sum(bookings) AS value FROM demand_hourly "
        "WHERE $__timeFilter(hour) GROUP BY hour "
        "UNION ALL SELECT hour AS time, 'cancels' AS metric, sum(cancels) AS value FROM demand_hourly "
        "WHERE $__timeFilter(hour) GROUP BY hour "
        "ORDER BY time",
        w=24,
    )
    d.timeseries_sql(
        "Search -> booking conversion by region",
        "SELECT hour AS time, region_id AS metric, sum(bookings) / greatest(sum(searches), 1) AS value "
        "FROM demand_hourly WHERE $__timeFilter(hour) GROUP BY hour, region_id ORDER BY time",
        unit="percentunit",
    )
    d.table_sql(
        "Top regions (selected range)",
        "SELECT region_id, sum(searches) AS searches, sum(bookings) AS bookings, uniqMerge(users) AS users "
        "FROM demand_hourly WHERE $__timeFilter(hour) GROUP BY region_id ORDER BY searches DESC LIMIT 20",
    )
    d.row("Pipeline throughput (from Prometheus)")
    d.timeseries(
        "Accepted events / s",
        [
            (
                'sum by (event_type) (rate(ingestion_events_total{outcome="accepted"}[5m]))',
                "{{event_type}}",
            )
        ],
        "ops",
        stack=True,
    )
    d.timeseries(
        "Rate-limited share of traffic",
        [
            (
                'sum(rate(ingestion_events_total{outcome="rate_limited"}[5m])) / clamp_min(sum(rate(ingestion_events_total[5m])), 1e-9)',
                "rate limited",
            )
        ],
        "percentunit",
        threshold=0.05,
    )
    return d


def pricing() -> Dash:
    d = Dash("pricing", "Pricing: decisions, fallbacks, constraints, experiments", ["pricing"])
    d.row("Serving (SLO: P99 < 50ms, 503 only when every tier failed)")
    p99 = 'histogram_quantile(0.99, sum by (le) (rate(http_request_duration_seconds_bucket{service="pricing-api",route="/api/v1/pricing/compute"}[5m])))'
    d.stat("Compute P99", p99, "s", thresholds=[(None, GREEN), (0.03, YELLOW), (0.05, RED)])
    d.stat("Prices / s", "sum(rate(pricing_decisions_total[1m]))", "ops")
    d.stat(
        "Degraded share",
        "sum(rate(pricing_degraded_total[5m])) / clamp_min(sum(rate(pricing_decisions_total[5m])), 1e-9)",
        "percentunit",
        thresholds=[(None, GREEN), (0.01, YELLOW), (0.05, RED)],
    )
    d.stat(
        "Cache hit ratio (L1+L2)",
        'sum(rate(pricing_decisions_total{cached="true"}[5m])) / clamp_min(sum(rate(pricing_decisions_total[5m])), 1e-9)',
        "percentunit",
    )
    d.timeseries(
        "Decisions by forecast tier",
        [("sum by (tier) (rate(pricing_decisions_total[5m]))", "{{tier}}")],
        "ops",
        stack=True,
    )
    d.timeseries(
        "Degraded reasons",
        [("sum by (reason) (rate(pricing_degraded_total[5m]))", "{{reason}}")],
        "ops",
        stack=True,
    )
    d.row("Surge")
    d.timeseries(
        "Surge multiplier p50 / p90 by region",
        [
            (
                "histogram_quantile(0.5, sum by (region_id, le) (rate(pricing_surge_multiplier_bucket[5m])))",
                "p50 {{region_id}}",
            ),
            (
                "histogram_quantile(0.9, sum by (region_id, le) (rate(pricing_surge_multiplier_bucket[5m])))",
                "p90 {{region_id}}",
            ),
        ],
        "short",
        w=12,
    )
    d.timeseries(
        "Constraints applied",
        [("sum by (constraint) (rate(pricing_constraint_applied_total[5m]))", "{{constraint}}")],
        "ops",
        w=12,
    )
    d.row("Resilience")
    d.timeseries(
        "Circuit breaker state (0 closed, 1 half-open, 2 open)",
        [("max by (dependency) (circuit_breaker_state)", "{{dependency}}")],
        "short",
    )
    d.timeseries(
        "Audit pipeline",
        [("sum by (outcome) (rate(pricing_audit_events_total[5m]))", "{{outcome}}")],
        "ops",
    )
    d.stat(
        "Rule cache age",
        "max(pricing_rules_cache_age_seconds)",
        "s",
        thresholds=[(None, GREEN), (60, YELLOW), (300, RED)],
    )
    d.stat("Rate-limited / s", "sum(rate(api_rate_limited_total[5m]))", "ops")
    d.stat(
        "Auth failures / s",
        'sum(rate(auth_events_total{outcome=~"denied|invalid|expired"}[5m]))',
        "ops",
    )
    d.stat(
        "Refresh-token reuse (24h)",
        'sum(increase(auth_events_total{event="refresh",outcome="reuse"}[24h]))',
        "short",
        thresholds=[(None, GREEN), (1, RED)],
    )
    d.row("Experiments")
    d.timeseries(
        "Exposures / s by arm",
        [
            (
                'sum by (experiment, variant) (rate(experiment_events_total{event="exposure"}[5m]))',
                "{{experiment}} {{variant}}",
            )
        ],
        "ops",
        w=12,
    )
    d.timeseries(
        "Conversion rate by arm (conversions / exposures, 1h)",
        [
            (
                'sum by (experiment, variant) (increase(experiment_events_total{event="conversion"}[1h]))'
                ' / clamp_min(sum by (experiment, variant) (increase(experiment_events_total{event="exposure"}[1h])), 1)',
                "{{experiment}} {{variant}}",
            )
        ],
        "percentunit",
        w=12,
    )
    d.timeseries(
        "Revenue per exposure by arm (1h)",
        [
            (
                "sum by (experiment, variant) (increase(experiment_revenue_total[1h]))"
                ' / clamp_min(sum by (experiment, variant) (increase(experiment_events_total{event="exposure"}[1h])), 1)',
                "{{experiment}} {{variant}}",
            )
        ],
        "short",
        w=24,
    )
    return d


def data_stores() -> Dash:
    d = Dash("data-stores", "Data stores: Redis, Postgres, ClickHouse, Flink", ["infra"])
    d.row("Redis")
    d.timeseries(
        "Memory used / max",
        [
            ("redis_memory_used_bytes", "used {{redis}} {{instance}}"),
            ("redis_memory_max_bytes > 0", "max {{redis}} {{instance}}"),
        ],
        "bytes",
    )
    d.timeseries(
        "Commands / s",
        [("sum by (redis) (rate(redis_commands_processed_total[1m]))", "{{redis}}")],
        "ops",
    )
    d.timeseries(
        "Evictions and rejected connections",
        [
            ("sum by (redis) (rate(redis_evicted_keys_total[5m]))", "evicted {{redis}}"),
            ("sum by (redis) (rate(redis_rejected_connections_total[5m]))", "rejected {{redis}}"),
        ],
        "ops",
    )
    d.timeseries(
        "Cluster state",
        [
            ("redis_cluster_state", "ok=1 {{instance}}"),
            ("redis_cluster_known_nodes", "nodes {{instance}}"),
        ],
        "short",
    )
    d.row("PostgreSQL")
    d.timeseries(
        "Connections vs max",
        [
            ("sum(pg_stat_activity_count)", "active+idle"),
            ("max(pg_settings_max_connections)", "max_connections"),
        ],
        "short",
    )
    d.timeseries(
        "Replication lag", [("pg_replication_lag_seconds", "{{instance}}")], "s", threshold=30
    )
    d.timeseries(
        "Transactions / s",
        [
            ("sum(rate(pg_stat_database_xact_commit[1m]))", "commit"),
            ("sum(rate(pg_stat_database_xact_rollback[1m]))", "rollback"),
        ],
        "ops",
    )
    d.row("ClickHouse")
    d.timeseries(
        "Queries and inserts",
        [
            ("rate(ClickHouseProfileEvents_Query[1m])", "queries"),
            ("rate(ClickHouseProfileEvents_InsertedRows[1m])", "rows inserted"),
        ],
        "ops",
    )
    d.timeseries(
        "Active parts (merge pressure)",
        [("ClickHouseAsyncMetrics_NumberOfPartsTotal", "parts")],
        "short",
    )
    d.row("Flink")
    d.timeseries(
        "Checkpoints",
        [
            ("flink_jobmanager_job_numberOfCompletedCheckpoints", "completed"),
            ("flink_jobmanager_job_numberOfFailedCheckpoints", "failed"),
        ],
        "short",
    )
    d.timeseries(
        "Last checkpoint duration", [("flink_jobmanager_job_lastCheckpointDuration", "ms")], "ms"
    )
    d.timeseries(
        "Records in / out per second",
        [
            ("sum(flink_taskmanager_job_task_operator_numRecordsInPerSecond)", "in"),
            ("sum(flink_taskmanager_job_task_operator_numRecordsOutPerSecond)", "out"),
        ],
        "ops",
    )
    return d


# KPI window for the executive stats: the dashboard's selected range, compared with the range
# just before it of the same length.
_KPIS = "business_kpis_hourly WHERE $__timeFilter(hour)"
_PREV = "business_kpis_hourly WHERE hour >= $__fromTime - ($__toTime - $__fromTime) AND hour < $__fromTime"


def executive() -> Dash:
    """Issue #25: the numbers leadership asks for, from ClickHouse business_kpis_hourly
    (migration 007) plus experiment and cost series from Prometheus."""
    d = Dash("executive", "Executive: revenue, conversion, pricing, cost", ["business", "executive"],
             refresh="5m", time_from="now-7d")  # fmt: skip
    d.row("Headline (selected range)")
    d.stat_sql("Revenue (USD)", f"SELECT sum(revenue_usd) FROM {_KPIS}", "currencyUSD")
    d.stat_sql(
        "Revenue vs previous period",
        f"SELECT (SELECT sum(revenue_usd) FROM {_KPIS}) / nullIf((SELECT sum(revenue_usd) FROM {_PREV}), 0) - 1",
        "percentunit",
        thresholds=[(None, RED), (0, GREEN)],
    )
    d.stat_sql(
        "Conversion (bookings / searches)",
        f"SELECT sum(bookings) / greatest(sum(searches), 1) FROM {_KPIS}",
        "percentunit",
    )
    d.stat_sql(
        "Average quoted price (USD)",
        f"SELECT sum(avg_price_usd * price_quotes) / greatest(sum(price_quotes), 1) FROM {_KPIS}",
        "currencyUSD",
    )
    d.stat_sql("Bookings", f"SELECT sum(bookings) FROM {_KPIS}")
    d.stat_sql(
        "Surge minutes (>= 1.5x)",
        f"SELECT sum(surge_minutes) FROM {_KPIS}",
        desc="Minutes in which a region quoted at >= 1.5x, summed over regions and products.",
    )
    d.stat_sql(
        "Average surge multiplier",
        f"SELECT sum(avg_multiplier * price_quotes) / greatest(sum(price_quotes), 1) FROM {_KPIS}",
        "none",
        thresholds=[(None, GREEN), (1.5, YELLOW), (2.0, RED)],
    )
    d.stat_sql(
        "Degraded-price share",
        f"SELECT sum(degraded_share * price_quotes) / greatest(sum(price_quotes), 1) FROM {_KPIS}",
        "percentunit",
        thresholds=[(None, GREEN), (0.01, YELLOW), (0.05, RED)],
    )
    d.row("Trends")
    d.timeseries_sql(
        "Revenue per day (USD) by region",
        "SELECT toStartOfDay(hour) AS time, region_id AS metric, sum(revenue_usd) AS value "
        "FROM business_kpis_hourly WHERE $__timeFilter(hour) GROUP BY time, region_id ORDER BY time",
        unit="currencyUSD",
    )
    d.timeseries_sql(
        "Conversion and average multiplier per hour",
        "SELECT hour AS time, 'conversion' AS metric, sum(bookings) / greatest(sum(searches), 1) AS value "
        "FROM business_kpis_hourly WHERE $__timeFilter(hour) GROUP BY hour "
        "UNION ALL SELECT hour AS time, 'avg multiplier' AS metric, "
        "sum(avg_multiplier * price_quotes) / greatest(sum(price_quotes), 1) AS value "
        "FROM business_kpis_hourly WHERE $__timeFilter(hour) GROUP BY hour ORDER BY time",
    )
    d.timeseries_sql(
        "Surge minutes per hour by region",
        "SELECT hour AS time, region_id AS metric, sum(surge_minutes) AS value "
        "FROM business_kpis_hourly WHERE $__timeFilter(hour) GROUP BY hour, region_id ORDER BY time",
        w=24,
    )
    d.row("Regional performance")
    d.table_sql(
        "Regions (selected range)",
        # display-name aliases: an alias equal to a column name would shadow it in the other aggregates
        "SELECT region_id AS `Region`, round(sum(revenue_usd), 2) AS `Revenue USD`, sum(bookings) AS `Bookings`, "
        "round(sum(bookings) / greatest(sum(searches), 1), 4) AS `Conversion`, "
        "round(sum(avg_price_usd * price_quotes) / greatest(sum(price_quotes), 1), 2) AS `Avg price USD`, "
        "round(sum(avg_multiplier * price_quotes) / greatest(sum(price_quotes), 1), 3) AS `Avg multiplier`, "
        "max(max_multiplier) AS `Max multiplier`, sum(surge_minutes) AS `Surge minutes` "
        f"FROM {_KPIS} GROUP BY region_id ORDER BY `Revenue USD` DESC",
        w=24,
    )
    d.row("A/B experiments (Prometheus)")
    d.timeseries(
        "Conversion rate by arm",
        [(
            'sum by (experiment, variant) (increase(experiment_events_total{event="conversion"}[$__range]))'
            ' / clamp_min(sum by (experiment, variant) (increase(experiment_events_total{event="exposure"}[$__range])), 1)',
            "{{experiment}} / {{variant}}",
        )],
        "percentunit",
        desc="Cumulative over the selected range. Significance: GET /v1/experiments/{id}/report.",
    )  # fmt: skip
    d.timeseries(
        "Revenue per exposure by arm",
        [(
            "sum by (experiment, variant) (increase(experiment_revenue_total[$__range]))"
            ' / clamp_min(sum by (experiment, variant) (increase(experiment_events_total{event="exposure"}[$__range])), 1)',
            "{{experiment}} / {{variant}}",
        )],
        "currencyUSD",
    )  # fmt: skip
    d.row("Cost (request-based estimate, config/finops/cost_model.yaml)")
    d.stat("Projected month (USD)", "sum(cost:monthly_projected_usd:sum_by_team)", "currencyUSD")
    d.stat("Cost per 1M prices (USD)", "cost:usd_per_million_prices", "currencyUSD")
    d.stat(
        "Highest budget use",
        "max(cost:budget_used:ratio)",
        "percentunit",
        thresholds=[(None, GREEN), (0.8, YELLOW), (1.0, RED)],
    )
    d.stat("Hourly burn (USD)", "sum(cost:hourly_usd:sum_by_team)", "currencyUSD")
    d.timeseries(
        "Budget used by team (projected month / budget)",
        [("cost:budget_used:ratio", "{{team}}")],
        "percentunit",
        threshold=1.0,
        w=24,
    )
    return d


def sla() -> Dash:
    """Issue #24: the SLA as contracted (config/ops/sla.yaml), 30-day rolling."""
    d = Dash("sla", "SLA: availability, latency, freshness", ["sla", "ops"], refresh="1m",
             time_from="now-30d")  # fmt: skip
    d.row("30-day rolling vs target")
    d.stat(
        "Pricing availability (target 99.9 %)",
        'sla:availability:ratio_rate30d{service="pricing-api"}',
        "percentunit",
        thresholds=[(None, RED), (0.999, GREEN)],
    )
    d.stat(
        "Pricing P99 (target 50 ms)",
        'sla:latency_p99:seconds_30d{service="pricing-api"}',
        "s",
        thresholds=[(None, GREEN), (0.05, RED)],
    )
    d.stat(
        "Data freshness good minutes (target 99.5 %)",
        "sla:freshness_good:ratio_30d",
        "percentunit",
        thresholds=[(None, RED), (0.995, GREEN)],
    )
    d.stat(
        "Pricing error budget left",
        'sla:availability_error_budget:remaining_30d{service="pricing-api"}',
        "percentunit",
        thresholds=[(None, RED), (0.25, YELLOW), (0.5, GREEN)],
    )
    d.row("Burn")
    d.timeseries(
        "Availability (5m) by service",
        [("sla:availability:ratio_rate5m", "{{service}}")],
        "percentunit",
        threshold=0.999,
    )
    d.timeseries(
        "Requests within 50 ms (5m) by service",
        [("sla:latency_good:ratio_rate5m", "{{service}}")],
        "percentunit",
        threshold=0.99,
    )
    d.timeseries(
        "Error budget remaining (30d) by service",
        [("sla:availability_error_budget:remaining_30d", "{{service}}")],
        "percentunit",
        threshold=0.25,
    )
    d.timeseries(
        "Real-time features fresh (1 = all within budget)",
        [("sla:freshness_good:bool", "fresh")],
        threshold=1,
    )
    return d


DASHBOARDS = {
    "api-overview": api_overview,
    "kafka": kafka,
    "feature-freshness": feature_freshness,
    "ml-inference": ml_inference,
    "business": business,
    "pricing": pricing,
    "data-stores": data_stores,
    "executive": executive,
    "sla": sla,
}


def render(builder) -> str:
    return json.dumps(builder().build(), indent=2, sort_keys=True) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="fail if committed dashboards are stale")
    args = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    stale = []
    for name, builder in DASHBOARDS.items():
        path, text = OUT / f"{name}.json", render(builder)
        if args.check:
            if not path.exists() or path.read_text(encoding="utf-8") != text:
                stale.append(path.name)
        else:
            path.write_text(text, encoding="utf-8", newline="\n")
            print(f"wrote {path.relative_to(OUT.parents[2])}")
    if stale:
        print("stale dashboards (run scripts/gen_grafana_dashboards.py):", ", ".join(stale))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
