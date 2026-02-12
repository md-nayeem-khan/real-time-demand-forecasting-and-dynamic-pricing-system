"""Seed local reference data: regions, products and baseline pricing rules.

    python -m scripts.seed_dev_data            # idempotent (INSERT ... ON CONFLICT)

Regions come from config/regions.yaml (the same file the synthetic traffic generator and the
quality monitor use), so every component agrees on the region list. Production regions are
managed through the admin API / migrations, never this script.
"""

from __future__ import annotations

import re
from datetime import date

from src.features.regions import load_region_rows

SEED_ACTOR = "seed_dev_data"
SEED_EFFECTIVE = date(2025, 1, 1)  # fixed => re-running never creates a second rule row
BASE_PRICE_BY_TIER = {"hot": 8.50, "standard": 6.00, "low": 3.50}
PRODUCTS = [{"product_type": "standard_ride", "name": "Standard Ride"}]
_REGION_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{1,62}$")  # mirrors ck_regions_id_format


def build_rows(region_rows: list[dict] | None = None) -> dict[str, list[dict]]:
    regions = region_rows if region_rows is not None else load_region_rows()
    out: dict[str, list[dict]] = {"regions": [], "products": list(PRODUCTS), "pricing_rules": []}
    for r in regions:
        if not _REGION_ID.match(r["region_id"]):
            raise ValueError(f"invalid region_id {r['region_id']!r}")
        out["regions"].append(
            {
                "region_id": r["region_id"],
                "name": r["name"],
                "country_code": r["country_code"],
                "timezone": r["timezone"],
                "latitude": r["latitude"],
                "longitude": r["longitude"],
                "tier": r["tier"],
                "forecast_refresh_seconds": int(r.get("refresh", 300)),
            }
        )
        for p in PRODUCTS:
            out["pricing_rules"].append(
                {
                    "region_id": r["region_id"],
                    "product_type": p["product_type"],
                    "base_price": BASE_PRICE_BY_TIER[r["tier"]],
                    "effective_date": SEED_EFFECTIVE,
                    "created_by": SEED_ACTOR,
                }
            )
    return out


_UPSERTS = {
    "regions": (
        "INSERT INTO regions (region_id,name,country_code,timezone,latitude,longitude,tier,"
        "forecast_refresh_seconds) VALUES (:region_id,:name,:country_code,:timezone,:latitude,"
        ":longitude,:tier,:forecast_refresh_seconds) ON CONFLICT (region_id) DO UPDATE SET "
        "name=EXCLUDED.name, tier=EXCLUDED.tier, "
        "forecast_refresh_seconds=EXCLUDED.forecast_refresh_seconds"
    ),
    "products": (
        "INSERT INTO products (product_type,name) VALUES (:product_type,:name) "
        "ON CONFLICT (product_type) DO UPDATE SET name=EXCLUDED.name"
    ),
    "pricing_rules": (
        "INSERT INTO pricing_rules (region_id,product_type,base_price,effective_date,created_by) "
        "VALUES (:region_id,:product_type,:base_price,:effective_date,:created_by) "
        "ON CONFLICT ON CONSTRAINT uq_rules_region_product_effective DO NOTHING"
    ),
}


def main() -> int:
    import sqlalchemy as sa

    from src.common.config import get_settings

    rows = build_rows()
    engine = sa.create_engine(get_settings().database_admin_url)
    with engine.begin() as conn:  # one transaction: all or nothing
        for table in ("regions", "products", "pricing_rules"):  # FK order
            conn.execute(sa.text(_UPSERTS[table]), rows[table])
            print(f"{table}: {len(rows[table])} upserted")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
