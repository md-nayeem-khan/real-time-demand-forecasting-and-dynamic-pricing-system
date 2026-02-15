# Feature store

## Layout
Redis Cluster (3 masters + 3 replicas, AOF every second + RDB snapshots). One HASH per (region, product, group):

```
features:{sg-central}:standard_ride:supply_realtime   ->  available_drivers, busy_drivers, ..., _updated_at
```
`{region}` is the cluster **hash tag**: all groups of a region sit in one slot, so a read of every group is a
single-node pipelined round-trip. Each group has its **own TTL**.

`config/features/feature_groups.yaml` is the single registry; the Flink writer, online reader, quality monitor,
Feast repo and training pipeline all derive from it.

## Writers and readers
* **Flink** (`src/streaming/flink`) computes windows and writes through a Lua script (atomic replace of the hash +
  `EXPIRE`, optionally monotonic so a late replay cannot overwrite newer data).
* **`OnlineFeatureStore`** (`src/features/store.py`) reads all groups of a key in one pipeline and returns values plus
  per-group age.
* **Feast** (`feature_repo/`) owns the registry and the *offline* store (point-in-time correct training sets) and
  batch-materialises slow-changing views (`historical`, `region_static`). Sub-minute windows are written by Flink
  directly; Feast materialisation is a batch job and cannot meet streaming freshness.
* Request-time features (hour, day of week, cyclical encodings) and `supply_demand_ratio` are never stored; they are
  computed by `src/features/engineering.py` identically in training and serving (no skew).

## TTL and staleness: a deliberate deviation from the issue
The issue asks for a 30-60 s TTL and a 60 s staleness alert on every feature. That is only achievable for features that
are *refreshed* more often than that. A 5-minute tumbling window emits once per 5 minutes; a 60 s TTL would make the
feature **vanish for 4 of every 5 minutes**. So TTL and staleness are derived per group from how it is written:

```
ttl_seconds            >= emit_interval + watermark          (no gaps; enforced at load time and by tests)
max_staleness_seconds   = emit_interval + watermark + grace  (alert threshold)
```
| Group | Emit | TTL | Staleness alert |
|---|---|---|---|
| `supply_realtime` | 30 s | **60 s** | **60 s** |
| `demand_1m` | 1 min | 150 s | 120 s |
| `demand_15m` (sliding, 1 min slide) | 1 min | 150 s | 120 s |
| `demand_5m` | 5 min | 480 s | 360 s |
| `external` | 10 min poll | 30 min | 30 min |
| `historical` | hourly batch | 2 h | 90 min |

Only `supply_realtime` meets the 30-60 s / 60 s target as written. If the product requirement really is "every feature
under 60 s old", the windows need a shorter emit interval (Flink early-fire triggers), at the price of more writes.

## Persistence
The Redis feature cluster uses AOF (`everysec`) + RDB so a node restart does not start from an empty store. Features are
*derivable* (Flink rebuilds them from Kafka within one window length), so persistence is a recovery-time optimisation,
not a source of truth, and there are deliberately no Redis backups to restore.

## Quality monitoring (`src/features/quality`)
Every 15 s per (region, product): per-group staleness against *its own* threshold, `missing` (no row at all), null
rate, hard-range outliers + robust z-score, and PSI drift against the training reference
(`artifacts/training/feature_reference.json`, mounted read-only in Compose; in Kubernetes set `services.feature-quality-monitor.referenceConfigMap`; without it the monitor logs `drift_detection_disabled` and skips only PSI). Exposed as Prometheus gauges on :8002; dashboard
*Feature store: freshness and quality*, alerts in `deployments/observability/prometheus/rules/features-ml.yml`,
runbook `docs/runbooks/stale-features.md`.
