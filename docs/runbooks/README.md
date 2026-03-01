# Runbooks

Linked from alert annotations (`deployments/observability/prometheus/rules`); a test fails if a link is dead.

| Runbook | Alerts |
|---|---|
| [api-latency.md](api-latency.md) | `ApiLatencySloBreach` |
| [api-errors.md](api-errors.md) | `ApiErrorRateHigh`, `ErrorBudgetFastBurn`, `ErrorBudgetSlowBurn` |
| [kafka-lag.md](kafka-lag.md) | `KafkaConsumerLagHigh`, `KafkaUnderReplicatedPartitions` |
| [dead-letter-queue.md](dead-letter-queue.md) | `KafkaProducerDeadLetters` |
| [stale-features.md](stale-features.md) | `FeatureStale`, `FeatureStaleRegionOutage`, `FeaturesMissing`, `FeatureQualityMonitorDown` |
| [model-degradation.md](model-degradation.md) | `InferenceServiceDown`, `InferenceErrorRateHigh`, `InferenceLatencyHigh`, `ModelInferenceSlow`, `ForecastRefreshStalled`, `ModelAccuracyDegraded`, `ModelRegionAccuracyDegraded`, `PredictionDrift`, `ModelInputDrift`, `RetrainRequested`, `RetrainTriggerFailing`, `ModelMonitorDown` |
| [pricing-degraded.md](pricing-degraded.md) | `PricingDegradedHigh`, `PricingStaticFallback`, `PricingUnavailable`, `CircuitBreakerOpen`, `PricingRulesStale`, `PricingAuditDropped` |
| [postgres-pitr.md](postgres-pitr.md) | (manual) data loss / bad migration |
| [sla-breach.md](sla-breach.md) | `SlaErrorBudgetLow`, `SlaAvailabilityBreached`, `SlaLatencyBudgetLow`, `DataFreshnessSlaAtRisk` |
| [../finops.md](../finops.md) | `CostBudgetForecastHigh`, `CostBudgetExceeded` |

Procedures that are not tied to one alert:

| Runbook | When |
|---|---|
| [incident-response.md](incident-response.md) | Any page: roles, severity, comms, timeline, postmortem |
| [deployment.md](deployment.md) | Shipping a release: staging → canary → region by region |
| [rollback.md](rollback.md) | Undo a release, a config change, a model or a migration |
| [scaling.md](scaling.md) | Traffic spikes, capacity planning, HPA and Kafka partitions |
| [disaster-recovery.md](disaster-recovery.md) | Region loss, data corruption, restore drills |

Related: [../chaos-engineering.md](../chaos-engineering.md) (monthly fault drills),
[../troubleshooting.md](../troubleshooting.md) (diagnostic commands by symptom),
[../security/waf-ddos.md](../security/waf-ddos.md) (attack traffic).
