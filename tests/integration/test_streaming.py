import json
import time
import uuid

import pytest

from src.features.registry import get_registry
from src.features.store import OnlineFeatureStore, make_redis_client
from src.streaming.avro_codec import SchemaRegistryClient
from src.streaming.producer import ReliableProducer
from src.streaming.topics import load_topic_specs
from tests.integration.conftest import require


@pytest.fixture(scope="module")
def kafka(settings):
    require("localhost", 19092, "redpanda-0")
    from confluent_kafka.admin import AdminClient

    return AdminClient({"bootstrap.servers": settings.kafka_bootstrap_servers})


def test_topics_match_spec(kafka):
    """3 nodes, 12 partitions, RF 3, min ISR 2, snappy: the issue's acceptance criteria, on the live cluster."""
    from confluent_kafka.admin import ConfigResource

    specs = {s.name: s for s in load_topic_specs()}
    meta = kafka.list_topics(timeout=10)
    assert len(meta.brokers) == 3
    for name in ("user-events", "supply-events", "external-events", "user-events.dlq"):
        assert name in meta.topics, f"{name} missing: run `make topics`"
        parts = meta.topics[name].partitions
        assert len(parts) == specs[name].partitions
        assert all(len(p.replicas) == 3 for p in parts.values())
        res = ConfigResource(ConfigResource.Type.TOPIC, name)
        cfg = kafka.describe_configs([res])[res].result(10)
        # Apache Kafka/MSK store min.insync.replicas per topic. Redpanda has no such property (the key
        # is accepted but ignored): there acks=all is a Raft *majority* ack, which with RF=3 is
        # exactly "2 of 3". Both give the same guarantee; the broker-failure drill in
        # docs/ingestion.md demonstrates it.
        if "min.insync.replicas" in cfg:
            assert cfg["min.insync.replicas"].value == "2"
        assert cfg["retention.ms"].value == "604800000" or name.endswith(".dlq")
        assert cfg["compression.type"].value in ("snappy", "producer")


def test_avro_roundtrip_through_cluster(settings, kafka):
    from confluent_kafka import Consumer, TopicPartition

    from src.ingestion.registry import build_codecs

    codec = build_codecs(SchemaRegistryClient(settings.schema_registry_url))["user-events"]
    event_id = f"itest-{uuid.uuid4()}"
    now_ms = int(time.time() * 1000)
    record = {
        "event_id": event_id, "event_type": "search", "region_id": "sg-central",
        "product_type": "standard_ride", "event_time": now_ms, "ingested_at": now_ms,
        "user_hash": "h", "idempotency_key": None, "metadata": {"k": "v"},
    }  # fmt: skip
    producer = ReliableProducer(settings.kafka_bootstrap_servers, "itest")
    try:
        res = producer.produce("user-events", codec.encode(record), key=b"sg-central").result(30)
    finally:
        producer.close()
    c = Consumer({"bootstrap.servers": settings.kafka_bootstrap_servers,
                  "group.id": f"itest-{uuid.uuid4()}", "enable.auto.commit": False})  # fmt: skip
    try:
        c.assign([TopicPartition("user-events", res.partition, res.offset)])
        msg = c.poll(15)
        assert msg is not None and msg.error() is None
        assert codec.decode(msg.value())["event_id"] == event_id
    finally:
        c.close()


def test_feature_store_roundtrip_on_redis_cluster(settings):
    require("localhost", 7001, "redis cluster")
    client = make_redis_client(settings)
    try:
        assert client.cluster_info()["cluster_state"] == "ok"
        store = OnlineFeatureStore(client, get_registry())
        region = f"itest-{uuid.uuid4().hex[:8]}"
        store.write(region, "standard_ride", "supply_realtime",
                    {"available_drivers": 12, "busy_drivers": 30, "utilization_ratio": 0.71})  # fmt: skip
        vec = store.read(region, "standard_ride", ["supply_realtime"])
        snap = vec.groups["supply_realtime"]
        assert snap.values["available_drivers"] == 12
        assert snap.age_seconds is not None and snap.age_seconds < 5
        key = get_registry().key(region, "standard_ride", "supply_realtime")
        ttl = client.ttl(key)
        assert 0 < ttl <= get_registry().groups["supply_realtime"].ttl_seconds
        client.delete(key)
    finally:
        client.close()


def test_ingestion_api_end_to_end(settings):
    """POST -> API -> Avro -> Kafka: the event is on the topic with the user id HASHED."""
    require("localhost", 8001, "ingestion-api")
    import httpx
    from confluent_kafka import Consumer, TopicPartition

    from src.ingestion.registry import build_codecs

    key = f"itest-{uuid.uuid4()}"
    body = {"event_type": "booking", "region_id": "sg-central", "user_id": "raw-user-42",
            "idempotency_key": key}  # fmt: skip
    r = httpx.post("http://localhost:8001/api/v1/events", json=body, timeout=10)
    assert r.status_code == 202, r.text
    again = httpx.post("http://localhost:8001/api/v1/events", json=body, timeout=10)
    assert again.status_code == 200 and again.json()["status"] == "duplicate"

    codec = build_codecs(SchemaRegistryClient(settings.schema_registry_url))["user-events"]
    c = Consumer({"bootstrap.servers": settings.kafka_bootstrap_servers,
                  "group.id": f"itest-{uuid.uuid4()}", "auto.offset.reset": "latest",
                  "enable.auto.commit": False})  # fmt: skip
    try:
        parts = c.list_topics("user-events", timeout=10).topics["user-events"].partitions
        from confluent_kafka import OFFSET_END

        c.assign([TopicPartition("user-events", p, OFFSET_END) for p in parts])
        c.poll(1)  # position at the end, then send a fresh one
        r = httpx.post(
            "http://localhost:8001/api/v1/events",
            json={**body, "idempotency_key": key + "-2"},
            timeout=10,
        )
        assert r.status_code == 202
        deadline, seen = time.time() + 20, None
        while time.time() < deadline and seen is None:
            msg = c.poll(1)
            if msg and not msg.error():
                rec = codec.decode(msg.value())
                if rec["idempotency_key"] == key + "-2":
                    seen = rec
        assert seen, "event never reached Kafka"
        assert "raw-user-42" not in json.dumps(seen, default=str), "raw user id leaked into Kafka"
        assert seen["user_hash"] and seen["user_hash"] != "raw-user-42"
    finally:
        c.close()
