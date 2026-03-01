# Runbook: incident response

An incident is anything that hurts customers or puts an SLA at risk: a page, a customer report,
or something you noticed. When in doubt, declare it; closing a small incident costs nothing.

## Severity

| Sev | Definition | Examples | Response |
|---|---|---|---|
| **SEV1** | Prices wrong or unavailable for a whole region, or data loss / security breach | `PricingUnavailable`, surge stuck at the cap everywhere, leaked credentials | Page now, incident commander (IC) within 5 min, status page within 15 min, updates every 30 min |
| **SEV2** | Degraded for many customers, or one SLA at risk | `ErrorBudgetFastBurn`, `ApiLatencySloBreach`, static-tier pricing in one region, `DataFreshnessSlaBreach` | Page now, IC within 15 min, updates every hour |
| **SEV3** | Limited impact, workaround exists | One model canary rolled back, DLQ growing slowly | Business hours, ticket |

## Roles (SEV1 / SEV2)

* **Incident commander:** the first on-call to acknowledge, until handed over explicitly. Decides,
  delegates, does **not** debug.
* **Operations lead:** hands on keyboard; says what they will run before running it.
* **Communications:** status page, stakeholders (`#pricing-incidents`), customer support.
* **Scribe:** timestamps every decision and action in the incident channel (feeds the review).

## The first 15 minutes

1. **Acknowledge** in PagerDuty (stops escalation to the secondary).
2. **Declare:** `/incident declare sev2 "pricing p99 breach eu-west-1"` (opens `#inc-<n>`, starts the timeline).
3. **Assess blast radius:** which regions, which endpoint, since when.
   * Grafana *API: latency, errors, throughput* and *Pricing* dashboards, filtered by region
   * `curl -s -H "Authorization: Bearer $TOKEN" .../api/v1/admin/resilience | jq` (breakers, rule source)
   * Recent changes: deploys (`helm history`), rule edits (`/admin/rules/{id}/history`), overrides,
     experiments started, model promotions (`python -m src.inference.admin status`)
4. **Mitigate before you diagnose.** In order of preference:
   * Recent release? [rollback.md](rollback.md)
   * Prices wrong? Kill switch: global `freeze` override (two-person) [pricing-degraded.md](pricing-degraded.md) §2
   * One region broken? Fail it over ([disaster-recovery.md](disaster-recovery.md) §3)
   * Overload? [scaling.md](scaling.md); under attack? [security/waf-ddos.md](../security/waf-ddos.md)
5. **Communicate:** first status-page update ("investigating", affected regions), then on the cadence above.

## Symptom → runbook

| Alert / symptom | Runbook |
|---|---|
| Latency, error rate, error budget | [api-latency.md](api-latency.md), [api-errors.md](api-errors.md) |
| Degraded or unavailable prices, breakers open | [pricing-degraded.md](pricing-degraded.md) |
| Stale or missing features, freshness SLA | [stale-features.md](stale-features.md) |
| Kafka lag, DLQ | [kafka-lag.md](kafka-lag.md), [dead-letter-queue.md](dead-letter-queue.md) |
| Model accuracy, drift, inference down | [model-degradation.md](model-degradation.md) |
| Data deleted / bad migration | [postgres-pitr.md](postgres-pitr.md) |
| Region or cloud outage | [disaster-recovery.md](disaster-recovery.md) |
| Attack traffic, WAF blocks spiking | [security/waf-ddos.md](../security/waf-ddos.md) |
| Anything else | [docs/troubleshooting.md](../troubleshooting.md) |

## Resolving

* Resolved = customer impact over **and** the alert has cleared for 15 min. Monitoring stays on.
* Lift temporary mitigations deliberately (revoke the freeze; surge ramps back at +0.3x/min).
* Final status-page update; close the PagerDuty incident.

## Post-incident review (SEV1 / SEV2, within 5 business days)

Blameless. Template: summary, impact (duration, regions, requests failed or mispriced, error
budget consumed: read it from the monthly SLA report), timeline, root cause and contributing
factors, what went well, action items with owners and due dates. At least one action item must
make the failure **detectable earlier** or **impossible**, and every new failure mode becomes a
chaos experiment in `config/chaos/experiments.yaml` ([chaos-engineering.md](../chaos-engineering.md)).
