import pytest

from src.streaming.producer import (
    OutMessage,
    ProducerError,
    ReliableProducer,
    TransactionalProducer,
)
from tests.fakes import FakeKafkaProducer


def make(failures=None, **kw):
    fake = FakeKafkaProducer(failures=failures)
    p = ReliableProducer(
        "x:9092",
        producer_factory=lambda conf: fake,
        backoff_base=0.001,
        backoff_max=0.005,
        poll_interval=0.005,
        **kw,
    )
    return p, fake


def test_success_returns_delivery_result():
    p, fake = make()
    try:
        r = p.produce("user-events", b"v", b"sg").result(timeout=2)
        assert (r.topic, r.dead_lettered) == ("user-events", False)
        assert fake.produced[0]["key"] == b"sg"
    finally:
        p.close()


def test_idempotent_acks_all_snappy_config():
    seen = {}
    ReliableProducer(
        "x:9092", producer_factory=lambda c: seen.update(c) or FakeKafkaProducer(c)
    ).close()
    assert seen["enable.idempotence"] is True
    assert seen["acks"] == "all"
    assert seen["compression.type"] == "snappy"
    assert seen["max.in.flight.requests.per.connection"] <= 5


def test_transient_failure_is_retried_then_succeeds():
    p, fake = make(failures={"user-events": ["_TRANSPORT", "_TRANSPORT"]})
    try:
        r = p.produce("user-events", b"v").result(timeout=3)
        assert not r.dead_lettered
        assert len([m for m in fake.produced if m["topic"] == "user-events"]) == 3
    finally:
        p.close()


def test_retries_exhausted_goes_to_dlq_with_reason_headers():
    p, fake = make(max_retries=2, failures={"user-events": ["_TRANSPORT"] * 10})
    try:
        r = p.produce("user-events", b"payload", b"k").result(timeout=3)
        assert r.dead_lettered and r.topic == "user-events.dlq"
        dlq = [m for m in fake.produced if m["topic"] == "user-events.dlq"][0]
        hdrs = dict(dlq["headers"])
        assert hdrs["dlq.original_topic"] == b"user-events"
        assert hdrs["dlq.attempts"] == b"3"
        assert b"_TRANSPORT" in hdrs["dlq.error"]
        assert (
            dlq["value"] == b"payload" and dlq["key"] == b"k"
        )  # original bytes preserved for replay
    finally:
        p.close()


def test_non_retriable_error_skips_retries():
    p, fake = make(failures={"user-events": ["MSG_SIZE_TOO_LARGE"]})
    try:
        r = p.produce("user-events", b"big").result(timeout=2)
        assert r.dead_lettered
        assert len([m for m in fake.produced if m["topic"] == "user-events"]) == 1
    finally:
        p.close()


def test_buffer_full_applies_backpressure_and_retries():
    p, fake = make(failures={"user-events": ["RAISE_BUFFER"]})
    try:
        assert not p.produce("user-events", b"v").result(timeout=3).dead_lettered
    finally:
        p.close()


def test_dlq_failure_surfaces_as_error_not_silent_loss():
    p, _ = make(
        max_retries=0, failures={"user-events": ["_TRANSPORT"], "user-events.dlq": ["_TRANSPORT"]}
    )
    try:
        with pytest.raises(ProducerError, match="message lost"):
            p.produce("user-events", b"v").result(timeout=3)
    finally:
        p.close()


def test_dead_letter_topics_are_not_dead_lettered_again():
    p, fake = make(max_retries=0, failures={"x.dlq": ["_TRANSPORT"]})
    try:
        with pytest.raises(ProducerError):
            p.produce("x.dlq", b"v").result(timeout=3)
        assert not [m for m in fake.produced if m["topic"] == "x.dlq.dlq"]
    finally:
        p.close()


def test_transaction_commits_all_messages_atomically():
    fake = FakeKafkaProducer()

    def factory(conf):
        fake.conf = conf
        return fake

    t = TransactionalProducer("x:9092", producer_factory=factory)
    n = t.send_atomic([OutMessage("a", b"1"), OutMessage("b", b"2")])
    assert n == 2
    assert fake.txn_log == ["init", "begin", "commit"]
    assert "transactional.id" in fake.conf and fake.conf["enable.idempotence"] is True


def test_transaction_aborts_on_commit_failure():
    from confluent_kafka import KafkaError, KafkaException

    fake = FakeKafkaProducer()
    fake.fail_commit_with = KafkaException(
        KafkaError(KafkaError._FAIL, "boom", fatal=False, retriable=False)
    )
    t = TransactionalProducer("x:9092", producer_factory=lambda c: fake)
    with pytest.raises(ProducerError, match="aborted"):
        t.send_atomic([OutMessage("a", b"1")])
    assert fake.txn_log[-1] == "abort"
