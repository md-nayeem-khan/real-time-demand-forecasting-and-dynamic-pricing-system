"""Real-time feature computation job (PyFlink Table API).   issue #5

Submit:   flink run -d -py src/streaming/flink/feature_job.py
(see deployments/docker/docker-compose.yml: `docker compose --profile flink up`)

Guarantees
* Event-time windows with watermarks (30s for demand, 5s for supply) and idle-source handling,
  so a quiet partition can never stall the watermark of the 12-partition topics.
* Checkpointing every 30s in EXACTLY_ONCE mode, RocksDB state, retained externalized
  checkpoints -> restart from the last checkpoint after a crash/redeploy.
* Redis writes are idempotent + monotonic (replayed windows cannot regress features);
  the `demand-signals` Kafka sink is transactional (exactly-once, read_committed consumers).
"""

from __future__ import annotations

import os

from pyflink.datastream import StreamExecutionEnvironment
from pyflink.table import EnvironmentSettings, StreamTableEnvironment

from src.features.regions import load_region_rows
from src.features.registry import get_registry
from src.streaming.flink import sql
from src.streaming.flink.redis_udf import write_features


def configure(t_env: StreamTableEnvironment) -> None:
    c = t_env.get_config()
    c.set("pipeline.name", "pricing-feature-job")
    c.set("table.local-time-zone", "UTC")
    c.set("table.exec.source.idle-timeout", os.getenv("FLINK_SOURCE_IDLE_TIMEOUT", "10 s"))
    c.set(
        "table.optimizer.agg-phase-strategy", "TWO_PHASE"
    )  # local pre-aggregation: hot regions don't skew
    # Fault tolerance (also set cluster-wide in compose, repeated so the job is self-contained)
    c.set("execution.checkpointing.interval", os.getenv("FLINK_CHECKPOINT_INTERVAL", "30 s"))
    c.set("execution.checkpointing.mode", "EXACTLY_ONCE")
    c.set("execution.checkpointing.min-pause", "10 s")
    c.set("execution.checkpointing.timeout", "5 min")
    c.set("execution.checkpointing.tolerable-failed-checkpoints", "3")
    c.set("execution.checkpointing.externalized-checkpoint-retention", "RETAIN_ON_CANCELLATION")
    c.set("state.backend.type", "rocksdb")
    c.set("state.backend.incremental", "true")
    c.set("restart-strategy.type", "exponential-delay")
    c.set("python.executable", "python3")
    c.set("python.client.executable", "python3")


def build_job(t_env: StreamTableEnvironment) -> None:
    bootstrap = os.environ["KAFKA_BOOTSTRAP_SERVERS"]
    registry_url = os.environ["SCHEMA_REGISTRY_URL"]
    registry = get_registry()
    tiers = {r["region_id"]: r["tier"] for r in load_region_rows()}

    t_env.create_temporary_system_function("write_features", write_features)
    t_env.execute_sql(
        sql.source_ddl(
            "user_events",
            "user-events",
            sql.USER_COLS,
            sql.WM_DEMAND,
            "flink-feature-job",
            bootstrap,
            registry_url,
        )
    )
    t_env.execute_sql(
        sql.source_ddl(
            "supply_events",
            "supply-events",
            sql.SUPPLY_COLS,
            sql.WM_SUPPLY,
            "flink-feature-job",
            bootstrap,
            registry_url,
        )
    )
    t_env.execute_sql(sql.BLACKHOLE_DDL)
    t_env.execute_sql(sql.demand_signals_sink_ddl(bootstrap, registry_url))

    statements = t_env.create_statement_set()
    for p in sql.pipelines(registry):
        statements.add_insert_sql(sql.redis_insert(p))
    statements.add_insert_sql("INSERT INTO demand_signals_sink " + sql.demand_signals_sql(tiers))
    statements.execute()


def main() -> None:
    env = StreamExecutionEnvironment.get_execution_environment()
    env.set_parallelism(int(os.getenv("FLINK_PARALLELISM", "2")))
    t_env = StreamTableEnvironment.create(
        env, environment_settings=EnvironmentSettings.in_streaming_mode()
    )
    configure(t_env)
    build_job(t_env)


if __name__ == "__main__":
    main()
