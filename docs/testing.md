# Testing strategy

| Layer | Where | Runs | Needs | Gate |
|---|---|---|---|---|
| Unit | `tests/unit` | every push, parallel (`-n auto`) | nothing (fakeredis, in-memory repos) | all pass + **80 % line coverage** of `src/` |
| Slow unit | `tests/unit -m slow` | nightly | nothing (trains real models, minutes) | all pass |
| Integration, self-provisioned | `tests/integration/test_containers.py` | every push | Docker (testcontainers) | all pass |
| Integration, stack | `tests/integration/test_*.py` | every push | Compose `core streaming features` | all pass |
| Load smoke | `tests/load` (Locust, 2 min) | every push | Compose `core pricing` + load overlay | no request errors |
| Load, full size | `tests/load` sustained / burst | before a release, on staging | distributed Locust | SLO budgets ([performance.md](performance.md)) |
| Rules | `deployments/observability/prometheus/tests` | every push | promtool (Docker) | all pass |
| Chaos | `src/chaos` + LitmusChaos | monthly | Compose / staging | hypotheses hold ([chaos-engineering.md](chaos-engineering.md)) |

State on 2026-12-31: **605 unit tests in about 2 min** (`-n auto` on a 4-core laptop) at **83 %**
coverage. Lines that only make sense in a container (the Flink job, generated gRPC stubs) are
excluded in `pyproject.toml`, and the integration and load suites cover them.

## Running

```bash
make test-parallel                    # unit, every core (~2 min)
make coverage                         # same + coverage report (htmlcov/), fails under 80 %
make test-slow                        # trains real models
pytest tests/integration/test_containers.py -m integration -v    # Docker only, no Compose
make up-core up-streaming up-features && make test-integration   # against the Compose stack
make loadtest-up load-smoke                                      # 2-minute Locust run
```

`pytest` alone runs the fast unit set: `addopts` deselects `slow` and `integration`, and
`asyncio_mode = auto` means async tests need no decorator.

## Unit tests

* **What they cover:** business logic (surge algorithm, constraints, damping, experiment
  statistics, SLA and cost maths), feature engineering (the same functions the refresher calls),
  the API (status codes, error model, auth, scopes, rate limits) through `httpx.ASGITransport`,
  and the resilience primitives with an injected clock.
* **Fakes, not mocks:** every adapter has an in-memory twin with the same interface
  (`InMemoryRuleRepository`, `MemoryRolloutStore`, fakeredis). `tests/unit/pricing_fixtures.py`
  builds a complete `Container` from them, the same wiring production uses with the adapters swapped.
* **Contract tests** keep separately written artefacts in step:
  `test_observability_contract.py` (alerts and dashboards only use metrics the code emits),
  `test_requirements_contract.py` (pinned dependencies), the OpenAPI test in
  `test_pricing_api.py` (every endpoint is documented), and `gen_grafana_dashboards.py --check`
  in CI (generated dashboards are committed and current).
* **Determinism:** seeded RNGs, injected clocks, no sleeps over 1 s, and no network. A test that
  needs the wall clock is a bug.
* **Latency budgets are not unit-test assertions.** A guard with the production 50 ms budget
  flakes on a loaded runner. Tests that exercise real I/O paths pass a lenient policy
  (see `test_model_store.py::test_predict_over_grpc_with_explanation`); latency is measured
  by the load tests instead.

## Integration tests

Two complementary suites:

* **`test_containers.py`** starts throwaway PostgreSQL 17, Redis 7.4 and Redpanda containers
  through testcontainers. It proves the Alembic migrations apply to an empty database, that
  `SqlRuleRepository` honours the same contract as the in-memory twin (optimistic locking, audit
  trail, the two-person rule, one winner among 8 concurrent writers), the forecast store's TTL
  and last-known-good behaviour, and an Avro round trip producer → broker → consumer with a real
  schema registry. It needs only Docker, so it runs anywhere and never clashes with your stack.
* **`test_databases.py` / `test_streaming.py`** run against the Compose stack and cover what
  a single container cannot: streaming replication to the replica, PgBouncer pooling, ClickHouse
  migrations and `ReplacingMergeTree` de-duplication, topic configuration on the 3-broker cluster
  (RF 3, min ISR 2), the Redis Cluster feature store, and the ingestion API end to end.

Each fixture **skips** when its dependency is unreachable, so a partial stack still gives you
the results it can.

## CI

[.github/workflows/ci.yml](../.github/workflows/ci.yml): `lint` → `unit-tests` (parallel, coverage
gate, JUnit + coverage XML uploaded) → `security-scan`, `helm` / promtool / amtool checks →
`integration` (Compose stack + testcontainers, `-n 2`) → `load-smoke`. The nightly workflow runs
the slow tests, and the monthly chaos drill is [chaos.yml](../.github/workflows/chaos.yml).

## Writing a test: checklist

* Name it after the behaviour: `test_global_override_needs_a_second_person`, not `test_override_3`.
* One behaviour per test. Several asserts are fine when they describe one scenario.
* A bug fix comes with the test that would have caught it.
* No sleeps to wait for something. Inject a clock, or poll with a deadline.
* Marks: `slow` for anything that trains a model or takes more than ~5 s; integration tests are
  marked automatically by `tests/integration/conftest.py`.
