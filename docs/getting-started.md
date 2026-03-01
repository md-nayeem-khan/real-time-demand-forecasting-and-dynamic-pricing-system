# Getting started (local)

Everything runs from Docker Compose **profiles**, so a laptop only starts what it needs.
The stack is memory-hungry: `core + streaming + features + apps` fits in about 4 GB of Docker
memory; the full stack (`make up-all`) wants about 10 GB.

> New to the codebase? [onboarding.md](onboarding.md) has the reading list, coding standards and PR process.

## Prerequisites
Docker (Compose v2), Python 3.11+ and `make` (on Windows, Git Bash or WSL; every target is a
plain `docker compose` / `python` command if you prefer typing them).

```bash
python -m venv .venv && source .venv/bin/activate      # .venv\Scripts\activate on Windows
pip install -r requirements-dev.txt                     # services + ML + test tooling
cp .env.example .env                                    # optional: every value has a local default
```

## Ingest events end to end
```bash
make up-core up-streaming up-features up-apps     # Postgres(+replica, PgBouncer), ClickHouse, MinIO, 3-node Redpanda, Redis cluster, API
make migrate seed                                 # Alembic + ClickHouse migrations, reference data
python -m scripts.generate_traffic --duration 60  # realistic synthetic traffic -> http://localhost:8001
```
API docs: http://localhost:8001/docs. Metrics: http://localhost:8001/metrics.

Add the stages you want to look at:

| Command | What you get |
|---|---|
| `make up-connect && make connectors` | Kafka Connect + ClickHouse sinks (events land in `events_raw`) |
| `make up-flink` | PyFlink job: 1m/5m tumbling + 15m sliding windows -> Redis features, `demand-signals` topic. Flink UI: http://localhost:8081 |
| `make up-observability` | Prometheus :9090, Alertmanager :9093, Grafana :3000 (admin/admin), Jaeger :16686 |
| `make up-logging` | Elasticsearch :9200, Kibana :5601 (structured JSON logs) |
| `make up-ml` | MLflow :5000 |

## Train, validate, optimise a model
```bash
python -m src.ml.pipeline                         # ETL -> XGBoost (5 horizons) + Prophet -> MLflow (alias `candidate`)
python -m src.ml.validation.run --promote         # metrics, CV, backtest, stat tests; promotes to `champion` only if the gate passes
python -m src.ml.optimization.run                 # ONNX export + latency benchmark (P99 budget 10 ms)
```
Defaults train on synthetic data (`--source synthetic`); use `--source clickhouse` once
events are flowing, or `--source parquet --path ...`.

## Tests
```bash
make test-unit          # ~2 min, no Docker needed
make test-slow          # trains real models
make test-integration   # needs `make up-core up-streaming up-features`
make lint               # ruff + black
```

## Tear down
`make down` keeps volumes; `make clean` deletes them.
