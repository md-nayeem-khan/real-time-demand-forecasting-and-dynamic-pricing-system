"""Self-provisioned integration tests (issue #22): each dependency is a throwaway container
started by testcontainers, so these run anywhere Docker runs -- no Compose stack, no shared
state, no port clashes with a developer's running stack.

    pytest tests/integration/test_containers.py -m integration -v

What they prove that unit tests (in-memory fakes) cannot:

* the Alembic migrations apply cleanly to an EMPTY PostgreSQL, and the SQL repositories behave
  exactly like the in-memory ones the unit tests use (optimistic locking, audit, two-person rule)
* the forecast store's Redis pipeline, TTLs and last-known-good fallback against a real server
* an Avro event survives the real producer -> broker -> consumer path with a schema registry

Every fixture skips (never fails) when Docker is not reachable.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import date

import pytest
import sqlalchemy as sa

pytest.importorskip("testcontainers")

PG_IMAGE = "postgres:17-alpine"  # same as deployments/docker/docker-compose.yml
REDIS_IMAGE = "redis:7.4-alpine"
REDPANDA_IMAGE = "docker.redpanda.com/redpandadata/redpanda:v24.3.7"


def _docker_available() -> bool:
    try:
        import docker

        docker.from_env(timeout=3).ping()
        return True
    except Exception:  # noqa: BLE001 - any failure means "no Docker here"
        return False


@pytest.fixture(scope="session", autouse=True)
def _need_docker():
    if not _docker_available():
        pytest.skip("Docker is not reachable: testcontainers tests need a Docker daemon")


# ------------------------------------------------------------------------------ PostgreSQL
@pytest.fixture(scope="module")
def pg_engine():
    from alembic import command
    from alembic.config import Config
    from testcontainers.postgres import PostgresContainer

    from scripts.seed_dev_data import _UPSERTS, build_rows

    with PostgresContainer(PG_IMAGE, username="pricing", password="pricing", dbname="pricing",
                           driver="psycopg") as pg:  # fmt: skip
        url = pg.get_connection_url()
        cfg = Config("alembic.ini")
        cfg.set_main_option("sqlalchemy.url", url)
        command.upgrade(cfg, "head")
        engine = sa.create_engine(url)
        rows = build_rows()
        with engine.begin() as conn:
            for table in ("regions", "products", "pricing_rules"):
                conn.execute(sa.text(_UPSERTS[table]), rows[table])
        yield engine
        engine.dispose()


def test_migrations_apply_to_an_empty_database(pg_engine):
    with pg_engine.connect() as c:
        head = c.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
        tables = {r[0] for r in c.execute(sa.text(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"))}  # fmt: skip
        roles = {r[0] for r in c.execute(sa.text("SELECT rolname FROM pg_roles"))}
    assert head == "0003"
    assert {"regions", "pricing_rules", "pricing_overrides", "config_audit"} <= tables
    assert {"pricing_readonly", "pricing_app"} <= roles


def test_sql_rule_repository_matches_the_in_memory_contract(pg_engine):
    from src.pricing.models import PricingRule
    from src.pricing.rules import NotFound, SqlRuleRepository, VersionConflict

    repo = SqlRuleRepository(pg_engine)
    seeded = repo.list_rules()
    assert {r.region_id for r in seeded} >= {"sg-central", "dhk-gulshan"}

    rule = PricingRule("sg-central", "standard_ride", 9.5, effective_date=date(2099, 1, 1))
    created = repo.create_rule(rule, "alice", "itest launch")
    assert created.id is not None and created.version == 1
    updated = repo.update_rule(created.id, {"base_price": 10.0}, 1, "bob", "pricier")
    assert updated.version == 2 and updated.base_price == 10.0
    with pytest.raises(VersionConflict):  # optimistic locking survives a real round trip
        repo.update_rule(created.id, {"base_price": 11.0}, 1, "carol")
    with pytest.raises(VersionConflict):  # unique (region, product, effective_date)
        repo.create_rule(rule, "alice")
    assert [h["version"] for h in repo.rule_history(created.id)] == [1, 2]
    repo.delete_rule(created.id, 2, "bob", "itest cleanup")
    with pytest.raises(NotFound):
        repo.get_rule(created.id)
    with pg_engine.connect() as c:
        changes = c.execute(sa.text(
            "SELECT change_type FROM config_audit WHERE entity_id = :id ORDER BY id"),
            {"id": str(created.id)}).scalars().all()  # fmt: skip
    assert changes == ["create", "update", "delete"]


def test_two_person_rule_for_global_overrides_is_enforced_in_sql(pg_engine):
    from src.pricing.rules import Forbidden, SqlRuleRepository, new_override

    repo = SqlRuleRepository(pg_engine)
    ov = repo.create_override(new_override("global", "freeze", "itest incident", "alice"))
    assert ov.status == "pending"
    with pytest.raises(Forbidden):
        repo.approve_override(ov.id, "alice")
    assert repo.approve_override(ov.id, "bob").status == "active"
    assert repo.revoke_override(ov.id, "bob", "itest over").status == "revoked"
    assert ov.id not in {o.id for o in repo.list_overrides()}


def test_concurrent_writers_cannot_both_win(pg_engine):
    """Two pods updating the same rule version: exactly one succeeds (row-level check)."""
    from concurrent.futures import ThreadPoolExecutor

    from src.pricing.models import PricingRule
    from src.pricing.rules import SqlRuleRepository, VersionConflict

    repo = SqlRuleRepository(pg_engine)
    rule = repo.create_rule(
        PricingRule("kl-central", "standard_ride", 7.0, effective_date=date(2098, 6, 1)), "itest"
    )

    def bump(price: float):
        try:
            return SqlRuleRepository(pg_engine).update_rule(
                rule.id, {"base_price": price}, 1, "itest"
            )
        except VersionConflict:
            return None

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(bump, [7.5 + i / 10 for i in range(8)]))
    assert sum(r is not None for r in results) == 1
    assert repo.get_rule(rule.id).version == 2


# ------------------------------------------------------------------------------ Redis
@pytest.fixture(scope="module")
def redis_url():
    from testcontainers.redis import RedisContainer

    with RedisContainer(REDIS_IMAGE) as rc:
        yield f"redis://{rc.get_container_host_ip()}:{rc.get_exposed_port(6379)}/0"


def test_forecast_store_roundtrip_ttl_and_last_known_good(redis_url):
    import redis.asyncio as aioredis

    from src.forecast.store import ForecastRecord, ForecastStore

    async def scenario():
        r = aioredis.from_url(redis_url)
        try:
            store = ForecastStore(r)
            now_ms = int(time.time() * 1000)
            recs = [
                ForecastRecord(
                    region_id="sg-central",
                    product_type="standard_ride",
                    horizon_minutes=h,
                    demand=100.0 + h,
                    lower=90.0,
                    upper=120.0 + h,
                    confidence=0.9,
                    baseline=95.0,
                    model_version="v1",
                    variant="champion",
                    computed_at_ms=now_ms,
                )
                for h in (1, 5, 15)
            ]
            await store.write(recs, ttl=1)
            got = await store.get("sg-central", "standard_ride", 5)
            assert got is not None and got.demand == 105.0
            await asyncio.sleep(1.5)  # the fresh keys expire ...
            assert await store.get("sg-central", "standard_ride", 5) is None
            lkg = await store.last_known_good("sg-central", "standard_ride")
            assert [x.horizon_minutes for x in lkg] == [1, 5, 15]  # ... the fallback does not
        finally:
            await r.aclose()

    asyncio.run(scenario())


# ------------------------------------------------------------------------------ Kafka
@pytest.fixture(scope="module")
def redpanda():
    from testcontainers.kafka import RedpandaContainer

    with RedpandaContainer(REDPANDA_IMAGE) as rp:
        yield rp.get_bootstrap_server(), rp.get_schema_registry_address()


def test_avro_event_survives_producer_broker_consumer(redpanda):
    from confluent_kafka import Consumer, TopicPartition
    from confluent_kafka.admin import AdminClient, NewTopic

    from src.ingestion.registry import build_codecs
    from src.streaming.avro_codec import SchemaRegistryClient
    from src.streaming.producer import ReliableProducer

    bootstrap, registry = redpanda
    admin = AdminClient({"bootstrap.servers": bootstrap})
    # single broker: RF 1 here; the replicated layout is covered by test_streaming.py on Compose
    admin.create_topics([NewTopic("user-events", 3, 1)])["user-events"].result(30)

    codec = build_codecs(SchemaRegistryClient(registry))["user-events"]
    event_id = f"itest-{uuid.uuid4()}"
    now_ms = int(time.time() * 1000)
    record = {
        "event_id": event_id, "event_type": "search", "region_id": "sg-central",
        "product_type": "standard_ride", "event_time": now_ms, "ingested_at": now_ms,
        "user_hash": "h", "idempotency_key": None, "metadata": {"k": "v"},
    }  # fmt: skip
    producer = ReliableProducer(bootstrap, "itest")
    try:
        res = producer.produce("user-events", codec.encode(record), key=b"sg-central").result(30)
    finally:
        producer.close()
    consumer = Consumer({"bootstrap.servers": bootstrap, "group.id": f"itest-{uuid.uuid4()}",
                         "enable.auto.commit": False})  # fmt: skip
    try:
        consumer.assign([TopicPartition("user-events", res.partition, res.offset)])
        msg = consumer.poll(15)
        assert msg is not None and msg.error() is None
        assert codec.decode(msg.value())["event_id"] == event_id
    finally:
        consumer.close()
