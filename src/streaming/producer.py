"""Production-grade Kafka producers (issue #3).

* ``ReliableProducer`` -- idempotent, ``acks=all`` producer for the hot path.
  librdkafka already retries transient broker errors; on top of that we add
  bounded *application-level* retries with exponential backoff + jitter, and a
  dead-letter queue (``<topic>.dlq``) so a message is never silently dropped:
  after the retries are exhausted (or on a non-retriable error such as an
  oversized message) it is parked on the DLQ with the failure reason in headers.
* ``TransactionalProducer`` -- atomic multi-message / multi-topic writes
  (read-process-write pipelines, batch endpoints): all messages become visible
  to ``read_committed`` consumers, or none do.

Both export Prometheus metrics (delivery latency, outcome counts, queue depth,
retries, transaction results) and librdkafka statistics.
"""

from __future__ import annotations

import heapq
import itertools
import json
import os
import random
import socket
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from dataclasses import dataclass, field

from src.common import metrics
from src.common.logging import get_logger
from src.streaming.topics import dlq_name

log = get_logger(__name__)

# Errors that retrying cannot fix -> straight to the DLQ.
_NON_RETRIABLE_NAMES = {
    "MSG_SIZE_TOO_LARGE",
    "INVALID_MSG",
    "INVALID_MSG_SIZE",
    "TOPIC_AUTHORIZATION_FAILED",
    "INVALID_TOPIC_EXCEPTION",
    "_UNKNOWN_TOPIC",
    "UNKNOWN_TOPIC_OR_PART",
    "_INVALID_ARG",
}


@dataclass(frozen=True)
class OutMessage:
    topic: str
    value: bytes
    key: bytes | None = None
    headers: Sequence[tuple[str, bytes]] = field(default_factory=tuple)


@dataclass(frozen=True)
class DeliveryResult:
    topic: str
    partition: int | None
    offset: int | None
    dead_lettered: bool = False


class ProducerError(RuntimeError):
    pass


def build_producer_config(
    bootstrap_servers: str,
    client_id: str,
    *,
    security: dict | None = None,
    extra: dict | None = None,
    stats_interval_ms: int = 5000,
) -> dict:
    """librdkafka settings chosen for durability first, throughput second."""
    conf = {
        "bootstrap.servers": bootstrap_servers,
        "client.id": client_id,
        "enable.idempotence": True,  # no duplicates / reordering on retry
        "acks": "all",  # leader + min.insync.replicas (2) must ack
        "compression.type": "snappy",
        "linger.ms": 5,  # micro-batch up to 5ms: big throughput win, negligible latency
        "batch.size": 131072,
        "max.in.flight.requests.per.connection": 5,  # max allowed with idempotence
        "delivery.timeout.ms": 30000,
        "request.timeout.ms": 10000,
        "queue.buffering.max.messages": 200000,
        "statistics.interval.ms": stats_interval_ms,
    }
    conf.update(security or {})
    conf.update(extra or {})
    return conf


def security_config(settings) -> dict:
    conf: dict = {}
    if settings.kafka_security_protocol and settings.kafka_security_protocol != "PLAINTEXT":
        conf["security.protocol"] = settings.kafka_security_protocol
    if settings.kafka_sasl_mechanism:
        conf.update(
            {
                "sasl.mechanism": settings.kafka_sasl_mechanism,
                "sasl.username": settings.kafka_sasl_username,
                "sasl.password": settings.kafka_sasl_password,
            }
        )
    return conf


def _on_stats(raw: str) -> None:
    """librdkafka statistics -> gauges (queue depth drives backpressure alerts)."""
    try:
        stats = json.loads(raw)
    except ValueError:
        return
    metrics.KAFKA_QUEUE_DEPTH.set(stats.get("msg_cnt", 0))


class ReliableProducer:
    def __init__(
        self,
        bootstrap_servers: str,
        client_id: str = "pricing-producer",
        *,
        producer_factory: Callable[[dict], object] | None = None,
        security: dict | None = None,
        extra_config: dict | None = None,
        max_retries: int = 5,
        backoff_base: float = 0.1,
        backoff_max: float = 5.0,
        dlq_suffix: str = ".dlq",
        poll_interval: float = 0.05,
    ):
        from confluent_kafka import Producer

        conf = build_producer_config(
            bootstrap_servers, client_id, security=security, extra=extra_config
        )
        conf["stats_cb"] = _on_stats
        self._producer = (producer_factory or Producer)(conf)
        self.max_retries = max_retries
        self._backoff_base = backoff_base
        self._backoff_max = backoff_max
        self._dlq_suffix = dlq_suffix
        self._poll_interval = poll_interval
        self._retry_heap: list[tuple[float, int, Callable[[], None]]] = []
        self._retry_lock = threading.Lock()
        self._seq = itertools.count()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="kafka-poller", daemon=True)
        self._thread.start()

    # -- public API ---------------------------------------------------------
    def produce(
        self,
        topic: str,
        value: bytes,
        key: bytes | None = None,
        headers: Sequence[tuple[str, bytes]] = (),
    ) -> Future:
        """Non-blocking. The future resolves once the broker acks (or the DLQ does)."""
        fut: Future = Future()
        self._send(
            OutMessage(topic, value, key, tuple(headers)), fut, attempt=0, t0=time.perf_counter()
        )
        return fut

    def flush(self, timeout: float = 10.0) -> int:
        return self._producer.flush(timeout)

    def close(self, timeout: float = 10.0) -> None:
        self.flush(timeout)
        self._stop.set()
        self._thread.join(timeout=2)

    def healthy(self) -> bool:
        try:
            self._producer.list_topics(timeout=2)
            return True
        except Exception:  # noqa: BLE001
            return False

    # -- internals ----------------------------------------------------------
    def _run(self) -> None:
        while not self._stop.is_set():
            self._producer.poll(self._poll_interval)  # delivers callbacks
            self._run_due_retries()

    def _run_due_retries(self) -> None:
        now = time.monotonic()
        while True:
            with self._retry_lock:
                if not self._retry_heap or self._retry_heap[0][0] > now:
                    return
                _, _, fn = heapq.heappop(self._retry_heap)
            fn()

    def _schedule(self, delay: float, fn: Callable[[], None]) -> None:
        with self._retry_lock:
            heapq.heappush(self._retry_heap, (time.monotonic() + delay, next(self._seq), fn))

    def _backoff(self, attempt: int) -> float:
        # full jitter: avoids synchronised retry storms after a broker blip
        return random.uniform(0, min(self._backoff_max, self._backoff_base * (2**attempt)))

    def _send(self, msg: OutMessage, fut: Future, attempt: int, t0: float) -> None:
        def on_delivery(err, delivered):
            if err is None:
                metrics.KAFKA_PRODUCED.labels(msg.topic, "delivered").inc()
                metrics.KAFKA_DELIVERY_LATENCY.labels(msg.topic).observe(time.perf_counter() - t0)
                if not fut.done():
                    fut.set_result(
                        DeliveryResult(delivered.topic(), delivered.partition(), delivered.offset())
                    )
                return
            self._handle_failure(msg, fut, attempt, t0, err)

        try:
            self._producer.produce(
                msg.topic,
                value=msg.value,
                key=msg.key,
                headers=list(msg.headers) or None,
                on_delivery=on_delivery,
            )
        except BufferError as exc:  # local queue full: apply backpressure, retry shortly
            self._handle_failure(msg, fut, attempt, t0, exc)
        except Exception as exc:  # noqa: BLE001  (e.g. KafkaException from produce())
            self._handle_failure(msg, fut, attempt, t0, exc)

    def _handle_failure(self, msg: OutMessage, fut: Future, attempt: int, t0: float, err) -> None:
        name = err.name() if hasattr(err, "name") else type(err).__name__
        retriable = name not in _NON_RETRIABLE_NAMES
        if retriable and attempt < self.max_retries:
            metrics.KAFKA_RETRIES.labels(msg.topic).inc()
            delay = self._backoff(attempt)
            log.warning(
                "kafka_produce_retry",
                topic=msg.topic,
                attempt=attempt + 1,
                error=str(err),
                delay=delay,
            )
            self._schedule(delay, lambda: self._send(msg, fut, attempt + 1, t0))
            return
        self._dead_letter(msg, fut, attempt, str(err))

    def _dead_letter(self, msg: OutMessage, fut: Future, attempts: int, reason: str) -> None:
        if msg.topic.endswith(self._dlq_suffix):  # never DLQ a DLQ -> would loop
            metrics.KAFKA_PRODUCED.labels(msg.topic, "failed").inc()
            if not fut.done():
                fut.set_exception(ProducerError(f"DLQ write failed: {reason}"))
            return
        dlq = dlq_name(msg.topic, self._dlq_suffix)
        headers = [
            *msg.headers,
            ("dlq.original_topic", msg.topic.encode()),
            ("dlq.error", reason.encode()[:512]),
            ("dlq.attempts", str(attempts + 1).encode()),
            ("dlq.failed_at", str(int(time.time() * 1000)).encode()),
        ]
        metrics.KAFKA_PRODUCED.labels(msg.topic, "dlq").inc()
        log.error(
            "kafka_dead_letter", topic=msg.topic, dlq=dlq, error=reason, attempts=attempts + 1
        )

        def on_dlq(err, delivered):
            if err is not None:
                metrics.KAFKA_PRODUCED.labels(dlq, "failed").inc()
                if not fut.done():
                    fut.set_exception(ProducerError(f"message lost: main={reason}; dlq={err}"))
            elif not fut.done():
                fut.set_result(
                    DeliveryResult(
                        delivered.topic(), delivered.partition(), delivered.offset(), True
                    )
                )

        try:
            self._producer.produce(
                dlq, value=msg.value, key=msg.key, headers=headers, on_delivery=on_dlq
            )
        except Exception as exc:  # noqa: BLE001
            metrics.KAFKA_PRODUCED.labels(dlq, "failed").inc()
            if not fut.done():
                fut.set_exception(ProducerError(f"message lost: main={reason}; dlq={exc}"))


class TransactionalProducer:
    """Atomic writes. One transaction at a time per instance (Kafka's rule),
    enforced with a lock; scale by running one instance per worker."""

    def __init__(
        self,
        bootstrap_servers: str,
        transactional_id_prefix: str = "pricing-txn",
        client_id: str = "pricing-txn-producer",
        *,
        producer_factory: Callable[[dict], object] | None = None,
        security: dict | None = None,
        transaction_timeout_ms: int = 30000,
        init_timeout: float = 30.0,
    ):
        from confluent_kafka import Producer

        # Unique per process: two live producers sharing a transactional.id fence each other.
        self.transactional_id = f"{transactional_id_prefix}-{socket.gethostname()}-{os.getpid()}"
        conf = build_producer_config(
            bootstrap_servers,
            client_id,
            security=security,
            extra={
                "transactional.id": self.transactional_id,
                "transaction.timeout.ms": transaction_timeout_ms,
            },
        )
        conf["stats_cb"] = _on_stats
        self._producer = (producer_factory or Producer)(conf)
        self._lock = threading.Lock()
        self._producer.init_transactions(init_timeout)

    def send_atomic(
        self, messages: Sequence[OutMessage], timeout: float = 30.0, max_attempts: int = 3
    ) -> int:
        """Write all ``messages`` in one transaction. Returns the count committed."""
        from confluent_kafka import KafkaException

        if not messages:
            return 0
        with self._lock:
            self._producer.begin_transaction()
            try:
                for m in messages:
                    self._producer.produce(
                        m.topic, value=m.value, key=m.key, headers=list(m.headers) or None
                    )
                    self._producer.poll(0)
                self._commit(timeout, max_attempts)
            except KafkaException as exc:
                self._abort(exc, timeout)
                raise ProducerError(f"transaction aborted: {exc}") from exc
            except BufferError as exc:
                self._abort(exc, timeout)
                raise ProducerError("transaction aborted: producer queue full") from exc
        metrics.KAFKA_TXN.labels("committed").inc()
        return len(messages)

    def _commit(self, timeout: float, max_attempts: int) -> None:
        from confluent_kafka import KafkaException

        for attempt in range(max_attempts):
            try:
                self._producer.commit_transaction(timeout)
                return
            except KafkaException as exc:
                err = exc.args[0]
                if err.retriable() and attempt + 1 < max_attempts:
                    continue  # commit is safe to retry
                raise

    def _abort(self, cause, timeout: float) -> None:
        metrics.KAFKA_TXN.labels("aborted").inc()
        log.error("kafka_transaction_aborted", error=str(cause))
        try:
            self._producer.abort_transaction(timeout)
        except Exception as exc:  # noqa: BLE001
            log.error("kafka_abort_failed", error=str(exc))

    def close(self) -> None:
        self._producer.flush(5)
