"""A/B testing framework (issue #15)."""

from __future__ import annotations

import random
from collections import Counter

import fakeredis.aioredis
import pytest
from scipy import stats as sps

from src.experiments import stats
from src.experiments.assignment import ExperimentAssigner, bucket, choose_variant
from src.experiments.events import ArmTotals, EventCollector
from src.experiments.models import Experiment, MetricsConfig, Variant
from src.experiments.report import build_report, render_markdown
from src.experiments.store import ExperimentError, InMemoryExperimentRepository
from src.pricing.engine import PriceRequest
from src.pricing.rules import VersionConflict
from src.pricing.state import Quote
from tests.unit.pricing_fixtures import PRODUCT, make_engine, record

NOW = 1_780_000_000.0


def exp(eid="steeper-curve", regions=("sg-central",), traffic=100.0, **kw) -> Experiment:
    return Experiment(
        experiment_id=eid,
        name="Steeper sigmoid",
        variants=(Variant("control", 50), Variant("steep", 50, {"k": 6.0})),
        created_by="alice",
        region_ids=regions,
        traffic_pct=traffic,
        **{"salt": "s1", **kw},
    )


# ------------------------------------------------------------------------------------ config
def test_experiment_validation():
    with pytest.raises(ValueError, match="sum to 100"):
        Experiment("abc", "x", (Variant("control", 50), Variant("b", 40)), "a")
    with pytest.raises(ValueError, match="control"):
        Experiment("abc", "x", (Variant("a", 50), Variant("b", 50)), "a")
    with pytest.raises(ValueError, match="unknown algorithm"):
        Experiment(
            "abc", "x", (Variant("control", 50), Variant("b", 50, {"max_multiplier": 9})), "a"
        )
    with pytest.raises(ValueError, match="control variant"):
        Experiment("abc", "x", (Variant("control", 50, {"k": 2}), Variant("b", 50)), "a")
    with pytest.raises(ValueError):
        MetricsConfig(primary="happiness")
    e = exp()
    assert Experiment.from_dict(e.to_dict()) == e


# ------------------------------------------------------------------------------------ assignment
def test_assignment_is_deterministic_balanced_and_salted():
    e = exp()
    arms = [choose_variant(e, f"user-{i}") for i in range(20_000)]
    assert arms == [choose_variant(e, f"user-{i}") for i in range(20_000)]
    share = Counter(arms)["steep"] / len(arms)
    assert 0.48 < share < 0.52
    other = exp(eid="other-test")
    same = sum(
        choose_variant(e, f"user-{i}") == choose_variant(other, f"user-{i}") for i in range(20_000)
    )
    assert 0.47 < same / 20_000 < 0.53  # independent across experiments
    assert 0 <= bucket("u", "s", "e", "variant") < 10_000


def test_raising_traffic_only_adds_users():
    small, big = exp(traffic=10.0), exp(traffic=50.0)
    users = [f"u{i}" for i in range(10_000)]
    small_arms = {u: choose_variant(small, u) for u in users}
    big_arms = {u: choose_variant(big, u) for u in users}
    enrolled_small = [u for u in users if small_arms[u] is not None]
    assert 0.08 < len(enrolled_small) / len(users) < 0.12
    assert all(big_arms[u] == small_arms[u] for u in enrolled_small)  # nobody switched arm


def test_assigner_respects_segment_status_and_window():
    a = ExperimentAssigner()
    a.load([exp(status="running", start_at=NOW, end_at=NOW + 3600)])
    assert a.assign("sg-central", PRODUCT, "u1", NOW + 10) is not None
    assert a.assign("sg-east", PRODUCT, "u1", NOW + 10) is None  # not in segment
    assert a.assign("sg-central", PRODUCT, "u1", NOW + 7200) is None  # ended
    a.load([exp(status="paused")])
    assert a.assign("sg-central", PRODUCT, "u1", NOW) is None


# ------------------------------------------------------------------------------------ store
def test_lifecycle_overlap_and_draft_only_edits():
    repo = InMemoryExperimentRepository(clock=lambda: NOW)
    e = repo.create(exp(salt=""), "alice")
    assert e.status == "draft" and e.salt  # a random salt is generated
    repo.update(e.experiment_id, {"traffic_pct": 20.0}, "alice")
    running = repo.transition(e.experiment_id, "running", "alice")
    assert running.start_at == NOW
    with pytest.raises(ExperimentError):
        repo.update(e.experiment_id, {"traffic_pct": 50.0}, "alice")
    repo.create(exp(eid="overlapping"), "bob")
    with pytest.raises(VersionConflict):
        repo.transition("overlapping", "running", "bob")
    repo.create(exp(eid="elsewhere", regions=("sg-east",)), "bob")
    repo.transition("elsewhere", "running", "bob")  # disjoint segment: fine
    with pytest.raises(ExperimentError):
        repo.transition(e.experiment_id, "draft", "alice")
    done = repo.transition(e.experiment_id, "completed", "alice")
    assert done.end_at == pytest.approx(NOW, abs=0.01) and done.end_at > done.start_at
    with pytest.raises(ExperimentError):
        repo.transition(e.experiment_id, "running", "alice")


# ------------------------------------------------------------------------------------ events
async def test_events_aggregate_dedupe_and_flush():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    col = EventCollector(redis)
    q = Quote(
        "q-1234567", "r1", "sg-central", PRODUCT, 12.5, "SGD", 1.25, 0, 0, "steeper-curve", "steep"
    )

    class D:
        experiment_id, variant = "steeper-curve", "steep"

    for _ in range(3):
        col.exposure(D)
    assert await col.record("impression", q)
    assert await col.record("click", q)
    assert await col.record("conversion", q)
    assert not await col.record("conversion", q)  # duplicate
    assert await col.record("conversion", Quote(**{**q.__dict__, "quote_id": "q-2"}), revenue=20.0)
    t = (await col.totals("steeper-curve", ["steep"]))["steep"]
    assert (t.exposures, t.impressions, t.clicks, t.conversions) == (3, 1, 1, 2)
    assert t.revenue_sum == pytest.approx(32.5) and t.revenue_sq == pytest.approx(12.5**2 + 400)
    with pytest.raises(ValueError):
        await col.record("exposure", q)


async def test_engine_prices_arms_differently_but_within_rule_bounds():
    repo = InMemoryExperimentRepository(clock=lambda: NOW)
    repo.create(exp(), "alice")
    repo.transition("steeper-curve", "running", "alice")
    assigner = ExperimentAssigner(repo)
    assigner.refresh()
    col = EventCollector()
    engine, _, _ = make_engine(experiments=assigner, exposures=col)
    await engine.forecasts.write([record(demand=180.0, baseline=150.0, now=NOW)])
    by_arm: dict[str, set] = {}
    for i in range(40):
        d = await engine.compute(PriceRequest("sg-central", PRODUCT, subject_hash=f"u{i}", at=NOW))
        by_arm.setdefault(d.variant, set()).add(d.raw_multiplier)
        assert d.experiment_id == "steeper-curve" and 1.0 <= d.surge_multiplier <= 3.0
    assert set(by_arm) == {"control", "steep"}
    assert max(by_arm["steep"]) > max(by_arm["control"])  # k=6 reacts more to 1.2x demand
    plain = await engine.compute(PriceRequest("sg-central", PRODUCT, at=NOW))
    assert (
        plain.experiment_id is None and plain.raw_multiplier in by_arm["control"]
    )  # control == standard
    totals = await col.totals("steeper-curve", ["control", "steep"])
    assert totals["control"].exposures + totals["steep"].exposures == 40


# ------------------------------------------------------------------------------------ stats
def test_two_proportion_matches_reference():
    r = stats.two_proportion(100, 1000, 130, 1000)
    z = (0.13 - 0.10) / ((0.115 * 0.885 * (2 / 1000)) ** 0.5)
    assert r.statistic == pytest.approx(z) and r.p_value == pytest.approx(2 * sps.norm.sf(z))
    assert r.significant and r.ci_low > 0


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_welch_matches_scipy(seed):
    rng = random.Random(seed)
    a = [rng.expovariate(1 / 10) for _ in range(300)]
    b = [rng.expovariate(1 / 11) for _ in range(250)]
    r = stats.welch(len(a), sum(a), sum(x * x for x in a), len(b), sum(b), sum(x * x for x in b))
    ref = sps.ttest_ind(b, a, equal_var=False)
    assert r.statistic == pytest.approx(ref.statistic, rel=1e-9)
    assert r.p_value == pytest.approx(ref.pvalue, rel=1e-6)


def test_t_distribution_helpers():
    for t, df in [(0.3, 2), (2.2, 9), (5.0, 3.5), (1.96, 500)]:
        assert stats.t_sf2(t, df) == pytest.approx(2 * sps.t.sf(t, df), rel=1e-8)
    assert stats.t_ppf(0.975, 12) == pytest.approx(sps.t.ppf(0.975, 12), rel=1e-6)
    assert stats.sample_size_proportion(0.10, 0.02) == pytest.approx(3841, abs=2)


# ------------------------------------------------------------------------------------ report
def _totals(c_conv, t_conv, n=5000, price=10.0):
    return {
        "control": ArmTotals(n, n, n // 2, c_conv, c_conv * price, c_conv * price * price),
        "steep": ArmTotals(n, n, n // 2, t_conv, t_conv * price * 1.1, t_conv * (price * 1.1) ** 2),
    }


def test_report_decisions():
    e = exp(metrics=MetricsConfig(mde=0.03, min_samples_per_variant=1000))
    assert build_report(e, _totals(500, 650))["decision"] == "ship_steep"
    assert build_report(e, _totals(500, 505))["decision"] == "no_significant_difference"
    assert build_report(e, _totals(50, 70, n=500))["decision"] == "insufficient_data"
    harm = MetricsConfig(
        primary="click_through_rate",
        guardrails=("conversion_rate",),
        mde=0.05,
        min_samples_per_variant=100,
    )
    assert build_report(exp(metrics=harm), _totals(700, 500))["decision"] == "stop_steep"
    md = render_markdown(build_report(e, _totals(500, 650)))
    assert "ship_steep" in md and "| steep |" in md and "p = " in md
