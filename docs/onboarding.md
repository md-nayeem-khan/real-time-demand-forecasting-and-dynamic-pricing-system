# Developer onboarding

Your first week on the pricing system: how to get it running, where things are, the conventions
we review against, and how a change reaches production. When this page and the code disagree,
the code wins; please fix this page in the same PR.

## Day 1: run it

Prerequisites: Docker with Compose v2 (give it 6 GB+), Python 3.11, `make` (Git Bash or WSL on
Windows), and about 15 GB of disk.

```bash
git clone <repo> && cd real-time-demand-forecasting-and-dynamic-pricing-system
python -m venv .venv && source .venv/bin/activate     # .venv\Scripts\activate on Windows
pip install -r requirements-dev.txt
make test-parallel                                     # ~2 min, no Docker: if this is green, your env is right
make up-core up-pricing migrate seed                   # pricing API on :8000
open http://localhost:8000/docs                        # Swagger; token recipe in docs/api.md
```

Then follow [getting-started.md](getting-started.md) to add streaming, features, ML and
observability one profile at a time. Each profile is independent, so start only what your change
touches.

| You work on... | Start | Look at |
|---|---|---|
| Pricing rules / algorithm | `core pricing` | `src/pricing`, `tests/unit/test_pricing_*` |
| Event ingestion | `core streaming apps` | `src/ingestion`, http://localhost:8001/docs |
| Features / Flink | `core streaming features flink` | `src/streaming/flink`, Flink UI :8081 |
| Models | nothing (synthetic data) | `python -m src.ml.pipeline`, MLflow `make up-ml` |
| Dashboards / alerts | `observability` | `scripts/gen_grafana_dashboards.py`, Grafana :3000 |

## Day 2: understand it

Read these in order (about 2 hours):

1. [problem-statement.md](problem-statement.md): what we are solving and the numbers that drive the design.
2. [architecture/c4-model.md](../architecture/c4-model.md): system context → containers → components → deployment.
3. [architecture/sequence-diagrams.md](../architecture/sequence-diagrams.md): one price request end to end, including its failure paths.
4. [resilience.md](resilience.md): the fallback ladder. Most "why is it written like this" questions end here.
5. [ml-pipeline.md](ml-pipeline.md): how a model gets from training to traffic.
6. [trade-offs.md](trade-offs.md): decisions we already argued about, so you don't have to.

### Repository map

| Path | What lives there |
|---|---|
| `src/api` | Pricing REST API (FastAPI): routes, schemas, auth, the dependency container |
| `src/pricing` | Surge algorithm (pure functions), engine, rules repository, explanations, gRPC server |
| `src/inference`, `src/forecast` | gRPC model server, model registry and rollout, forecast refresher, forecast store |
| `src/ml` | ETL, training, validation gate, ONNX optimisation |
| `src/features`, `src/streaming` | Feature definitions + online store, Flink job, Kafka producers, topic management |
| `src/ingestion` | Event ingestion API (idempotency, rate limits, Avro) |
| `src/experiments` | A/B framework: assignment, metrics, significance |
| `src/resilience` | Timeouts, circuit breakers, retries, fallback chains (`config/resilience.yaml`) |
| `src/security`, `src/compliance` | JWT/OAuth2, secrets, encryption, PII, GDPR requests, audit chain |
| `src/monitoring` | Model monitor: online accuracy, drift, retrain trigger |
| `src/ops`, `src/bi`, `src/finops`, `src/chaos` | SLA reports, business reports, cost reports, chaos runner |
| `config/` | Everything tunable, as YAML. Code reads config; it does not hard-code numbers |
| `deployments/` | Compose stack, Helm chart, observability, PagerDuty, FinOps, WAF, chaos manifests |
| `research/` | Prototypes that are not in production (deep-learning forecasting, RL pricing) |
| `tests/unit`, `tests/integration`, `tests/load` | See [testing.md](testing.md) |

## Coding standards

The bar a reviewer holds your PR to:

* **Formatting and lint are not up for debate.** `make fmt` (black + ruff, line length 100)
  before you push. CI runs `ruff check .` and `black --check .` on the whole repository.
* **Type hints on public functions.** `from __future__ import annotations` at the top of
  every module. mypy runs in `check_untyped_defs` mode.
* **Pure core, thin I/O.** Business logic (the surge algorithm, experiment statistics, SLA
  maths) is pure functions with no I/O, unit-tested exhaustively. Adapters (Redis, PostgreSQL,
  Kafka) are thin and have an in-memory twin with the same interface, which the unit tests use.
  `SqlRuleRepository` / `InMemoryRuleRepository` is the pattern to copy.
* **Every dependency call goes through a guard.** Use `guards["cache"]`, `guards["database"]` and the rest (one per entry in `config/resilience.yaml`):
  timeout, circuit breaker and retry, with budgets from `config/resilience.yaml`. A new
  dependency needs a policy there and a fallback in [resilience.md](resilience.md).
* **Numbers live in config.** Thresholds, TTLs and weights go in `config/*.yaml` or
  `Settings` (environment variables), with a comment that explains the number.
* **Log events, not sentences.** `log.info("price_computed", region_id=..., ms=...)` (structlog,
  JSON). No PII in logs: user ids are hashed at the edge (`src/compliance`).
* **Comments say why.** The code already says what it does. Module docstrings explain the design
  and link the issue. If a reviewer asks "why?", answer it in the code, not in the PR thread.
* **Metrics for anything an on-call would ask about.** Use `pricing_*` / `ml_*` names with
  bounded label values (regions, never user ids). `tests/unit/test_observability_contract.py`
  fails if an alert or dashboard refers to a metric that no code emits.

## Testing

[testing.md](testing.md) has the full strategy. The short version:

* New logic needs unit tests in the same PR. The CI gate is **80 % line coverage** on `src/`,
  measured on unit tests alone.
* A bug fix starts with a failing test that reproduces it.
* Anything that talks to PostgreSQL, Redis or Kafka in a new way needs an integration test:
  `tests/integration/test_containers.py` starts its own containers.
* Slow tests (real model training) get `@pytest.mark.slow` and run nightly.

## Branches, commits and PRs

1. Branch from `main`: `feat/<issue>-short-name`, `fix/...`, `docs/...`.
2. Write commits as [Conventional Commits](https://www.conventionalcommits.org): `feat(pricing): ...`,
   `fix(api): ...`, `docs: ...`, `test: ...`, `ci: ...`. The body says why.
3. Open the PR early as a draft. The description covers what changes, why, how it was
   tested, the rollout and rollback plan (for anything behind a flag or touching data), and
   `Closes #<issue>`.
4. CI must be green: lint, unit + coverage, security scan (Bandit, and Snyk when configured),
   Helm / promtool / amtool checks, integration, and load smoke.
5. Get one approving review; two for anything in `src/pricing/algorithm.py`, `src/security`,
   `src/compliance`, migrations, or alert routing. Those changes affect money, safety or who
   gets woken up.
6. Squash-merge. CD ([.github/workflows/cd.yml](../.github/workflows/cd.yml)) builds images,
   deploys to staging, then to production one region at a time, each region behind its own
   approval ([runbooks/deployment.md](runbooks/deployment.md); verify with `scripts/smoke_test.py`).

### Database and schema changes

* PostgreSQL: a new Alembic revision in `src/db/migrations/versions`, written by hand in
  explicit DDL. Use expand → migrate → contract: never drop or rename a column in the same
  release that stops using it.
* ClickHouse: a new numbered file in `db/clickhouse/migrations`.
* Avro: BACKWARD-compatible changes only (new fields need defaults). The registry rejects the rest.

## Getting help

* Something broken locally? Start with [troubleshooting.md](troubleshooting.md).
* Paged? Start with [runbooks/README.md](runbooks/README.md).
* Not sure where a change belongs? Ask in the PR before you write it. It's cheaper than rewriting.
