# Runbooks

Linked from alert annotations (`deployments/observability/prometheus/rules`); a test fails if a link is dead.

| Runbook | Alerts |
|---|---|
| [api-latency.md](api-latency.md) | `ApiLatencySloBreach` |
| [api-errors.md](api-errors.md) | `ApiErrorRateHigh`, `ErrorBudgetFastBurn`, `ErrorBudgetSlowBurn` |
| [kafka-lag.md](kafka-lag.md) | `KafkaConsumerLagHigh`, `KafkaUnderReplicatedPartitions` |
| [dead-letter-queue.md](dead-letter-queue.md) | `KafkaProducerDeadLetters` |
| [stale-features.md](stale-features.md) | `FeatureStale`, `FeatureStaleRegionOutage`, `FeaturesMissing`, `FeatureQualityMonitorDown` |
| [postgres-pitr.md](postgres-pitr.md) | (manual) data loss / bad migration |
