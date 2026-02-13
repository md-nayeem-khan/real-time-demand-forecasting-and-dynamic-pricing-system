"""Kafka consumer-group lag exporter:  python -m src.streaming.lag_exporter

Redpanda only exposes consumer-group metrics from v25.1 (cluster property
``enable_consumer_group_metrics``); older brokers, and Apache Kafka, expose none. Computing lag
through the Kafka API (committed offset vs log end) works on every broker, so the alert does not
depend on a broker version.

    lag(group, topic) = sum over partitions of  log_end - max(committed, log_start)

Partitions a group has no committed offset for are skipped (nothing consumed yet is not "lag":
a brand-new group would otherwise page immediately). Metrics on :8003.
"""

from __future__ import annotations

import os
import signal
import threading
import time
from collections.abc import Callable, Iterable, Mapping

from prometheus_client import start_http_server

from src.common import metrics
from src.common.config import get_settings
from src.common.logging import configure_logging, get_logger

log = get_logger(__name__)
NO_OFFSET = -1001  # librdkafka OFFSET_INVALID: group never committed this partition


def compute_lag(
    committed: Mapping[str, Iterable[tuple[str, int, int]]],
    watermarks: Callable[[str, int], tuple[int, int]],
) -> dict[tuple[str, str], int]:
    """committed: group -> [(topic, partition, committed_offset)]; watermarks(topic, p) -> (low, high)."""
    lag: dict[tuple[str, str], int] = {}
    for group, parts in committed.items():
        for topic, partition, offset in parts:
            if offset is None or offset < 0 or topic.startswith("__"):
                continue
            low, high = watermarks(topic, partition)
            key = (group, topic)
            lag[key] = lag.get(key, 0) + max(high - max(offset, low), 0)
    return lag


def collect(admin, consumer, timeout: float = 10.0) -> dict[tuple[str, str], int]:
    from confluent_kafka import ConsumerGroupTopicPartitions, TopicPartition

    groups = [g.group_id for g in admin.list_consumer_groups().result(timeout).valid]
    committed: dict[str, list[tuple[str, int, int]]] = {}
    for group in groups:
        fut = admin.list_consumer_group_offsets([ConsumerGroupTopicPartitions(group)])[group]
        committed[group] = [
            (tp.topic, tp.partition, tp.offset) for tp in fut.result(timeout).topic_partitions
        ]
    cache: dict[tuple[str, int], tuple[int, int]] = {}

    def watermarks(topic: str, partition: int) -> tuple[int, int]:
        if (topic, partition) not in cache:
            cache[(topic, partition)] = consumer.get_watermark_offsets(
                TopicPartition(topic, partition), timeout=timeout, cached=False
            )
        return cache[(topic, partition)]

    return compute_lag(committed, watermarks)


def publish(
    lag: dict[tuple[str, str], int], previous: set[tuple[str, str]]
) -> set[tuple[str, str]]:
    for (group, topic), value in lag.items():
        metrics.KAFKA_CONSUMER_LAG.labels(group, topic).set(value)
    for group, topic in previous - set(lag):  # group deleted / topic gone: drop the series
        metrics.KAFKA_CONSUMER_LAG.remove(group, topic)
    metrics.KAFKA_LAG_EXPORTER_LAST_RUN.set(time.time())
    return set(lag)


def main() -> None:
    from confluent_kafka import Consumer
    from confluent_kafka.admin import AdminClient

    s = get_settings()
    configure_logging("kafka-lag-exporter", s.log_level, s.log_json, s.environment)
    conf = {"bootstrap.servers": s.kafka_bootstrap_servers}
    admin = AdminClient(conf)
    # The consumer only serves get_watermark_offsets: a throw-away group id that never commits.
    consumer = Consumer({**conf, "group.id": "kafka-lag-exporter", "enable.auto.commit": False})
    interval = float(os.getenv("LAG_INTERVAL_SECONDS", "15"))
    start_http_server(int(os.getenv("LAG_METRICS_PORT", "8003")), registry=metrics.REGISTRY)
    log.info("lag_exporter_started", interval=interval)

    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    seen: set[tuple[str, str]] = set()
    while not stop.is_set():
        try:
            seen = publish(collect(admin, consumer), seen)
        except (
            Exception
        ) as exc:  # noqa: BLE001  -- keep running; the "exporter dead" alert covers silence
            log.warning("lag_collection_failed", error=str(exc))
        stop.wait(interval)
    consumer.close()


if __name__ == "__main__":
    main()
