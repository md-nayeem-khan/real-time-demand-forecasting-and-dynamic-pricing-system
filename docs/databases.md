# Databases and storage

| Store | Used for | Local | Production shape |
|---|---|---|---|
| **PostgreSQL** | Rules, regions, A/B configs, audit trail, model deployments (small, relational, transactional) | primary + streaming replica + PgBouncer | CloudNativePG cluster (`deployments/kubernetes/infra/postgres-cnpg.yaml`) |
| **ClickHouse** | Raw events (90 d), hourly demand rollups, per-decision audit (2 y), model performance | single node | replicated cluster (3 shards x 2 replicas at the 50 K ev/s target) |
| **MinIO / S3** | Model artifacts, Flink checkpoints, Postgres base backups + WAL | single node | S3 (versioned, lifecycle rules) |
| **Redis** | Cache/idempotency (standalone) and features (6-node cluster, see [feature-store.md](feature-store.md)) | containers | managed Redis / operator |

## PostgreSQL
* **Replication**: streaming (asynchronous) via `pg_basebackup` and a physical replication slot, so the primary never
  discards WAL the replica still needs. The replica serves reads (`hot_standby_feedback` on).
* **PgBouncer** (transaction pooling, `scram-sha-256` with `auth_query`, no password list on disk): 2 000 client connections
  multiplex onto ~25 server connections per db/user. Apps use `DATABASE_URL` (port 6432); migrations and tooling use
  `DATABASE_ADMIN_URL` (5432, direct) because DDL and `LISTEN` do not belong in a transaction pool.
* **Backups / PITR** (`deployments/docker/postgres/backup.sh`): WAL segments are archived by the primary
  (`archive_timeout=60s`) and synced to MinIO every 15 s; a base backup is taken every 6 h and the last 7 are kept.
  **RPO** is therefore about 1-2 minutes; **RTO** is dominated by base-backup size and WAL replay. Restore with
  `scripts/pitr_restore.sh` (runbook: [runbooks/postgres-pitr.md](runbooks/postgres-pitr.md)); it restores into a *separate*
  container and never touches the live primary.
* **Schema** (Alembic, `src/db/migrations`): constraints live in the database, not only the app (`min_multiplier <=
  max_multiplier`, tier/region-id formats, date ranges). `config_audit` is **append-only**, enforced by triggers (UPDATE,
  DELETE and TRUNCATE all raise) so audit integrity does not depend on every code path behaving.

```bash
make migrate                       # Alembic upgrade head + ClickHouse migrations
python scripts/migrate.py --only postgres --downgrade -1
make seed                          # regions, products, baseline rules (idempotent)
```

## ClickHouse (`db/clickhouse/migrations`)
Applied by `scripts/clickhouse_migrate.py`, which records each file's checksum, so editing an already-applied migration
fails loudly instead of silently diverging.

* `*_raw` tables: `ReplacingMergeTree(ingested_at)` ordered by `(region, type, event_time, event_id)`. The pipeline is
  at-least-once; replays hit the same sorting key and collapse at merge time (use `FINAL` when exact counts matter).
  Daily partitions + `ttl_only_drop_parts` drop whole parts for the 90-day TTL, with no row-level rewrites.
* `demand_hourly`: `AggregatingMergeTree` fed by a materialised view; unique users use `uniqState`/`uniqMerge` so partial
  aggregates stay mergeable.
* `pricing_decisions`: 2-year TTL, monthly partitions, bloom-filter indexes on `request_id` / `quote_id` for "explain this price".
* Codecs (Delta/Gorilla/ZSTD) and `LowCardinality` give roughly 10:1 compression, matching the capacity plan.

## MinIO
`minio-init` creates the buckets: `models` (versioned artifacts), `features` (offline store, 2-year retention), `backups` (Postgres base backups and WAL; WAL expires after 3 days), `mlflow` (experiment artifacts) and `flink` (checkpoints/savepoints).
