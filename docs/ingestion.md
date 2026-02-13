# Event ingestion (`src/ingestion`)

`POST /api/v1/events` and `/api/v1/events/batch` accept user, supply and external events and put them on Kafka.
FastAPI + `confluent-kafka`, horizontally scalable (stateless; all shared state is in Redis and Kafka).

**Measured, not promised.** On the local Compose stack (single API container, 3-node Redpanda, on a laptop whose CPU was
saturated by other applications, so read these as pessimistic) from inside the Docker network: single event P50 21-28 ms,
P95 about 110-120 ms, P99 about 200-240 ms; a 50-event batch about 100 ms. Throughput was only exercised at about 200 events/s
(the traffic generator's rate). **No load test at production scale (the 50 K events/s in the architecture notes) has been run**: that needs
real multi-node hardware, and the numbers above are not evidence either way. Cost per request is dominated by the
`acks=all` round-trip to a 3-broker quorum and about 3-4 Redis round-trips (rate limit x2, idempotency claim, confirm).
The batch endpoint runs those Redis checks concurrently (bounded to 32 in flight) instead of one event at a time, which made a
50-event batch about 4x faster in the same environment.

## Request path
```
HTTP -> pydantic validation (422) -> rate limit (429) -> idempotency claim -> enrich -> Avro encode
     -> idempotent Kafka produce (acks=all, snappy) -> confirm idempotency key -> 202
```
| Stage | Behaviour |
|---|---|
| Validation | Strict models (`extra="forbid"`); category rules (user events need `user_id`, supply need `driver_id`+`status`, external need `value`); PII-looking metadata keys rejected; timestamps limited to 1 h in the past / 5 min in the future. A second gate is the Avro schema itself. |
| Rate limiting | Redis Lua **token bucket** per user (1 000/min) and per region (20 000/s). Atomic across replicas. If Redis is down it falls back to a per-process bucket (limits become per-pod, not absent). `429` carries `Retry-After`. |
| Idempotency | Two-phase: **claim** (`SET NX`, 30 s pending TTL) -> produce -> **confirm** (24 h TTL). A crash between the two leaves only a 30 s pending marker, so the client's retry is *not* rejected as a duplicate of something that was never sent. Duplicate = `200`, not an error. Fails **open** on Redis outage (duplicates are collapsed downstream by `ReplacingMergeTree` on `event_id`). |
| Enrichment | `event_id` (UUIDv7, time-ordered), `ingested_at`, HMAC-SHA256 `user_hash` / `driver_hash`. **Raw user ids never reach Kafka**; the HMAC key is `INGESTION_HASH_SALT` (the service refuses to boot in staging/production with the dev default). |
| Partitioning | Key = `region_id` (per-region ordering). Hot regions (> 5 K ev/s, `INGESTION_HOT_REGIONS`) fan out to `region#0..N` sub-keys to avoid a hot partition; consumers group by the part before `#`. |
| Producer | Idempotent producer, bounded app-level retries with full-jitter backoff, then the message is parked on `<topic>.dlq` with error headers. `/batch` uses a **transactional** producer: all or none of the batch is visible to `read_committed` consumers. |

## Response codes
`202` accepted - `200` duplicate - `422` invalid - `429` rate limited (with `Retry-After`) - `503` Kafka unavailable after retries and DLQ.
`/batch` returns `accepted` / `duplicates` / `rejected` counts plus a per-event `results[i]` (`status`, `event_id`, `topic`, `dead_lettered`, `detail`); a batch larger than `INGESTION_MAX_BATCH_SIZE` (500) gets `413`.

## Storage sink
Kafka Connect + ClickHouse sink (`deployments/docker/connect/*.json`, registered by `scripts/register_connectors.py`):
`user-events -> events_raw`, `supply-events -> supply_events_raw`, `external-events -> external_events_raw`,
`pricing-decisions -> pricing_decisions`. Batches of up to 5 000 records per poll (micro-batching), at-least-once delivery
(duplicates collapse in `ReplacingMergeTree`), failures go to `connect-clickhouse.dlq`.
A static test (`tests/unit/test_connect_config.py`) fails CI if an Avro field has no matching ClickHouse column.

## Kafka topology (`config/kafka/topics.yaml`)
3 brokers, 12 partitions, RF 3, `min.insync.replicas=2`, 7-day retention, snappy; one `.dlq` per topic (14-day retention).
Schemas live in `schemas/avro` and are registered with BACKWARD compatibility.

**Redpanda note.** Redpanda has no per-topic `min.insync.replicas`: the key in `topics.yaml` is accepted at creation but not stored
(it is honoured on Apache Kafka / MSK, so it stays in the spec). On Redpanda `acks=all` is a Raft *majority* acknowledgement, which
with RF 3 is the same "2 of 3" guarantee. Measured on the local 3-node cluster with the real producer:

| Brokers up | `acks=all` produce |
|---|---|
| 3 of 3 | delivered in 0.5 s |
| 2 of 3 | delivered in 0.5 s (one broker loss is invisible) |
| 1 of 3 | **not acknowledged** (timed out after 25 s; no quorum, so nothing is half-written) |

When no quorum exists even the DLQ topic is unavailable, so the message is reported `failed` (`kafka_producer_messages_total{outcome="failed"}`,
alert `KafkaProducerFailures`) and the API returns `503` for the client to retry; this is the one path where a message is not parked anywhere.
