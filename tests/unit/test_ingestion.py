from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from src.common.config import Settings
from src.ingestion.idempotency import InMemoryIdempotencyStore
from src.ingestion.main import create_app
from src.ingestion.ratelimit import Decision, InMemoryTokenBucket
from src.ingestion.registry import build_codecs
from src.ingestion.service import IngestionService
from src.streaming.producer import OutMessage, ProducerError, ReliableProducer
from tests.fakes import FakeKafkaProducer


class StubRegistry:
    def register(self, subject, schema, compatibility="BACKWARD"):
        return 1

    def ping(self):
        return True


class FailingLimiter:
    async def check(self, *a, **k):
        raise ConnectionError("redis down")


class FailingIdem:
    async def claim(self, *a):
        raise ConnectionError("redis down")

    async def confirm(self, *a):
        raise ConnectionError("redis down")

    async def release(self, *a):
        raise ConnectionError("redis down")


class FakeTxn:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    def send_atomic(self, msgs, **_):
        if self.fail:
            raise ProducerError("aborted")
        self.sent.append(list(msgs))
        return len(msgs)


def make_service(settings=None, kafka=None, **kw):
    settings = settings or Settings(ingestion_hash_salt="test-salt")
    kafka = kafka or FakeKafkaProducer()
    producer = ReliableProducer(
        "x",
        producer_factory=lambda c: kafka,
        backoff_base=0.001,
        backoff_max=0.002,
        poll_interval=0.002,
        max_retries=1,
    )
    svc = IngestionService(
        settings,
        build_codecs(StubRegistry()),
        producer,
        kw.pop("idempotency", InMemoryIdempotencyStore()),
        kw.pop("limiter", InMemoryTokenBucket()),
        **kw,
    )
    return svc, kafka, producer


def booking(**over):
    e = {"event_type": "booking", "region_id": "sg-central", "user_id": "user-123"}
    return {**e, **over}


@pytest.fixture
def client():
    svc, kafka, producer = make_service(
        health_checks={"redis": lambda: True, "kafka": lambda: True}
    )
    app = create_app(service=svc, settings=svc.s)
    with TestClient(app) as c:
        c.kafka, c.svc = kafka, svc
        yield c
    producer.close()


# ---------------------------------------------------------------- service
async def test_accepts_and_enriches_event_with_hashed_user():
    svc, kafka, producer = make_service()
    from src.ingestion.models import EventIn

    res = await svc.ingest(EventIn(**booking()))
    producer.close()
    assert res.status == "accepted" and res.topic == "user-events"
    msg = kafka.produced[0]
    rec = svc.codecs["user-events"].decode(msg["value"])
    assert rec["event_id"] == res.event_id
    assert (
        rec["user_hash"] != "user-123" and b"user-123" not in msg["value"]
    )  # PII never reaches Kafka
    assert rec["ingested_at"] >= rec["event_time"] - timedelta(
        seconds=1
    )  # timestamp-millis decodes to datetime
    assert msg["key"] == b"sg-central"
    assert dict(msg["headers"])["event_id"] == res.event_id.encode()


async def test_routes_event_types_to_topics():
    svc, kafka, producer = make_service()
    from src.ingestion.models import EventIn

    await svc.ingest(
        EventIn(
            event_type="driver_status", region_id="sg-central", driver_id="d1", status="available"
        )
    )
    await svc.ingest(EventIn(event_type="weather", region_id="sg-central", value=28.5))
    producer.close()
    assert [m["topic"] for m in kafka.produced] == ["supply-events", "external-events"]


async def test_rejects_stale_and_future_timestamps():
    svc, _, producer = make_service()
    from src.ingestion.models import EventIn

    old = datetime.now(UTC) - timedelta(hours=2)
    future = datetime.now(UTC) + timedelta(hours=1)
    assert (await svc.ingest(EventIn(**booking(timestamp=old)))).status == "invalid"
    assert (await svc.ingest(EventIn(**booking(timestamp=future)))).status == "invalid"
    producer.close()


async def test_duplicate_idempotency_key_is_dropped_once():
    svc, kafka, producer = make_service()
    from src.ingestion.models import EventIn

    ev = EventIn(**booking(idempotency_key="key-12345678"))
    assert (await svc.ingest(ev)).status == "accepted"
    assert (await svc.ingest(ev)).status == "duplicate"
    producer.close()
    assert len(kafka.produced) == 1


async def test_failed_produce_releases_idempotency_key_so_retry_succeeds():
    kafka = FakeKafkaProducer(
        failures={"user-events": ["_TRANSPORT"] * 5, "user-events.dlq": ["_TRANSPORT"] * 5}
    )
    svc, _, producer = make_service(kafka=kafka)
    from src.ingestion.models import EventIn

    ev = EventIn(**booking(idempotency_key="key-12345678"))
    assert (await svc.ingest(ev)).status == "failed"
    kafka.failures.clear()
    assert (await svc.ingest(ev)).status == "accepted"  # not wrongly flagged duplicate
    producer.close()


async def test_poison_message_goes_to_dlq_and_is_reported_dead_lettered():
    kafka = FakeKafkaProducer(failures={"user-events": ["MSG_SIZE_TOO_LARGE"]})
    svc, _, producer = make_service(kafka=kafka)
    from src.ingestion.models import EventIn

    res = await svc.ingest(EventIn(**booking()))
    producer.close()
    assert res.status == "accepted" and res.dead_lettered and res.topic == "user-events.dlq"


async def test_per_user_rate_limit_then_other_users_unaffected():
    svc, _, producer = make_service(
        settings=Settings(ingestion_hash_salt="s", ingestion_rate_limit_user_per_min=2)
    )
    from src.ingestion.models import EventIn

    statuses = [(await svc.ingest(EventIn(**booking()))).status for _ in range(3)]
    other = await svc.ingest(EventIn(**booking(user_id="someone-else")))
    producer.close()
    assert statuses == ["accepted", "accepted", "rate_limited"]
    assert other.status == "accepted"


async def test_per_region_rate_limit():
    svc, _, producer = make_service(
        settings=Settings(ingestion_hash_salt="s", ingestion_rate_limit_region_per_sec=1)
    )
    from src.ingestion.models import EventIn

    a = await svc.ingest(EventIn(**booking(user_id="u1")))
    b = await svc.ingest(EventIn(**booking(user_id="u2")))
    c = await svc.ingest(EventIn(**booking(user_id="u3", region_id="other-region")))
    producer.close()
    assert (a.status, b.status, c.status) == ("accepted", "rate_limited", "accepted")
    assert b.retry_after_seconds and b.retry_after_seconds > 0


async def test_redis_outage_degrades_gracefully_instead_of_rejecting_traffic():
    svc, kafka, producer = make_service(limiter=FailingLimiter(), idempotency=FailingIdem())
    from src.ingestion.models import EventIn

    res = await svc.ingest(EventIn(**booking(idempotency_key="key-12345678")))
    producer.close()
    assert res.status == "accepted" and len(kafka.produced) == 1


async def test_hot_region_is_sub_keyed_across_partitions():
    s = Settings(
        ingestion_hash_salt="s",
        ingestion_hot_regions="sg-central",
        ingestion_hot_region_subkeys=4,
        ingestion_rate_limit_region_per_sec=10**6,
        ingestion_rate_limit_user_per_min=10**6,
    )
    svc, kafka, producer = make_service(settings=s)
    from src.ingestion.models import EventIn

    for i in range(40):
        await svc.ingest(EventIn(**booking(user_id=f"u{i}")))
    producer.close()
    keys = {m["key"] for m in kafka.produced}
    assert len(keys) > 1 and all(k.startswith(b"sg-central#") for k in keys)
    assert all(int(k.split(b"#")[1]) < 4 for k in keys)


async def test_batch_reports_per_item_results_and_commits_valid_ones_atomically():
    txn = FakeTxn()
    svc, kafka, producer = make_service(txn_producer=txn)
    batch = [
        booking(user_id="a"),
        {"event_type": "nope"},
        booking(user_id="b", idempotency_key="key-12345678"),
        booking(user_id="c", idempotency_key="key-12345678"),
    ]
    res = await svc.ingest_batch(batch)
    producer.close()
    assert [r.status for r in res.results] == ["accepted", "invalid", "accepted", "duplicate"]
    assert (res.accepted, res.duplicates, res.rejected) == (2, 1, 1)
    assert len(txn.sent) == 1 and len(txn.sent[0]) == 2 and not kafka.produced


async def test_batch_transaction_failure_fails_whole_valid_set_and_releases_keys():
    txn = FakeTxn(fail=True)
    svc, _, producer = make_service(txn_producer=txn)
    batch = [booking(user_id="a", idempotency_key="key-aaaaaaaa"), booking(user_id="b")]
    res = await svc.ingest_batch(batch)
    assert [r.status for r in res.results] == ["failed", "failed"]
    txn.fail = False
    again = await svc.ingest_batch([batch[0]])
    producer.close()
    assert again.results[0].status == "accepted"


# -------------------------------------------------------------------- API
def test_api_accepts_event_with_202(client):
    r = client.post("/api/v1/events", json=booking())
    assert r.status_code == 202
    body = r.json()
    assert body["status"] == "accepted" and body["event_id"] and "x-request-id" in r.headers


@pytest.mark.parametrize(
    "payload",
    [
        {"event_type": "booking", "region_id": "sg-central"},  # missing user_id
        {"event_type": "booking", "region_id": "Bad Region!", "user_id": "u"},  # bad region id
        {"event_type": "refund", "region_id": "sg-central", "user_id": "u"},  # unknown type
        {"event_type": "weather", "region_id": "sg-central"},  # missing value
        {
            "event_type": "driver_status",
            "region_id": "sg-central",
            "driver_id": "d",
        },  # missing status
        booking(extra_field=1),  # unknown field
        booking(metadata={"email": "a@b.c"}),  # PII key
        booking(timestamp="2026-01-01T10:00:00"),  # naive timestamp
    ],
)
def test_api_rejects_invalid_payloads_with_422(client, payload):
    assert client.post("/api/v1/events", json=payload).status_code == 422


def test_api_duplicate_is_200_not_an_error(client):
    p = booking(idempotency_key="key-12345678")
    assert client.post("/api/v1/events", json=p).status_code == 202
    r = client.post("/api/v1/events", json=p)
    assert r.status_code == 200 and r.json()["status"] == "duplicate"


def test_api_rate_limit_returns_429_with_retry_after(client):
    client.svc.s.ingestion_rate_limit_user_per_min = 1
    client.post("/api/v1/events", json=booking())
    r = client.post("/api/v1/events", json=booking())
    assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1


def test_api_batch_limits_and_results(client):
    assert client.post("/api/v1/events/batch", json={"events": []}).status_code == 413
    r = client.post("/api/v1/events/batch", json={"events": [booking(user_id="a"), {"bad": 1}]})
    assert r.status_code == 200 and r.json()["accepted"] == 1 and r.json()["rejected"] == 1


def test_probes_and_metrics(client):
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/ready").status_code == 200
    client.post("/api/v1/events", json=booking())
    m = client.get("/metrics").text
    assert 'ingestion_events_total{event_type="booking",outcome="accepted"}' in m
    assert 'http_requests_total{method="POST",route="/api/v1/events"' in m


def test_readiness_fails_when_dependency_down():
    svc, _, producer = make_service(health_checks={"kafka": lambda: False})
    with TestClient(create_app(service=svc, settings=svc.s)) as c:
        assert c.get("/ready").status_code == 503
        assert c.get("/health").status_code == 200  # liveness must not depend on Kafka
    producer.close()


def test_outmessage_is_importable():
    assert OutMessage("t", b"v").topic == "t" and Decision(True).allowed


def test_ready_stays_200_when_only_redis_is_down():
    """Redis is a soft dependency (idempotency / rate limit fail open): never pull pods for it."""
    svc, _, _ = make_service(health_checks={"redis": lambda: False, "kafka": lambda: True})
    with TestClient(create_app(service=svc, settings=Settings(_env_file=None))) as c:
        r = c.get("/ready")
        assert r.status_code == 200
        assert r.json()["status"] == "degraded"
        assert r.json()["checks"] == {"redis": False, "kafka": True}


# ------------------------------------------- concurrent admission (batch)
async def test_batch_admits_a_repeated_idempotency_key_exactly_once():
    """Admission runs concurrently; the atomic claim must still let exactly one copy through."""
    svc, kafka, producer = make_service(txn_producer=FakeTxn())
    batch = [booking(user_id=f"u{i}", idempotency_key="same-key-123") for i in range(25)]
    res = await svc.ingest_batch(batch)
    producer.close()
    assert (res.accepted, res.duplicates) == (1, 24)


async def test_batch_does_not_overspend_the_region_rate_limit():
    settings = Settings(ingestion_hash_salt="test-salt", ingestion_rate_limit_region_per_sec=5)
    svc, _, producer = make_service(settings=settings, txn_producer=FakeTxn())
    res = await svc.ingest_batch([booking(user_id=f"u{i}") for i in range(30)])
    producer.close()
    limited = [r for r in res.results if r.status == "rate_limited"]
    assert res.accepted <= 6 and len(limited) >= 24  # capacity 5 (+ at most one refilled token)
    assert all(r.retry_after_seconds is not None for r in limited)


async def test_batch_admission_concurrency_is_bounded():
    import asyncio

    from src.ingestion.ratelimit import Decision
    from src.ingestion.service import ADMIT_CONCURRENCY

    class Probe:
        in_flight = peak = 0

        async def check(self, key, cap, per):
            Probe.in_flight += 1
            Probe.peak = max(Probe.peak, Probe.in_flight)
            await asyncio.sleep(0.002)
            Probe.in_flight -= 1
            return Decision(True)

    svc, _, producer = make_service(limiter=Probe(), txn_producer=FakeTxn())
    res = await svc.ingest_batch([booking(user_id=f"u{i}") for i in range(200)])
    producer.close()
    assert res.accepted == 200
    # each event makes up to 2 limiter calls, but only ADMIT_CONCURRENCY events are admitted at once
    assert 1 < Probe.peak <= ADMIT_CONCURRENCY
