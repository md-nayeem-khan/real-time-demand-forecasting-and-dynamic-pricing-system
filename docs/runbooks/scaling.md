# Runbook: scaling

Most scaling is automatic. This runbook covers what the autoscalers cannot do: planned peaks
(New Year's Eve, concerts, a marketing push) and saturation that autoscaling does not fix.

## What scales by itself

| Component | Mechanism | Limits (values.yaml) |
|---|---|---|
| pricing-api | HPA on CPU 60 % / memory 80 %, scale-up immediate, scale-down ≤ 20 %/min after 5 min | 3 → 40 pods (~250 prices/s per pod) |
| ingestion-api | HPA, same policy | 3 → 30 pods |
| ml-inference | HPA | 2 → 10 pods |
| Nodes | Cluster autoscaler / Karpenter | node group max |

Signals that autoscaling is the wrong tool: CPU is low but P99 is high (a dependency is slow, see
[api-latency.md](api-latency.md)); Kafka consumer lag grows while consumers are idle (partition
count is the limit, see below).

## Planned peak (≥ 24 h ahead)

1. Raise the floor so pods are warm before the spike (an HPA reacts in ~1 min, a new node in ~3):
   ```bash
   kubectl -n pricing patch hpa pricing-system-pricing-api -p '{"spec":{"minReplicas":12}}'
   ```
   Make it permanent for the event via `values-<region>.yaml` (`services.pricing-api.hpa.minReplicas`)
   and a normal deploy; patching is for same-day changes.
2. Pre-warm caches: nothing to do. Forecasts are refreshed every 60 s for every region whatever the
   traffic, and the L1/L2 price caches fill within one TTL (30-60 s).
3. Check headroom in Redis (`redis_memory_used_bytes / redis_memory_max_bytes` < 60 %), PgBouncer
   pool (`pg_stat_activity` < 70 % of `max_connections`) and the Kafka producer queue.
4. Load-test the expected peak on staging first: `LOAD_PROFILE=burst LOAD_SCALE=<peak/20000>`
   ([performance.md](../performance.md)).
5. After the event, revert the floor (deploy the old values).

## Unplanned saturation

| Symptom | Action |
|---|---|
| HPA at `maxReplicas`, CPU still high | Raise `maxReplicas` (`kubectl patch hpa ... maxReplicas`), check node group max |
| Pods `Pending` | Node group at max or quota: raise it in the cloud console; meanwhile shed load at the gateway (lower the per-IP rate) |
| Redis CPU > 80 % (single-threaded) | Standalone cache: move to a larger instance class; feature store cluster: add shards (`redis-cli --cluster add-node` + `rebalance`) |
| Kafka lag grows with idle consumers | Partitions cap the parallelism (12 per topic). Add partitions in `config/kafka/topics.yaml` + `make topics`; note it re-hashes keys: per-region ordering resets at that moment |
| PostgreSQL connections exhausted | Requests do not hit Postgres (rules are cached in-pod), so look for a runaway job; raise PgBouncer `default_pool_size` only after |

## Scaling down

Never scale `pricing-api` below 3 replicas (PodDisruptionBudget `minAvailable: 2` across zones).
The feature-quality monitor and model monitor are singletons by design: never scale them up.
