"""Pricing engine end to end on in-memory dependencies (issues #13, #14, #20)."""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from src.forecast.store import ExplainSummary, ForecastStore
from src.pricing.algorithm import SurgeState
from src.pricing.audit import AuditPublisher, MemoryAuditSink, from_record, to_record
from src.pricing.engine import InvalidRequest, PriceRequest, SupplyView
from src.pricing.explain import explain
from src.pricing.rules import new_override
from src.pricing.state import NeighborIndex, neighbors_from_rows
from tests.unit.pricing_fixtures import (
    PRODUCT,
    FailingRedis,
    StaticFeatures,
    make_engine,
    record,
    rule,
)

pytestmark = pytest.mark.asyncio
NOW = 1_780_000_000.0  # fixed epoch: deterministic damping intervals


async def seed(engine, live=False, **kw):
    """live=True: forecasts computed 'now' (for requests without an explicit time -> cacheable)."""
    await engine.forecasts.write([record(now=time.time() if live else NOW, **kw)])


async def test_fresh_forecast_prices_with_surge_and_damping():
    engine, _, _ = make_engine(features=StaticFeatures(SupplyView(available=30.0)))
    await seed(engine, demand=300.0, baseline=150.0)  # 2x normal, 10 per driver vs target 8
    d = await engine.compute(PriceRequest("sg-central", PRODUCT, at=NOW))
    assert d.forecast_tier == "fresh_forecast" and not d.degraded
    assert d.factors["demand"] > 0.9 and d.factors["supply"] == pytest.approx(0.25)
    assert d.raw_multiplier > 1.8
    assert d.surge_multiplier == pytest.approx(1.3)  # cold start: +0.3 max per interval
    assert "rate_limit_up" in d.constraints_applied
    assert d.price == 10.5 and d.currency == "SGD"  # 8.00 x 1.3 = 10.40 -> 10.50
    assert d.valid_until_ms - d.decided_at_ms == 120_000
    d2 = await engine.compute(PriceRequest("sg-central", PRODUCT, at=NOW + 60))
    assert d2.surge_multiplier == pytest.approx(1.6)


async def test_fallback_ladder_marks_every_step_degraded():
    engine, _, redis = make_engine()
    # 1. last known good: fresh keys gone, LKG (<10 min) present
    await seed(engine, demand=300.0, age_s=0)
    await redis.delete("forecast:sg-central:standard_ride:5")
    d = await engine.compute(PriceRequest("sg-central", PRODUCT, at=NOW))
    assert (
        d.forecast_tier == "last_known_good"
        and d.degraded
        and "forecast_last_known_good" in d.degraded_reasons
    )
    assert d.confidence == pytest.approx(0.64)
    # 2. historical average (LKG too old)
    await redis.delete("forecast_lkg:sg-central:standard_ride")
    how = __import__("src.forecast.store", fromlist=["hour_of_week"]).hour_of_week(NOW, 8.0)
    await ForecastStore(redis).write_historical("sg-central", PRODUCT, how, 150.0)
    d = await engine.compute(PriceRequest("sg-central", PRODUCT, at=NOW + 1))
    assert (
        d.forecast_tier == "historical_average"
        and d.demand_score == 1.0
        and d.factors["demand"] == 0.0
    )
    # 3. static base price
    await redis.flushall()
    d = await engine.compute(PriceRequest("sg-central", PRODUCT, at=NOW + 2))
    assert (
        d.forecast_tier == "static_base_price"
        and d.degraded
        and "static_base_price" in d.constraints_applied
    )
    assert d.surge_multiplier == 1.0 and d.price == 8.0


async def test_forecast_store_down_still_prices():
    engine, _, _ = make_engine(redis=FailingRedis())
    d = await engine.compute(PriceRequest("sg-central", PRODUCT, at=NOW))
    assert d.forecast_tier == "static_base_price" and d.price == 8.0 and d.degraded


async def test_supply_outage_is_neutral_and_degraded():
    engine, _, _ = make_engine(features=StaticFeatures(fail=True))
    await seed(engine, demand=150.0, baseline=150.0)
    d = await engine.compute(PriceRequest("sg-central", PRODUCT, at=NOW))
    assert d.factors["supply"] == 0.0 and "supply_unavailable" in d.degraded_reasons and d.degraded
    stale, _, _ = make_engine(features=StaticFeatures(SupplyView(available=None, stale=True)))
    await seed(stale, demand=150.0, baseline=150.0)
    d = await stale.compute(PriceRequest("sg-central", PRODUCT, at=NOW))
    assert "supply_stale" in d.degraded_reasons


async def test_cache_serves_identical_price_with_new_ids_and_singleflight():
    feats = StaticFeatures()
    engine, _, _ = make_engine(features=feats)
    await seed(engine, live=True, demand=300.0, baseline=150.0)
    results = await asyncio.gather(
        *(engine.compute(PriceRequest("sg-central", PRODUCT)) for _ in range(20))
    )
    assert feats.calls == 1  # 20 concurrent misses -> one computation
    assert len({r.price for r in results}) == 1
    assert len({r.request_id for r in results}) == 20 and len({r.quote_id for r in results}) == 20
    assert sum(not r.cached for r in results) == 1


async def test_override_bypasses_cache_immediately_and_is_explained():
    engine, repo, _ = make_engine()
    await seed(engine, live=True, demand=300.0, baseline=150.0)
    before = await engine.compute(PriceRequest("sg-central", PRODUCT))
    assert before.surge_multiplier > 1.0
    ov = repo.create_override(
        new_override("region", "freeze", "incident", "ops", region_id="sg-central")
    )
    await engine.rules.invalidate()
    after = await engine.compute(PriceRequest("sg-central", PRODUCT))
    assert after.surge_multiplier == 1.0 and after.override_id == ov.id and not after.cached
    assert "override_freeze" in after.constraints_applied
    assert "operator override" in explain(after)


async def test_regulatory_cap_and_pin_override():
    engine, repo, _ = make_engine(rules=[rule("dhk-gulshan", regulatory_cap=1.5, currency="BDT")])
    repo.create_override(
        new_override("region", "pin", "festival", "ops", region_id="dhk-gulshan", multiplier=2.5)
    )
    await engine.rules.refresh()
    d = await engine.compute(PriceRequest("dhk-gulshan", PRODUCT, at=NOW))
    assert d.surge_multiplier == 1.5 and d.constraints_applied[-1] == "regulatory_cap"


async def test_lifting_a_freeze_ramps_instead_of_jumping():
    engine, repo, _ = make_engine()
    await seed(engine, demand=600.0, baseline=150.0)
    ov = repo.create_override(new_override("region", "freeze", "x", "ops", region_id="sg-central"))
    await engine.rules.refresh()
    for i in range(3):
        assert (
            await engine.compute(PriceRequest("sg-central", PRODUCT, at=NOW + 60 * i))
        ).surge_multiplier == 1.0
    repo.revoke_override(ov.id, "ops", "done")
    await engine.rules.refresh()
    d = await engine.compute(PriceRequest("sg-central", PRODUCT, at=NOW + 180))
    assert d.surge_multiplier == pytest.approx(1.3)


async def test_neighbor_parity_limits_gap_to_hot_neighbour():
    rows = [
        {
            "region_id": "sg-central",
            "country_code": "SG",
            "latitude": 1.2897,
            "longitude": 103.8501,
        },
        {"region_id": "sg-east", "country_code": "SG", "latitude": 1.3236, "longitude": 103.9273},
        {"region_id": "dhk-gulshan", "country_code": "BD", "latitude": 23.79, "longitude": 90.41},
    ]
    nb = neighbors_from_rows(rows)
    assert nb == {"sg-central": ["sg-east"], "sg-east": ["sg-central"], "dhk-gulshan": []}
    clock = lambda: NOW  # noqa: E731
    engine, _, redis = make_engine(clock=clock)
    engine.neighbors = NeighborIndex(nb, redis, clock=clock)
    await engine.neighbors.publish("sg-east", PRODUCT, 1.0)
    await engine.forecasts.write([record(demand=900.0, baseline=150.0, now=NOW)])
    m = 0.0
    for i in range(5):
        m = (
            await engine.compute(PriceRequest("sg-central", PRODUCT, at=NOW + 60 * i))
        ).surge_multiplier
    assert m == pytest.approx(1.5)  # neighbour at 1.0 + 0.5 parity gap


async def test_quotes_valid_honoured_and_reconfirm():
    t = [NOW]
    engine, _, redis = make_engine(clock=lambda: t[0])
    await seed(engine, demand=150.0, baseline=150.0)
    q = await engine.compute(PriceRequest("sg-central", PRODUCT, at=NOW))
    assert (await engine.confirm_quote(q.quote_id)).status == "valid"
    t[0] = NOW + 130  # expired (120 s) but still known (kept 150 s); price unchanged
    check = await engine.confirm_quote(q.quote_id)
    assert check.status == "honoured" and check.price == q.price
    await engine.forecasts.write([record(demand=900.0, baseline=150.0, now=t[0])])
    engine.cache.clear()  # demand jumped: drop L1 and L2 so the re-quote is recomputed
    for key in await redis.keys("price:*"):
        await redis.delete(key)
    await engine.surge_state.save("sg-central", PRODUCT, "control", SurgeState(NOW + 60, 2.0, 2.0))
    check = await engine.confirm_quote(q.quote_id)
    assert (
        check.status == "reconfirm" and check.price > q.price * 1.05 and check.decision is not None
    )
    assert (await engine.confirm_quote("nope")).status == "unknown"


async def test_audit_every_response_including_cache_hits_and_explain_roundtrip():
    sink = MemoryAuditSink()
    audit = AuditPublisher(sink)
    engine, _, _ = make_engine(audit=audit)
    await seed(engine)
    await engine.forecasts.write([record(now=time.time())], explain=ExplainSummary(5, 100.0, 300.0, "v1", 0, [
        {"feature": "booking_count_1min", "value": 280, "log_effect": 0.5, "relative_effect": 0.65},
        {"feature": "hour_sin", "value": 0.3, "log_effect": -0.1, "relative_effect": -0.1},
    ]))  # fmt: skip
    a = await engine.compute(PriceRequest("sg-central", PRODUCT, explain=True))
    b = await engine.compute(PriceRequest("sg-central", PRODUCT))
    await audit.flush_once()
    assert [r["request_id"] for r in sink.records] == [a.request_id, b.request_id]
    assert [r["cached"] for r in sink.records] == [False, True]
    assert a.shap[0]["feature"] == "booking_count_1min" and "Top forecast drivers" in a.explanation
    found = await engine.explain(b.request_id)
    assert found.price == b.price and found.explanation
    # an audit record round-trips into the same decision (ClickHouse explain path)
    back = from_record(json.loads(json.dumps(to_record(a))))
    assert (
        back.price == a.price
        and back.constraints_applied == a.constraints_applied
        and back.shap == a.shap
    )


async def test_audit_buffer_drops_oldest_and_retries_after_outage():
    sink = MemoryAuditSink(fail=True)
    audit = AuditPublisher(sink, max_buffer=3, batch_size=10)
    engine, _, _ = make_engine(audit=audit)
    ids = [
        (await engine.compute(PriceRequest("sg-central", PRODUCT, at=NOW + i))).request_id
        for i in range(5)
    ]
    assert audit.dropped == 2 and len(audit.buffer) == 3
    assert await audit.flush_once() == 0  # sink down: nothing lost from the buffer
    sink.fail = False
    assert await audit.flush_once() == 3
    assert [r["request_id"] for r in sink.records] == ids[2:]


async def test_validation_errors():
    engine, _, _ = make_engine()
    with pytest.raises(InvalidRequest):
        await engine.compute(PriceRequest("atlantis", PRODUCT))
    with pytest.raises(InvalidRequest):
        await engine.compute(PriceRequest("sg-central", "helicopter"))
    with pytest.raises(InvalidRequest):
        await engine.compute(PriceRequest("sg-central", PRODUCT, horizon_minutes=7))


async def test_fairness_same_context_same_price_regardless_of_subject():
    engine, _, _ = make_engine()
    await seed(engine, live=True, demand=300.0)
    prices = {
        (await engine.compute(PriceRequest("sg-central", PRODUCT, subject_hash=f"user-{i}"))).price
        for i in range(10)
    }
    assert len(prices) == 1  # no experiment running: the subject is never a price input


async def test_redis_outage_falls_back_to_local_state():
    engine, _, _ = make_engine(redis=FailingRedis())
    d = await engine.compute(PriceRequest("sg-central", PRODUCT, at=NOW))
    assert (
        await engine.explain(d.request_id)
    ).request_id == d.request_id  # pod-local decision cache
    assert (await engine.confirm_quote(d.quote_id)).status in ("valid", "honoured")
