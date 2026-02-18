# Runbook: KafkaConsumerLagHigh / KafkaUnderReplicatedPartitions

## Consumer lag > 50 000 for 5 min
Lag means the feature pipeline is running behind real time; features go stale and forecasts degrade.

1. *Kafka* dashboard → **Max lag by consumer group** (metric `kafka_consumer_group_lag`, exported by `kafka-lag-exporter` through the Kafka API, because Redpanda < 25.1 exposes no consumer-group metrics; if the exporter itself is down you get `KafkaLagExporterDown`). Which group? `flink-*` = feature pipeline, `connect-*` = ClickHouse sink.
2. **Flink** (http://localhost:8081 locally): is the job `RUNNING`? Checkpoints failing? Back-pressure on the Redis sink operator?
   - Job missing → resubmit: `docker compose --profile flink up flink-job`.
   - Checkpoint failures → MinIO reachable? (`s3://flink/checkpoints`).
3. **Connect**: `curl localhost:8083/connectors/clickhouse-sink/status`. A `FAILED` task → read `trace`, then `POST .../tasks/0/restart`.
4. If producers are simply faster than consumers, scale taskmanagers / partitions (`config/kafka/topics.yaml`, partitions can only grow).

## Under-replicated partitions
With RF=3 and `min.insync.replicas=2`, one broker down is *safe*, two is an outage for producers (`acks=all` blocks).
1. `rpk cluster health` and `rpk cluster info`.
2. Restart the lagging broker; wait until ISR is complete **before** touching the next broker.
3. Never restart more than one broker at a time.
