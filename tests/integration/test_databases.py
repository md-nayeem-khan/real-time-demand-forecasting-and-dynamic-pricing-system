import time

import pytest
import sqlalchemy as sa

from tests.integration.conftest import require

PRIMARY = "postgresql+psycopg://pricing:pricing@localhost:5432/pricing"
REPLICA = "postgresql+psycopg://pricing:pricing@localhost:5433/pricing"
PGBOUNCER = "postgresql+psycopg://pricing:pricing@localhost:6432/pricing"


@pytest.fixture(scope="module")
def primary():
    require("localhost", 5432, "postgres primary")
    eng = sa.create_engine(PRIMARY)
    yield eng
    eng.dispose()


def test_alembic_schema_is_at_head(primary):
    with primary.connect() as c:
        version = c.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
        tables = {r[0] for r in c.execute(sa.text(
            "SELECT tablename FROM pg_tables WHERE schemaname='public'"))}  # fmt: skip
    assert version == "0001"
    assert {"regions", "products", "pricing_rules", "config_audit", "ab_test_configs",
            "model_deployments"} <= tables  # fmt: skip


def test_db_rejects_inverted_multiplier_range(primary):
    """Constraints live in the database: a bad deploy cannot write min > max."""
    with pytest.raises(sa.exc.IntegrityError), primary.begin() as c:
        c.execute(sa.text(
            "INSERT INTO pricing_rules (region_id, product_type, base_price, min_multiplier, "
            "max_multiplier, effective_date, created_by) "
            "SELECT region_id, 'standard_ride', 5, 2.0, 1.0, DATE '2099-01-01', 'itest' "
            "FROM regions LIMIT 1"))  # fmt: skip


def test_config_audit_is_append_only(primary):
    with primary.begin() as c:
        c.execute(sa.text(
            "INSERT INTO config_audit (actor, change_type, entity_type, entity_id) "
            "VALUES ('itest','create','rule','itest-1')"))  # fmt: skip
    for stmt in ("UPDATE config_audit SET actor='x'", "DELETE FROM config_audit",
                 "TRUNCATE config_audit"):  # fmt: skip
        with pytest.raises(sa.exc.DBAPIError, match="append-only"), primary.begin() as c:
            c.execute(sa.text(stmt))


def test_replica_follows_primary(primary):
    require("localhost", 5433, "postgres replica")
    marker = f"itest-{int(time.time())}"
    with primary.begin() as c:
        c.execute(
            sa.text("INSERT INTO products (product_type, name) VALUES (:p, :p)"), {"p": marker}
        )
    replica = sa.create_engine(REPLICA)
    try:
        deadline = time.time() + 15
        while time.time() < deadline:
            with replica.connect() as c:
                if c.execute(sa.text("SELECT 1 FROM products WHERE product_type=:p"),
                             {"p": marker}).first():  # fmt: skip
                    break
            time.sleep(0.5)
        else:
            pytest.fail("write did not reach the replica within 15s")
        with replica.connect() as c:
            assert c.execute(sa.text("SELECT pg_is_in_recovery()")).scalar_one() is True
        with pytest.raises(sa.exc.DBAPIError), replica.begin() as c:  # read-only
            c.execute(sa.text("DELETE FROM products WHERE product_type=:p"), {"p": marker})
    finally:
        replica.dispose()
        with primary.begin() as c:
            c.execute(sa.text("DELETE FROM products WHERE product_type=:p"), {"p": marker})


def test_pgbouncer_pools_connections():
    require("localhost", 6432, "pgbouncer")
    eng = sa.create_engine(PGBOUNCER, pool_size=1)
    try:
        with eng.connect() as c:
            assert c.execute(sa.text("SELECT 1")).scalar_one() == 1
    finally:
        eng.dispose()


def test_clickhouse_migrations_applied():
    require("localhost", 8123, "clickhouse")
    import clickhouse_connect

    ch = clickhouse_connect.get_client(host="localhost", port=8123, username="pricing",
                                       password="pricing", database="pricing")  # fmt: skip
    tables = {r[0] for r in ch.query("SHOW TABLES").result_rows}
    assert {"events_raw", "supply_events_raw", "external_events_raw", "demand_hourly",
            "pricing_decisions", "model_performance"} <= tables  # fmt: skip


def test_clickhouse_replacing_merge_tree_dedupes_replays():
    require("localhost", 8123, "clickhouse")
    import datetime as dt

    import clickhouse_connect

    ch = clickhouse_connect.get_client(host="localhost", port=8123, username="pricing",
                                       password="pricing", database="pricing")  # fmt: skip
    now = dt.datetime.now(dt.UTC)
    eid = f"itest-{int(time.time() * 1000)}"
    row = [eid, "booking", "sg-central", "standard_ride", now, now, "h", None, {}]
    cols = ["event_id", "event_type", "region_id", "product_type", "event_time", "ingested_at",
            "user_hash", "idempotency_key", "metadata"]  # fmt: skip
    ch.insert(
        "events_raw", [row, row], column_names=cols
    )  # same key twice = an at-least-once replay
    ch.command("OPTIMIZE TABLE events_raw FINAL")
    n = ch.query("SELECT count() FROM events_raw WHERE event_id = {e:String}",
                 parameters={"e": eid}).result_rows[0][0]  # fmt: skip
    ch.command("ALTER TABLE events_raw DELETE WHERE event_id = {e:String}", parameters={"e": eid})
    assert n == 1
