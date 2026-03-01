# Runbook: SLA at risk or missed

Alerts: `SlaErrorBudgetLow`, `SlaAvailabilityBreached`, `SlaLatencyBudgetLow`,
`DataFreshnessSlaAtRisk`. Targets: [config/ops/sla.yaml](../../config/ops/sla.yaml). Rules:
`deployments/observability/prometheus/rules/sla.yml`.

These alerts look at 30 days, so they are not about *now*. Whatever is burning the budget right
now has its own alert (`ErrorBudgetFastBurn`, `ApiLatencySloBreach`, `DataFreshnessSlaBreach`)
and runbook; this one is about the policy.

## 1. Where did the budget go?

```promql
# availability per day over the last 30 days (spot the incident days)
1 - sum by (service) (increase(http_requests_total{service="pricing-api",status=~"5.."}[1d]))
  / sum by (service) (increase(http_requests_total{service="pricing-api"}[1d]))
```

Grafana *API* dashboard, error-budget row, 30-day range. Match the bad days to incidents.

## 2. Apply the error-budget policy

| Budget left | Policy |
|---|---|
| < 25 % (`SlaErrorBudgetLow`) | **Release freeze** for the service: only reliability fixes and rollbacks ship. Announce it in `#pricing-eng`. Lifted when the 30-day budget is back above 25 %. |
| ≤ 0 (`SlaAvailabilityBreached`) | SLA missed: post-incident review within 5 business days even if no single incident was SEV1; account managers informed (credits per contract). |

## 3. Latency budget

`SlaLatencyBudgetLow`: fewer than 99 % of pricing requests within 50 ms over 30 days. Usually a
slow drift (cache hit rate falling, a dependency slower after an upgrade), not an incident.
Profile it ([performance.md](../performance.md)): py-spy on one pod, compare with the baseline.

## 4. Freshness budget

`DataFreshnessSlaAtRisk`: the Flink job or the Redis Cluster had repeated stale periods. Check
`FlinkCheckpointsFailing` history and Kafka lag; see [stale-features.md](stale-features.md).

## 5. Monthly report

The SLA report runs on the 1st of each month (Helm `cronJobs.sla-report`) and posts to the
reporting webhook. To produce it by hand:

```bash
python -m src.ops.sla_report --month 2026-11 --prometheus http://prometheus.observability.svc:9090
```
