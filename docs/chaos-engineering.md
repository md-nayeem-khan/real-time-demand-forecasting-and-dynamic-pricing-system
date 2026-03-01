# Chaos engineering

We break the system on purpose, on a schedule, so the first time a dependency dies is not at
3 a.m. Issue #21's acceptance criteria are the hypotheses every drill checks:

* **Customers keep getting prices.** Degraded is fine, 5xx is not: error rate ≤ 1 % while the fault
  is active, and P99 ≤ 250 ms (normal budget 50 ms) when a dependency is slow or down.
* **Recovery in under 10 minutes** after the fault is removed, with no human action.
* **Zero data loss.** Every event the ingestion API acknowledged (HTTP 202) is in Kafka afterwards.

## Tooling

| Where | Injector | Experiments | Run by |
|---|---|---|---|
| Compose (laptop, CI) | [src/chaos](../src/chaos) runner: `docker kill` / `pause` / `exec`, and [Toxiproxy](https://github.com/Shopify/toxiproxy) in front of Redis and PostgreSQL | [config/chaos/experiments.yaml](../config/chaos/experiments.yaml) | `make chaos-up chaos-drill`, monthly [chaos.yml](../.github/workflows/chaos.yml) |
| Kubernetes (staging) | [LitmusChaos](https://litmuschaos.io) ChaosEngines with HTTP + Prometheus probes | [deployments/kubernetes/chaos](../deployments/kubernetes/chaos) | the `staging-litmus` job in chaos.yml (when `CHAOS_STAGING_CLUSTER` is set) |

Locally every service is a single container: killing the pricing API means an outage until it
restarts, so that experiment checks recovery only. On Kubernetes, 3+ replicas and a
PodDisruptionBudget mean the same fault must not move the error rate at all, and the Litmus
probes check exactly that against the real SLO (5xx ≤ 0.1 %, P99 ≤ 50 ms).

## How a drill works

```
baseline 20 s ─► inject fault ─► hold 5–60 s ─► revert ─► wait for recovery ─► cooldown 10 s
   steady            │  synthetic pricing load (10 req/s) + event ledger (20 ev/s) run throughout
   state             └─ error rate and P99 measured over the fault window
```

"Recovered" means `/ready` is 200, every circuit breaker is closed (read from
`/api/v1/admin/resilience`), and the synthetic load has seen no error for 10 s in a row. Recovery
time is measured from the revert to the start of that stable window. Each fault's revert is
idempotent, and the runner reverts in a `finally` block, so an interrupted drill never leaves a
fault behind.

## Scenario catalogue

| Experiment | Fault | Expected behaviour | Recovery |
|---|---|---|---|
| `pricing-api-kill` | SIGKILL the API process | Compose: outage until restart. K8s: other replicas serve and the PDB holds ≥ 2 | Restart policy / ReplicaSet; readiness gates traffic |
| `kafka-broker-kill` | SIGKILL 1 of 3 Redpanda brokers for 60 s | Producers fail over (RF 3, min ISR 2, `acks=all`); ingestion keeps acknowledging | The broker rejoins and catches up from its peers. **Ledger: 0 lost** |
| `redis-latency` | +200 ms ±50 on every Redis reply | Cache, forecast and quote reads exceed the 10 ms budget, the breaker opens, the pricing fallback ladder serves (degraded, 200) | The breaker half-opens after 5 s and closes on success |
| `postgres-latency` | +800 ms on PostgreSQL | Rule refresh exceeds 500 ms; requests use the in-pod rule cache (no request ever waits on PostgreSQL) | The next refresh succeeds |
| `redis-down` | Redis refuses connections | As for latency, but fast failures; rate limiting falls back to pod-local buckets | Breaker closes; L2 cache refills on demand |
| `postgres-down` | PostgreSQL refuses connections | Last-known-good rules; admin writes return 503 | Refresh resumes; no rule changes lost (they were refused, not dropped) |
| `redis-hang` | `docker pause` Redis: accepts TCP, never answers | Timeouts (not refusals) are what trip breakers; proves every Redis call has a deadline | Unpause; breaker closes |
| `pricing-api-cpu-hog` | 2 busy loops inside the API container | Latency rises; no errors. K8s: HPA scales on CPU | Hog ends; HPA scales back after its stabilisation window |
| `pricing-api-memory-hog` | 200 MB of the 384 MB limit | No OOM kill; no errors | Memory freed |

The Kubernetes set covers the same failures: `pod-delete` (pricing API, Kafka broker),
`pod-network-latency` / `pod-network-loss` (Redis, PostgreSQL), `pod-cpu-hog`, `pod-memory-hog`.

## Running

```bash
make chaos-up                                    # core + pricing (+ streaming, apps) wired through Toxiproxy
make migrate seed
make chaos-drill                                 # every experiment, about 25 min
python -m src.chaos.runner --only redis-latency,postgres-down   # a subset
```

The report is written to `reports/chaos/<timestamp>.json` (every sample) and `.md` (one row per
experiment: verdict, error rate, P99, recovery time, ledger result). The CI drill keeps reports
for 400 days, which is a year of monthly drills, as evidence for audits.

On staging:

```bash
kubectl apply -f deployments/kubernetes/chaos/rbac.yaml
kubectl apply -f deployments/kubernetes/chaos/network-latency-redis.yaml
kubectl -n pricing get chaosresult pricing-api-redis-latency-pod-network-latency -o jsonpath='{.status.experimentStatus.verdict}'
```

## The monthly drill (game day)

The [chaos.yml](../.github/workflows/chaos.yml) workflow runs the whole catalogue automatically at
06:00 UTC on the 1st of each month. Once a quarter, the on-call team also runs a **game day** on
staging:

1. **Announce** in #pricing-ops 24 h ahead. Silence nothing: the alerts are part of the test.
2. **Pick 2–3 scenarios**, including at least one nobody has rehearsed (e.g. two faults at once:
   Redis latency during a broker kill).
3. **Have the on-call engineer respond from the alert alone**, using the runbook. The facilitator
   writes down what was confusing, missing or wrong.
4. **Abort criteria:** customer-facing error rate > 1 % for 2 min on staging, or any production
   impact. Abort with `kubectl -n pricing patch chaosengine <name> --type merge -p
   '{"spec":{"engineState":"stop"}}'`; Litmus stops the experiment and reverts the fault.
5. **Within 48 h,** fix the runbook gaps and file issues for every failed hypothesis. A failed
   hypothesis is a finding, not a failure of the drill.

## Design decisions these experiments verify

Each experiment exists because a design decision would fail silently without it:

* **`redis-hang`**: every Redis call goes through a guard with a hard timeout
  (`config/resilience.yaml`). A hung dependency, not a refusing one, is the failure mode that
  exhausts workers, and only a pause (not a stop) reproduces it.
* **`redis-down`**: rate limiting falls back to pod-local buckets when Redis is gone. Limits
  become per pod, which is safe; rejecting every request would not be.
* **`postgres-latency` / `postgres-down`**: rules are cached in-pod and refreshed in the
  background ([resilience.md](resilience.md)), so PostgreSQL is never on the request path.
* **`kafka-broker-kill`**: the ingestion API acknowledges an event only after `acks=all` to an
  in-sync quorum, so a 202 really means durable. The ledger checks this end to end.

Record each drill's outcome (report link, failed hypotheses, the issues filed) in the drill's
GitHub Actions run summary, so the history lives next to the evidence.

## Recovery procedures

When a drill (or reality) does not recover on its own, see:
[runbooks/pricing-degraded.md](runbooks/pricing-degraded.md),
[runbooks/kafka-lag.md](runbooks/kafka-lag.md),
[runbooks/stale-features.md](runbooks/stale-features.md),
[runbooks/disaster-recovery.md](runbooks/disaster-recovery.md),
[failure-scenarios.md](failure-scenarios.md) (the full failure-mode analysis).
