"""Test doubles for confluent-kafka (no broker needed)."""

from __future__ import annotations

import threading


class FakeErr:
    def __init__(self, name: str, retriable: bool = True):
        self._name, self._retriable = name, retriable

    def name(self):
        return self._name

    def retriable(self):
        return self._retriable

    def txn_requires_abort(self):
        return False

    def __str__(self):
        return self._name


class FakeMsg:
    def __init__(self, topic, partition=0, offset=0):
        self._t, self._p, self._o = topic, partition, offset

    def topic(self):
        return self._t

    def partition(self):
        return self._p

    def offset(self):
        return self._o


class FakeKafkaProducer:
    """Queues delivery callbacks, fires them from poll() -- like librdkafka.

    ``failures`` maps topic -> list of error names consumed one per produce();
    the special name "RAISE_BUFFER" makes produce() itself raise BufferError.
    """

    def __init__(self, conf=None, failures: dict | None = None):
        self.conf = conf or {}
        self.failures = {k: list(v) for k, v in (failures or {}).items()}
        self.produced: list[dict] = []
        self._pending: list = []
        self._offset = 0
        self._lock = threading.Lock()
        self.txn_log: list[str] = []
        self.fail_commit_with = None

    def produce(self, topic, value=None, key=None, headers=None, on_delivery=None, **_):
        with self._lock:
            queue = self.failures.get(topic)
            err_name = queue.pop(0) if queue else None
            if err_name == "RAISE_BUFFER":
                raise BufferError("queue full")
            self.produced.append(
                {"topic": topic, "value": value, "key": key, "headers": headers, "err": err_name}
            )
            if on_delivery:
                if err_name:
                    retriable = err_name not in {"MSG_SIZE_TOO_LARGE", "INVALID_MSG"}
                    self._pending.append((on_delivery, FakeErr(err_name, retriable), None))
                else:
                    self._offset += 1
                    self._pending.append((on_delivery, None, FakeMsg(topic, 0, self._offset)))

    def poll(self, timeout=0):
        with self._lock:
            pending, self._pending = self._pending, []
        for cb, err, msg in pending:
            cb(err, msg)
        return len(pending)

    def flush(self, timeout=None):
        self.poll(0)
        return 0

    def list_topics(self, timeout=None):
        return object()

    # transactions
    def init_transactions(self, timeout=None):
        self.txn_log.append("init")

    def begin_transaction(self):
        self.txn_log.append("begin")

    def commit_transaction(self, timeout=None):
        if self.fail_commit_with:
            raise self.fail_commit_with
        self.txn_log.append("commit")

    def abort_transaction(self, timeout=None):
        self.txn_log.append("abort")
