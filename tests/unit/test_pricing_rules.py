"""Rule store and in-pod rule cache (issue #13, FR-9)."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import fakeredis.aioredis
import pytest

from src.pricing.models import AlgorithmParams, PricingRule, SeasonalAdjustment
from src.pricing.rules import (
    CONFIG_VERSION_KEY,
    Forbidden,
    InMemoryRuleRepository,
    NotFound,
    RuleCache,
    RuleError,
    VersionConflict,
    default_rule,
    new_override,
)

SG = ZoneInfo("Asia/Singapore")


def r(region="sg-central", eff=date(2025, 1, 1), **kw):
    kw.setdefault("base_price", 8.0)
    return PricingRule(region_id=region, product_type="standard_ride", effective_date=eff, **kw)


# ------------------------------------------------------------------------------------ repository
def test_crud_versioning_history_and_audit():
    repo = InMemoryRuleRepository()
    created = repo.create_rule(r(), "alice", "launch")
    assert created.id == 1 and created.version == 1 and created.created_by == "alice"
    updated = repo.update_rule(1, {"base_price": 9.0, "params": {"k": 4.0}}, 1, "bob", "pricier")
    assert updated.version == 2 and updated.base_price == 9.0 and updated.params.k == 4.0
    assert updated.params.d0 == 1.0  # params merge, not replace
    with pytest.raises(VersionConflict):
        repo.update_rule(1, {"base_price": 10.0}, 1, "carol")  # stale version
    hist = repo.rule_history(1)
    assert [h["version"] for h in hist] == [1, 2] and hist[1]["changed_by"] == "bob"
    repo.delete_rule(1, 2, "bob", "retired")
    with pytest.raises(NotFound):
        repo.get_rule(1)
    assert [a.change_type for a in repo.audit] == ["create", "update", "delete"]
    assert repo.audit[1].before["base_price"] == 8.0 and repo.audit[1].after["base_price"] == 9.0


def test_invalid_changes_rejected():
    repo = InMemoryRuleRepository([r()])
    with pytest.raises(RuleError):
        repo.update_rule(1, {"region_id": "elsewhere"}, 1, "a")
    with pytest.raises(RuleError):
        repo.update_rule(1, {"min_multiplier": 5.0}, 1, "a")  # > max_multiplier
    with pytest.raises(RuleError):
        repo.update_rule(1, {"params": {"nonsense": 1}}, 1, "a")
    with pytest.raises(VersionConflict):
        repo.create_rule(r(), "a")  # same region/product/effective_date


def test_global_override_needs_a_second_person():
    repo = InMemoryRuleRepository()
    ov = repo.create_override(new_override("global", "freeze", "incident 42", "alice"))
    assert ov.status == "pending" and not ov.live(ov.created_at + 1)
    with pytest.raises(Forbidden):
        repo.approve_override(ov.id, "alice")
    approved = repo.approve_override(ov.id, "bob")
    assert approved.status == "active" and approved.approved_by == "bob"
    regional = repo.create_override(
        new_override("region", "pin", "concert", "alice", region_id="sg-central", multiplier=1.5)
    )
    assert regional.status == "active"  # region-scoped: one person is enough
    revoked = repo.revoke_override(regional.id, "alice", "concert over")
    assert revoked.status == "revoked"
    assert {o.id for o in repo.list_overrides()} == {ov.id}


def test_override_ttl_defaults_to_24h_and_is_bounded():
    ov = new_override("region", "freeze", "x", "a", region_id="r", now=1000.0)
    assert ov.expires_at == 1000.0 + 24 * 3600
    with pytest.raises(RuleError):
        new_override("region", "freeze", "x", "a", region_id="r", ttl_seconds=30 * 24 * 3600)
    with pytest.raises(RuleError):
        new_override("region", "pin", "x", "a", region_id="r")  # pin without multiplier


# ------------------------------------------------------------------------------------ cache
async def test_resolve_picks_newest_active_rule_live_override_and_seasonal():
    repo = InMemoryRuleRepository([r(), r(eff=date(2026, 6, 1), max_multiplier=2.0)])
    repo.create_seasonal(
        SeasonalAdjustment("cny", date(2026, 2, 1), date(2026, 2, 3), 1.2, region_id="sg-central"),
        "a",
    )
    repo.create_override(
        new_override("region", "pin", "x", "a", region_id="sg-central", multiplier=1.4)
    )
    specific = repo.create_override(
        new_override(
            "region_product",
            "freeze",
            "y",
            "a",
            region_id="sg-central",
            product_type="standard_ride",
        )
    )
    cache = RuleCache(repo)
    await cache.refresh()
    res = cache.resolve("sg-central", "standard_ride", datetime(2026, 2, 2, 9, tzinfo=SG))
    assert res.rule.effective_date == date(2025, 1, 1)  # June rule not active yet
    assert res.base_price == pytest.approx(9.6) and [a.name for a in res.seasonal] == ["cny"]
    assert res.override.id == specific.id  # most specific override wins
    later = cache.resolve("sg-central", "standard_ride", datetime(2026, 7, 1, tzinfo=SG))
    assert later.rule.max_multiplier == 2.0 and later.base_price == 8.0
    assert not res.degraded


async def test_defaults_file_when_nothing_ever_loaded():
    class Down(InMemoryRuleRepository):
        def list_rules(self, include_deleted=False):
            raise ConnectionError("db down")

    cache = RuleCache(Down())
    assert not await cache.refresh()
    res = cache.resolve("dhk-gulshan", "standard_ride", datetime(2026, 1, 1, tzinfo=SG))
    assert res.degraded and res.rule.regulatory_cap == 1.5 and res.rule.currency == "BDT"
    assert res.rule.params.supply_target_ratio == 8.0  # from the file's default params
    assert default_rule("unknown-region", "standard_ride").base_price == 6.0


async def test_failed_refresh_keeps_last_good_snapshot_until_stale():
    t = [1000.0]
    repo = InMemoryRuleRepository([r(base_price=9.0)])
    cache = RuleCache(repo, clock=lambda: t[0], stale_after_seconds=300)
    await cache.refresh()
    repo.list_rules = lambda include_deleted=False: (_ for _ in ()).throw(ConnectionError("down"))
    t[0] += 100
    assert not await cache.refresh()
    res = cache.resolve("sg-central", "standard_ride", datetime(2026, 1, 1, tzinfo=SG), now=t[0])
    assert res.rule.base_price == 9.0 and not res.degraded
    t[0] += 300
    assert cache.resolve(
        "sg-central", "standard_ride", datetime(2026, 1, 1, tzinfo=SG), now=t[0]
    ).degraded


async def test_shared_version_counter_propagates_changes_within_one_poll():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    repo = InMemoryRuleRepository([r()])
    pod_a, pod_b = RuleCache(repo, redis=redis), RuleCache(repo, redis=redis)
    await pod_a.maybe_refresh()
    await pod_b.maybe_refresh()
    before = pod_b.fingerprint
    repo.create_override(new_override("region", "freeze", "kill", "ops", region_id="sg-central"))
    await pod_a.invalidate()  # admin change on pod A
    assert await redis.get(CONFIG_VERSION_KEY) == "1"
    await pod_b.maybe_refresh()  # pod B's next 1 s poll
    assert pod_b.fingerprint != before and len(pod_b.snapshot.overrides) == 1


async def test_rule_fingerprint_is_stable_without_changes():
    repo = InMemoryRuleRepository([r()])
    a, b = RuleCache(repo), RuleCache(repo)
    await a.refresh()
    await b.refresh()
    assert a.fingerprint == b.fingerprint != "defaults"


def test_seasonal_wraps_year_and_hours():
    nye = SeasonalAdjustment(
        "nye",
        date(2025, 12, 31),
        date(2026, 1, 1),
        1.5,
        recurring_yearly=True,
        start_hour=20,
        end_hour=2,
    )
    assert nye.applies("x", "p", datetime(2030, 12, 31, 23, tzinfo=SG))
    assert nye.applies("x", "p", datetime(2031, 1, 1, 1, tzinfo=SG))
    assert not nye.applies("x", "p", datetime(2030, 12, 31, 12, tzinfo=SG))
    assert not nye.applies("x", "p", datetime(2030, 6, 1, 23, tzinfo=SG))
    weekend = SeasonalAdjustment(
        "wknd", date(2026, 1, 1), date(2026, 12, 31), 1.1, days_of_week=(5, 6)
    )
    assert weekend.applies("x", "p", datetime(2026, 3, 7, tzinfo=SG))  # Saturday
    assert not weekend.applies("x", "p", datetime(2026, 3, 9, tzinfo=SG))


def test_params_roundtrip_through_rule_dict():
    rule = r(
        params=AlgorithmParams(
            curve="exponential",
            weights={"demand": 1.0, "supply": 0.2, "time": 0, "event": 0, "weather": 0},
        )
    )
    back = PricingRule.from_dict(rule.to_dict())
    assert back.params.curve == "exponential" and back.params.weights["demand"] == 1.0
