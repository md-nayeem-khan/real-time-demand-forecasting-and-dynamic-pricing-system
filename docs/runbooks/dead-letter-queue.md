# Runbook: KafkaProducerDeadLetters

**Meaning:** a message could not be produced to `<topic>` after the retry budget (or was rejected as non-retriable, e.g. oversized) and was parked on `<topic>.dlq` with its error in the headers. Nothing is lost; it is waiting for you.

## Inspect
```bash
docker compose exec redpanda-0 rpk topic consume user-events.dlq -n 5 -f '%h\n%v\n'
```
Headers: `dlq.error`, `dlq.original_topic`, `dlq.attempts`, `dlq.failed_at` (epoch ms).

## Decide
| Header `dlq.error` | Cause | Action |
|---|---|---|
| `MSG_SIZE_TOO_LARGE` / schema errors | Bad producer | Fix the producer; messages are unrecoverable, archive and drop. |
| `_TIMED_OUT`, `NOT_ENOUGH_REPLICAS` | Broker trouble (resolved?) | Check *Kafka* dashboard. When healthy, **replay** (below). |

## Replay (after the cause is fixed)
```bash
rpk topic consume user-events.dlq -f '%v' | rpk topic produce user-events
```
Safe to replay: ingestion carries an idempotency key and the ClickHouse tables are `ReplacingMergeTree` on `event_id`, so a duplicate collapses.
