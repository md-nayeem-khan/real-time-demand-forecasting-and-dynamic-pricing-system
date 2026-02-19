# Deployment

## Local
Docker Compose with profiles, see [getting-started.md](getting-started.md). Compose is for development; it is not the
production topology (single-node ClickHouse and MinIO, one Flink taskmanager).

## Kubernetes (Helm)
`deployments/kubernetes/helm/pricing-system` deploys the **stateless** services (ingestion API, feature-quality monitor).
Stateful infrastructure (Redpanda, Redis, Postgres, ClickHouse) is expected from operators/managed services; a
CloudNativePG manifest for Postgres is in `deployments/kubernetes/infra/`.

Per service the chart renders: Deployment, Service, **HPA** (CPU 60 % + memory 80 %; scale up immediately, scale down at
most 20 %/min after a 5-minute window), PodDisruptionBudget, optional Ingress and ServiceMonitor, plus a shared ConfigMap,
ServiceAccount and a default-deny-ingress NetworkPolicy.

**Probes**
| Probe | Endpoint | Why |
|---|---|---|
| startup | `/health` | absorbs cold start (schema registry fetch) without loosening liveness |
| liveness | `/health` | process only. A Redis/Kafka outage must never restart-loop healthy pods |
| readiness | `/ready` | **hard** dependencies only (Kafka, schema registry). Redis down = `degraded`, still 200, because idempotency and rate limiting fail open |

Other choices: `maxUnavailable: 0` rollouts; topology spread across zones and nodes; non-root, read-only root filesystem,
all capabilities dropped; `preStop` sleep + 45 s grace period to drain requests and flush the Kafka producer; the
feature-quality monitor is a deliberate singleton.

**Secrets** are never rendered by the chart: it references an existing Secret (External Secrets / Sealed Secrets / CSI).
In `staging`/`production` the service refuses to start if `INGESTION_HASH_SALT`, `CLICKHOUSE_PASSWORD` or `S3_SECRET_KEY`
still hold their development defaults.

### Multi-region
One Helm release per region, layered values: `values.yaml` -> `values-prod.yaml` -> `values-<region>.yaml`
(`us-east-1`, `eu-west-1`, `ap-southeast-1`). Each region runs a complete, independent data plane, so a regional outage
cannot spread. Cross-region aggregate replication (MirrorMaker 2 on `demand-signals`) is intentionally out of scope here.

```bash
helm upgrade --install pricing-system deployments/kubernetes/helm/pricing-system \
  -f .../values-prod.yaml -f .../values-eu-west-1.yaml --set image.tag=sha-<git-sha> --atomic --wait
```

## CI/CD (`.github/workflows`)
* **ci.yml** (PRs and main): ruff/black + dashboard freshness; unit tests; config validation (`docker compose config`,
  `helm lint`/`template` per region, kubeconform, `promtool check rules`, `amtool check-config`); image build + Trivy scan +
  push to GHCR on main; integration tests against a live Compose stack.
* **nightly.yml**: slow ML tests (real model training).
* **cd.yml** (after CI succeeds on main): staging automatically, then production **one region at a time**
  (`max-parallel: 1`, each region a GitHub Environment with required reviewers). `helm --atomic` rolls back automatically when
  readiness never converges; a smoke test hits `/ready`; Kafka Connect sinks are re-registered idempotently.
  AWS access is via OIDC, with no long-lived cloud keys in GitHub.

Required repository configuration: Environments `staging`, `production-us-east-1`, `production-eu-west-1`,
`production-ap-southeast-1`; variables `AWS_DEPLOY_ROLE_ARN`, `STAGING_REGION`, `STAGING_CLUSTER`, optional `CONNECT_URL`.
