"""Run all database migrations (PostgreSQL via Alembic, ClickHouse via SQL files).

python scripts/migrate.py                  # both
python scripts/migrate.py --only postgres
python scripts/migrate.py --downgrade -1   # postgres only
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def migrate_postgres(target: str = "head", downgrade: bool = False) -> None:
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "src" / "db" / "migrations"))
    (command.downgrade if downgrade else command.upgrade)(cfg, target)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--only", choices=["postgres", "clickhouse"])
    p.add_argument("--downgrade", metavar="REV", help="postgres only, e.g. -1 or base")
    args = p.parse_args(argv)

    if args.downgrade:
        migrate_postgres(args.downgrade, downgrade=True)
        return 0
    if args.only in (None, "postgres"):
        migrate_postgres()
    if args.only in (None, "clickhouse"):
        from scripts.clickhouse_migrate import run

        run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
