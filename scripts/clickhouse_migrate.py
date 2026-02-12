"""Apply db/clickhouse/migrations/*.sql in order, once each.

Applied versions are recorded in ``schema_migrations`` together with a checksum
so an edited, already-applied migration is detected instead of silently ignored.
Statements are separated by a semicolon at end of line; keep ';' out of comments.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import clickhouse_connect

from src.common.config import get_settings

MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "db" / "clickhouse" / "migrations"


def split_statements(sql: str) -> list[str]:
    no_comments = re.sub(r"--[^\n]*", "", sql)
    return [s.strip() for s in re.split(r";\s*(?:\n|$)", no_comments) if s.strip()]


def run(client=None, migrations_dir: Path = MIGRATIONS_DIR) -> list[str]:
    s = get_settings()
    if client is None:
        admin = clickhouse_connect.get_client(
            host=s.clickhouse_host,
            port=s.clickhouse_port,
            username=s.clickhouse_user,
            password=s.clickhouse_password,
        )
        admin.command(f"CREATE DATABASE IF NOT EXISTS {s.clickhouse_database}")
        client = clickhouse_connect.get_client(
            host=s.clickhouse_host,
            port=s.clickhouse_port,
            username=s.clickhouse_user,
            password=s.clickhouse_password,
            database=s.clickhouse_database,
        )
    client.command(
        "CREATE TABLE IF NOT EXISTS schema_migrations (version String, checksum String, "
        "applied_at DateTime DEFAULT now()) ENGINE = MergeTree ORDER BY version"
    )
    applied = {
        r[0]: r[1]
        for r in client.query("SELECT version, checksum FROM schema_migrations").result_rows
    }
    done: list[str] = []
    for path in sorted(migrations_dir.glob("*.sql")):
        text = path.read_text(encoding="utf-8")
        checksum = hashlib.sha256(text.encode()).hexdigest()
        if path.stem in applied:
            if applied[path.stem] != checksum:
                raise RuntimeError(
                    f"{path.name} was modified after being applied; add a new migration instead"
                )
            continue
        for stmt in split_statements(text):
            client.command(stmt)
        client.insert(
            "schema_migrations", [[path.stem, checksum]], column_names=["version", "checksum"]
        )
        done.append(path.stem)
        print(f"clickhouse: applied {path.stem}")
    return done


if __name__ == "__main__":
    run()
