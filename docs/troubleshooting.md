# Troubleshooting guide

Symptom → diagnosis → fix, with the commands to run. For an alert that is paging you, the
matching runbook ([runbooks/README.md](runbooks/README.md)) comes first; this page is for the
digging that comes after, and for local development.

Commands are given for **Compose** (`docker compose exec ...`) and **Kubernetes**
(`kubectl -n <ns> ...`). In Kubernetes the app runs in namespace `pricing`, Kafka in
`streaming`, data stores in `data`, monitoring in `observability`.

## First five minutes (any symptom)

```bash
curl -s localhost:8000/ready | jq                         # ready | degraded, and which dependency
curl -s localhost:8000/api/v1/admin/resilience -H "Authorization: Bearer $OPS_TOKEN" | jq   # breaker states
docker compose ps                                         # anything restarting / unhealthy?
kubectl -n pricing get pods -o wide; kubectl -n pricing get events --sort-by=.lastTimestamp | tail -20
```

PromQL that splits most problems in half:

```promql
sum by (tier) (rate(pricing_decisions_total[5m]))                    # which fallback tier is answering?
max by (dependency) (circuit_breaker_state)                          # 0 closed, 1 half-open, 2 open
histogram_quantile(0.99, sum by (le, path) (rate(http_request_duration_seconds_bucket{service="pricing-api"}[5m])))
```

Then find the request in the logs: every response has `X-Request-ID`, and every JSON log line has
`request_id` (Kibana: `request_id:"<id>"`; Jaeger: search the tag `http.request_id`).

## Kafka / Redpanda connectivity

**Symptoms:** the ingestion API returns 503 (events are not acknowledged, so clients retry); `kafka_producer_messages_total{outcome="error"}`
rises; `KafkaUnderReplicatedPartitions`; producer logs say `Broker transport failure` or
`_ALL_BROKERS_DOWN`.

```bash
docker compose exec redpanda-0 rpk cluster health                  # healthy: true, no down nodes
docker compose exec redpanda-0 rpk cluster info                    # brokers and their advertised addresses
docker compose exec redpanda-0 rpk topic describe user-events -p   # leader / ISR per partition
docker compose exec redpanda-0 rpk group list                       # then: rpk group describe <group> (lag per partition)
# Kubernetes
kubectl -n streaming exec redpanda-0 -- rpk cluster health
kubectl -n pricing exec deploy/pricing-system-ingestion-api -- python -c \
  "import socket; print(socket.create_connection(('redpanda.streaming.svc', 9092), 3))"
```

| Cause | Tell-tale | Fix |
|---|---|---|
| Wrong advertised listener | It connects, then fails with a hostname in the error that you cannot resolve (`redpanda-0:9092` from the host) | From the host use the external ports `19092/29092/39092`; in containers use `redpanda-N:9092`. `KAFKA_BOOTSTRAP_SERVERS` must match where the client runs |
| ISR below `min.insync.replicas` (2) | `NOT_ENOUGH_REPLICAS`; one broker down plus one lagging | Bring the broker back (`docker compose up -d redpanda-1`). Never lower `min.insync.replicas` to "fix" it: that converts an outage into data loss |
| SASL / TLS mismatch (k8s) | `SASL authentication error`, `SSL handshake failed` | Check `KAFKA_SECURITY_PROTOCOL=SASL_SSL`, `KAFKA_SASL_MECHANISM=SCRAM-SHA-512`, and the user in the secret: `rpk acl user list` |
| Schema registry unreachable | Ingestion 503 on the first event of a type; `SchemaRegistryError` | `curl $SCHEMA_REGISTRY_URL/subjects`; registry port is `18081` from the host |
| Incompatible schema | `409 Schema being registered is incompatible` | Avro changes must be BACKWARD compatible: add fields with defaults, never remove or rename |
| Consumer lag growing | `KafkaConsumerLagHigh` | [runbooks/kafka-lag.md](runbooks/kafka-lag.md). Usually Flink backpressure: Flink UI :8081 → the job → BackPressure tab |
| Poison messages | DLQ topics (`*.dlq`) growing | [runbooks/dead-letter-queue.md](runbooks/dead-letter-queue.md); `rpk topic consume user-events.dlq -n 5` shows the error header |

## Redis misses (cache, forecasts, features)

**Symptoms:** `degraded: true` with `fallback_tier` `last_known_good` / `historical_average` /
`static_base_price`; the `pricing_cache_total{outcome="miss"}` ratio climbs; `FeatureStale`, `FeaturesMissing`.

First tell a **miss** (the key is not there) from an **error** (Redis is slow or down):

```promql
sum by (dependency, outcome) (rate(circuit_breaker_calls_total[5m]))   # errors / timeouts = Redis problem
sum by (layer, outcome) (rate(pricing_cache_total[5m]))                 # misses = data problem
```

```bash
# what does the API look for? (forecast keys: forecast:{region}:{product}:{h}, TTL 180 s)
docker compose exec redis redis-cli --scan --pattern 'forecast:sg-central:*'
docker compose exec redis redis-cli TTL forecast:sg-central:standard_ride:5      # -2 = gone, else seconds left
docker compose exec redis redis-cli GET forecast_lkg:sg-central:standard_ride | head -c 300
# online features (Redis Cluster, hash-tagged per region): features:{region}:{product}:{group}
docker compose exec redis-node-1 redis-cli -c -p 7001 HGETALL 'features:{sg-central}:standard_ride:demand_1m'
docker compose exec redis redis-cli INFO stats | grep -E 'keyspace_(hits|misses)|evicted_keys'
docker compose exec redis redis-cli --latency -i 1          # Ctrl-C after a few lines; > 5 ms is unhealthy
docker compose exec redis redis-cli SLOWLOG GET 10
```

| Cause | Tell-tale | Fix |
|---|---|---|
| Refresher not writing | `forecast_refresh_last_success_timestamp_seconds` is old; `ForecastRefreshStalled` | Refresher logs. It skips a cycle when real-time feature groups are missing, so check the features next |
| Features stale | `feature_update_lag_seconds` high, `FeatureStale` | Flink job down or lagging ([runbooks/stale-features.md](runbooks/stale-features.md)); Flink UI :8081 |
| Evictions | `evicted_keys` rising | `maxmemory` too small for forecasts + quotes + cache; raise it or shorten the L2 cache TTL. Forecast and quote keys must never be evicted before their TTL |
| Cluster slot moved | `MOVED` / `CLUSTERDOWN` errors in logs | `redis-cli -c -p 7001 CLUSTER INFO` (`cluster_state:ok`?), `CLUSTER NODES`; a failover in progress resolves within ~15 s |
| Localhost remap (local) | Features work from the host but not in containers, or the reverse | `REDIS_CLUSTER_REMAP_LOCALHOST` must be `true` on the host and `false` in containers |
| Clock skew | Forecasts look "from the future" or expire instantly | `date` on the host vs the containers; WSL2 clock drift after sleep: `wsl --shutdown` |

## ML inference timeouts

**Symptoms:** `InferenceLatencyHigh`, `InferenceErrorRateHigh`, refresher logs
`inference DEADLINE_EXCEEDED`, the `ml_inference` breaker is open. Pricing itself stays up: the
request path reads forecasts from Redis and never calls the model.

```bash
# no server reflection: give grpcurl the proto
grpcurl -plaintext -import-path protos -proto inference.proto \
  localhost:50051 pricing.inference.v1.InferenceService/GetModelStatus
python -m src.inference.admin status                                     # champion, canary, traffic split
curl -s localhost:8004/metrics | grep -E 'ml_inference_(request_duration_seconds_(sum|count)|requests_total)'
kubectl -n pricing top pods -l app.kubernetes.io/component=ml-inference
```

```promql
histogram_quantile(0.99, sum by (le, model_version) (rate(ml_inference_request_duration_seconds_bucket[5m])))
sum by (model_version, outcome) (rate(ml_inference_requests_total[5m]))
```

| Cause | Tell-tale | Fix |
|---|---|---|
| New version is slower | P99 rises for one `model_version` only | It is the canary: the rollout controller should roll it back. If not, `python -m src.inference.admin rollback --reason "latency"` ([runbooks/model-degradation.md](runbooks/model-degradation.md)) |
| Cold model load | Spike right after a deploy or a first request for a version | Versions load on first use; the server warms routed versions at start. Check `ml_model_loaded` |
| CPU throttling | `container_cpu_cfs_throttled_periods_total` rising | ONNX Runtime thread count vs the CPU limit: give it whole CPUs, or scale out |
| Explanations on the hot path | Slow calls have `explain=true` | TreeSHAP costs ~10 ms: only background callers may request explanations |
| Batch too large | `ml_inference_batch_size` near 512 | The refresher's batch size; split it |

## Database deadlocks and lock waits

**Symptoms:** admin writes time out or return 503; `deadlock detected` in PostgreSQL logs; the rules
cache age (`pricing_rules_cache_age_seconds`) keeps growing because refreshes cannot finish.

```sql
-- who waits on whom (run as an admin, psql -h localhost -U pricing pricing)
SELECT blocked.pid, blocked.query AS blocked_query, blocking.pid AS blocking_pid,
       blocking.query AS blocking_query, now() - blocked.query_start AS waiting
FROM pg_stat_activity blocked
JOIN pg_stat_activity blocking ON blocking.pid = ANY (pg_blocking_pids(blocked.pid));

-- long transactions (the usual root cause)
SELECT pid, state, now() - xact_start AS age, left(query, 120)
FROM pg_stat_activity WHERE xact_start IS NOT NULL ORDER BY age DESC LIMIT 10;

SELECT datname, deadlocks FROM pg_stat_database WHERE datname = 'pricing';
SELECT pg_cancel_backend(<pid>);       -- polite; pg_terminate_backend(<pid>) if it ignores you
```

```bash
docker compose exec pgbouncer psql -p 6432 -U pricing pgbouncer -c 'SHOW POOLS;'   # cl_waiting > 0 = pool exhausted
```

| Cause | Tell-tale | Fix |
|---|---|---|
| Two admin writes lock rows in a different order | `deadlock detected`; one of them retries and succeeds | The rules repository locks one rule row (`SELECT ... FOR UPDATE`) per transaction, so a deadlock here means a new code path takes several locks. Take them in a fixed order (ascending id) |
| Migration holding `ACCESS EXCLUSIVE` | Everything on one table waits behind `ALTER TABLE` | Set `lock_timeout = '5s'` in migrations; use `CREATE INDEX CONCURRENTLY`; expand → migrate → contract |
| Idle in transaction | `state = idle in transaction` with a large age | A bug that opens a transaction and awaits I/O inside it. `idle_in_transaction_session_timeout` (60 s) kills it; fix the code |
| Pool exhausted | `cl_waiting` > 0 in PgBouncer | Too many pods × pool size for `max_client_conn`; or slow queries holding connections. `pg_stat_statements` for the top time |
| Replica lag | Reads from the replica look stale | `SELECT now() - pg_last_xact_replay_timestamp();` on the replica |

The pricing request path never waits on PostgreSQL (rules are cached in-pod), so a database
lock problem degrades **admin** operations, not prices.

## Deployment failures

```bash
helm -n pricing history pricing-system                     # what changed, and when
helm -n pricing status pricing-system
kubectl -n pricing rollout status deploy/pricing-system-pricing-api --timeout=120s
kubectl -n pricing describe pod <pod> | sed -n '/Events/,$p'
kubectl -n pricing logs <pod> --previous                   # the crash, not the restart
helm template pricing-system deployments/kubernetes/helm/pricing-system \
  -f deployments/kubernetes/helm/pricing-system/values-prod.yaml \
  -f deployments/kubernetes/helm/pricing-system/values-us-east-1.yaml | kubeconform -strict -
```

| Symptom | Cause | Fix |
|---|---|---|
| `ImagePullBackOff` | Tag not pushed, or registry credentials | `kubectl describe pod` names the image; check the CD run pushed it |
| `CrashLoopBackOff`, exit 1 at start | Missing secret key, bad config | `logs --previous`; `Settings` validation names the variable. Secrets come from `pricing-system-secrets` (keys listed in values.yaml) |
| `CreateContainerConfigError` | The Secret or a key does not exist | `kubectl -n pricing get secret pricing-system-secrets -o jsonpath='{.data}' \| jq 'keys'` |
| Pods `Running` but not `Ready` | Readiness fails: a dependency is unreachable, or the model is not loaded | `kubectl exec ... -- curl -s localhost:8000/ready`; NetworkPolicy blocks a new caller namespace |
| `OOMKilled` | Memory limit too low for the model / cache | `kubectl top pod`; raise the limit in values-prod.yaml (FinOps report shows P95 usage) |
| Rollout stuck at N-1 | PDB + not enough nodes | `kubectl get pdb -n pricing`; cluster autoscaler events |
| `helm upgrade` fails with `another operation is in progress` | An interrupted earlier release | `helm -n pricing rollback pricing-system <last-good-revision>` |
| Alembic `Can't locate revision` | Image older than the database | Never roll back the image past a migration; roll forward ([runbooks/rollback.md](runbooks/rollback.md)) |

Full procedures: [runbooks/deployment.md](runbooks/deployment.md),
[runbooks/rollback.md](runbooks/rollback.md).

## Local development

| Symptom | Cause | Fix |
|---|---|---|
| `set: -: invalid option` / `$'\r': command not found` in a container | A shell script checked out with CRLF on Windows | `.gitattributes` forces LF for `*.sh`; re-checkout: `git rm --cached -r . && git reset --hard` (commit your work first) |
| Containers killed, exit 137 | Docker Desktop memory too low | 6 GB for `core + streaming + features + apps`, 10 GB for `up-all` |
| `port is already allocated` | Another stack or a local service | `docker ps --format '{{.Names}} {{.Ports}}'`; see the port map below |
| Unit tests slow (7 min) | Running serially | `make test-parallel` (pytest-xdist) |
| A test using the gRPC server times out on a busy laptop | Production latency budgets in a test | Pass a lenient `Guards` policy (see [testing.md](testing.md)) |
| `ModuleNotFoundError: src` | Running a script from outside the repo root | Run from the root with `python -m ...`; `pytest` sets `pythonpath = ["."]` |
| Flink job never starts | Missing connector JARs in a custom image | `make up-flink` builds `Dockerfile.flink`; check `docker compose logs flink-job` |

### Port map

| Port | Service | Port | Service |
|---|---|---|---|
| 8000 | pricing API | 5432 / 5433 | PostgreSQL primary / replica |
| 8001 | ingestion API | 6432 | PgBouncer |
| 8002 | feature quality monitor | 6379 | Redis (cache) |
| 8003 | Kafka lag exporter | 7001–7006 | Redis Cluster (features) |
| 8004 / 50051 | ML inference metrics / gRPC | 19092 / 18081 | Redpanda Kafka / schema registry (external) |
| 8005 | model monitor | 8123 / 19000 | ClickHouse HTTP / native |
| 50052 | pricing engine gRPC | 9000 / 9001 | MinIO API / console |
| 8443 | NGINX gateway (TLS) | 8081 | Flink UI |
| 8083 | Kafka Connect | 5000 | MLflow |
| 9090 / 9093 | Prometheus / Alertmanager | 3000 | Grafana |
| 16686 | Jaeger | 9200 / 5601 | Elasticsearch / Kibana |
| 8200 | Vault (dev) | 8474 | Toxiproxy API (chaos, localhost only) |
