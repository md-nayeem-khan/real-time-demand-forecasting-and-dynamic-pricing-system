import pytest

from scripts.seed_dev_data import BASE_PRICE_BY_TIER, build_rows


def test_seed_rows_cover_every_region_with_a_rule():
    rows = build_rows()
    ids = {r["region_id"] for r in rows["regions"]}
    assert len(ids) >= 6
    assert {r["region_id"] for r in rows["pricing_rules"]} == ids


def test_seed_rows_respect_db_check_constraints():
    rows = build_rows()
    for r in rows["regions"]:
        assert r["tier"] in BASE_PRICE_BY_TIER
        assert 10 <= r["forecast_refresh_seconds"] <= 3600
        assert -90 <= r["latitude"] <= 90 and -180 <= r["longitude"] <= 180
        assert len(r["country_code"]) == 2
    assert all(rule["base_price"] > 0 for rule in rows["pricing_rules"])


def test_bad_region_id_rejected_before_touching_the_db():
    bad = [{"region_id": "Bad Region!", "name": "x", "country_code": "SG", "timezone": "UTC",
            "latitude": 0, "longitude": 0, "tier": "low"}]  # fmt: skip
    with pytest.raises(ValueError):
        build_rows(bad)
