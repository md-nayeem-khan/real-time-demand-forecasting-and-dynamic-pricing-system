# Runbook: ApiLatencySloBreach

**Alert:** P99 latency of an HTTP service > 50 ms for 5 min. **Severity:** critical.

## 1. Triage (2 min)
1. Grafana → *API: latency, errors, throughput*. Is it one `route`, one `service`, or everything?
2. Did traffic jump? (*Requests / s*, and *Events by outcome* for ingestion.) A surge with a flat error rate is a capacity problem; a flat load with rising latency is a dependency problem.
3. Open a slow trace: Jaeger → service → *Min Duration 50ms*. Tail sampling keeps every trace > 100 ms, so slow requests are always there. The widest child span is the culprit.

## 2. Common causes
| Symptom | Likely cause | Action |
|---|---|---|
| Time in `redis.*` spans | Redis latency or failover; idempotency/rate-limit is on the request path | Check *Data stores → Redis*; `redis-cli --latency`. If Redis is down the service fails open (`DependencyDegraded` fires): latency should drop, not rise. |
| Time in `kafka.produce` | Broker slow / `min.insync.replicas` not met | *Kafka* dashboard: under-replicated partitions, producer queue depth, delivery P99. |
| CPU-bound, in-flight climbing | Not enough replicas | `kubectl get hpa`; raise `maxReplicas` or scale manually. Locally: it's the 256 MB container limit. |
| Only after a deploy | Regression | Roll back (`helm rollback pricing-system`), then investigate. |

## 3. Escalate
If not mitigated in 15 min or if error ratio is also high (`ApiErrorRateHigh`), page the platform on-call lead.
