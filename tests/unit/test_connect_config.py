"""Contract between Kafka topics, Avro schemas, connector configs and ClickHouse tables.

The sink maps Avro fields to columns *by name*; a renamed field would otherwise surface as a
FAILED connector task in production. Checked statically here.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CONNECTORS = sorted((ROOT / "deployments/docker/connect").glob("*.json"))
AVRO = {
    "user-events": "user_event",
    "supply-events": "supply_event",
    "external-events": "external_event",
    "pricing-decisions": "pricing_decision",
}


def _clickhouse_columns() -> dict[str, set[str]]:
    tables: dict[str, set[str]] = {}
    for sql in (ROOT / "db/clickhouse/migrations").glob("*.sql"):
        text = re.sub(r"--[^\n]*", "", sql.read_text(encoding="utf-8"))
        for m in re.finditer(r"CREATE TABLE IF NOT EXISTS (\w+)\s*\((.*?)\)\s*ENGINE", text, re.S):
            cols = set()
            for line in m.group(2).splitlines():
                tok = line.strip().split()
                if tok and not tok[0].upper().startswith(("INDEX", "PROJECTION", "CONSTRAINT")):
                    cols.add(tok[0])
            tables[m.group(1)] = cols
        # later migrations evolve tables with ALTER TABLE ... ADD COLUMN IF NOT EXISTS
        for m in re.finditer(r"ALTER TABLE (\w+) ADD COLUMN IF NOT EXISTS (\w+)", text):
            tables.setdefault(m.group(1), set()).add(m.group(2))
    return tables


def _avro_fields(name: str) -> set[str]:
    schema = json.loads((ROOT / "schemas/avro" / f"{name}.avsc").read_text(encoding="utf-8"))
    return {f["name"] for f in schema["fields"]}


@pytest.mark.parametrize("path", CONNECTORS, ids=lambda p: p.stem)
def test_connector_maps_every_topic_to_a_table_with_matching_columns(path):
    cfg = json.loads(path.read_text(encoding="utf-8"))["config"]
    tables = _clickhouse_columns()
    topics = cfg["topics"].split(",")
    mapping = dict(pair.split("=") for pair in cfg["topic2TableMap"].split(","))
    assert set(mapping) == set(topics), "every subscribed topic needs an explicit table mapping"
    for topic, table in mapping.items():
        assert table in tables, f"{table} missing from db/clickhouse/migrations"
        avro = _avro_fields(AVRO[topic])
        assert avro <= tables[table], f"{topic}: Avro fields not in {table}: {avro - tables[table]}"


@pytest.mark.parametrize("path", CONNECTORS, ids=lambda p: p.stem)
def test_connector_never_inlines_credentials_and_has_a_dlq(path):
    cfg = json.loads(path.read_text(encoding="utf-8"))["config"]
    assert cfg["username"].startswith("${env:") and cfg["password"].startswith("${env:")
    assert cfg["errors.deadletterqueue.topic.name"]
    assert cfg["value.converter"].endswith("AvroConverter")
    assert int(cfg["tasks.max"]) <= 12  # topic partition count: more tasks would sit idle


def test_connector_names_unique_and_match_filenames():
    names = [json.loads(p.read_text(encoding="utf-8"))["name"] for p in CONNECTORS]
    assert len(set(names)) == len(names) == len(CONNECTORS)
    assert names == [p.stem for p in CONNECTORS]


def test_connect_worker_exposes_env_config_provider():
    compose = (ROOT / "deployments/docker/docker-compose.yml").read_text(encoding="utf-8")
    assert "CONNECT_CONFIG_PROVIDERS: env" in compose
    assert "EnvVarConfigProvider" in compose
