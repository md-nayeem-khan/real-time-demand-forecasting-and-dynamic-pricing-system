"""The Flink job's SQL must emit exactly the features the registry (and Redis readers) expect."""

import re

from src.features.registry import get_registry
from src.streaming.flink import sql

REG = get_registry()


def test_every_flink_group_is_covered_and_columns_match_registry_order():
    pipes = {p.group: p for p in sql.pipelines(REG)}
    flink_groups = {g for g, spec in REG.groups.items() if spec.source == "flink"}
    assert set(pipes) == flink_groups
    for g, p in pipes.items():
        assert p.feature_columns == list(REG.groups[g].features)
        # every feature appears as an output alias in the SELECT
        for f in p.feature_columns:
            assert re.search(rf"AS {f}\b", p.select_sql), f"{g}: no output column {f}"


def test_windows_match_the_issue_spec():
    s = {p.group: p.select_sql for p in sql.pipelines(REG)}
    assert "TUMBLE" in s["demand_1m"] and "INTERVAL '1' MINUTE" in s["demand_1m"]
    assert "TUMBLE" in s["demand_5m"] and "INTERVAL '5' MINUTE" in s["demand_5m"]
    assert "HOP" in s["demand_15m"] and "INTERVAL '15' MINUTE" in s["demand_15m"]  # sliding 15 min
    assert "TUMBLE" in s["supply_realtime"] and "INTERVAL '30' SECOND" in s["supply_realtime"]


def test_window_cadence_matches_registry_emit_interval():
    # supply 30s, demand_1m 60s, demand_5m 300s, demand_15m slides every 60s
    assert REG.groups["supply_realtime"].emit_interval_seconds == 30
    assert REG.groups["demand_1m"].emit_interval_seconds == 60
    assert REG.groups["demand_5m"].emit_interval_seconds == 300
    assert REG.groups["demand_15m"].emit_interval_seconds == 60


def test_redis_insert_passes_group_keys_and_features_to_udf():
    p = next(p for p in sql.pipelines(REG) if p.group == "demand_1m")
    stmt = sql.redis_insert(p)
    assert stmt.startswith(
        "INSERT INTO redis_sink SELECT write_features('demand_1m', region_id, product_type, window_end_ms, "
        "booking_count_1min, search_count_1min, cancel_count_1min)"
    )


def test_source_uses_event_time_watermark_and_confluent_avro():
    ddl = sql.source_ddl(
        "user_events", "user-events", sql.USER_COLS, 30, "g", "b:9092", "http://sr"
    )
    assert "WATERMARK FOR event_time AS event_time - INTERVAL '30' SECOND" in ddl
    assert "'format' = 'avro-confluent'" in ddl and "'topic' = 'user-events'" in ddl


def test_demand_signals_sink_is_exactly_once_and_keyed_by_region():
    ddl = sql.demand_signals_sink_ddl("b:9092", "http://sr")
    assert "'sink.delivery-guarantee' = 'exactly-once'" in ddl
    assert "'key.fields' = 'region_id'" in ddl and "'topic' = 'demand-signals'" in ddl


def test_demand_signals_enriches_with_region_tier_without_join_state():
    q = sql.demand_signals_sql({"sg-central": "hot", "dhk-gulshan": "low"})
    assert "LEFT JOIN" in q and "d.window_start = s.window_start" in q
    assert "WHEN 'sg-central' THEN 'hot'" in q and "ELSE 'standard'" in q
    assert q.count("JOIN") == 1  # tier comes from a CASE projection, not a second join
