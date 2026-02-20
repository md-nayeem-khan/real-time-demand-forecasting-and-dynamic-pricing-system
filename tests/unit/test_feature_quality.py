import fakeredis
import numpy as np
import pytest

from src.common import metrics
from src.features.quality.drift import PSI_ALERT, build_reference, psi
from src.features.quality.monitor import FeatureQualityMonitor
from src.features.registry import get_registry
from src.features.store import OnlineFeatureStore


class Clock:
    def __init__(self):
        self.t = 2_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def env():
    clock = Clock()
    reg = get_registry()
    store = OnlineFeatureStore(fakeredis.FakeRedis(decode_responses=True), reg, clock=clock)
    keys = [("sg-central", "standard_ride"), ("kl-central", "standard_ride")]
    mon = FeatureQualityMonitor(
        store, reg, keys, clock=clock, groups=["supply_realtime", "demand_1m"]
    )
    return clock, store, mon


def write_ok(store, region, drivers=40):
    store.write(
        region,
        "standard_ride",
        "supply_realtime",
        {"available_drivers": drivers, "busy_drivers": 10, "utilization_ratio": 0.2},
    )
    store.write(
        region,
        "standard_ride",
        "demand_1m",
        {"booking_count_1min": 50, "search_count_1min": 300, "cancel_count_1min": 3},
    )


def lag(region, group):
    return metrics.FEATURE_LAG.labels(region, "standard_ride", group)._value.get()


def test_fresh_features_are_ok(env):
    clock, store, mon = env
    write_ok(store, "sg-central")
    write_ok(store, "kl-central")
    clock.t += 5
    r = mon.run_cycle()
    assert not r.stale and not r.missing
    assert lag("sg-central", "supply_realtime") == pytest.approx(5.0)


def test_feature_older_than_60s_is_flagged_stale_with_lag_per_region(env):
    clock, store, mon = env
    write_ok(store, "sg-central")
    clock.t += 30
    write_ok(store, "kl-central")  # kl refreshed, sg not
    clock.t += 35  # sg is now 65s old; supply group limit is 60s
    r = mon.run_cycle()
    stale = {(g.region_id, g.group) for g in r.stale}
    assert ("sg-central", "supply_realtime") in stale
    assert ("kl-central", "supply_realtime") not in stale
    assert lag("sg-central", "supply_realtime") == pytest.approx(65.0)
    assert (
        metrics.FEATURE_STALE.labels("sg-central", "standard_ride", "supply_realtime")._value.get()
        == 1
    )
    assert (
        metrics.FEATURE_STALE.labels("kl-central", "standard_ride", "supply_realtime")._value.get()
        == 0
    )


def test_group_specific_threshold_demand_1m_tolerates_90s(env):
    clock, store, mon = env
    write_ok(store, "sg-central")
    write_ok(store, "kl-central")
    clock.t += 90
    r = mon.run_cycle()
    stale = {(g.region_id, g.group) for g in r.stale}
    assert ("sg-central", "demand_1m") not in stale  # limit 120s
    assert (
        "sg-central",
        "supply_realtime",
    ) in stale  # limit 60s (and TTL 60s -> expired => missing)


def test_expired_rows_report_missing_and_whole_region_gauge(env):
    clock, store, mon = env
    write_ok(store, "sg-central")
    clock.t += 1  # fakeredis TTL runs on real time; emulate expiry explicitly:
    store.r.flushall()
    r = mon.run_cycle()
    assert {g.status for g in r.groups} == {"missing"}
    assert metrics.FEATURE_MISSING.labels("sg-central", "standard_ride")._value.get() == 1


def test_null_and_range_outliers_measured(env):
    clock, store, mon = env
    write_ok(store, "sg-central")
    store.write(
        "kl-central",
        "standard_ride",
        "supply_realtime",
        {"available_drivers": 50, "busy_drivers": 5, "utilization_ratio": 7.5},
    )  # ratio must be <= 1
    store.write(
        "kl-central", "standard_ride", "demand_1m", {"booking_count_1min": 1}
    )  # others null
    r = mon.run_cycle()
    assert r.outlier_rates["utilization_ratio"] == pytest.approx(0.5)
    assert r.null_rates["search_count_1min"] == pytest.approx(0.5)
    assert r.null_rates["available_drivers"] == 0


def test_psi_detects_distribution_shift_but_not_resampling():
    rng = np.random.default_rng(0)
    ref = build_reference(rng.normal(100, 10, 5000))
    assert psi(ref, rng.normal(100, 10, 2000)) < 0.1
    assert psi(ref, rng.normal(130, 10, 2000)) > PSI_ALERT


def test_drift_metric_published_when_reference_available(env):
    clock, store, mon = env
    rng = np.random.default_rng(1)
    mon.reference = {"available_drivers": build_reference(rng.normal(40, 5, 3000))}
    report = None
    for _ in range(120):  # 2 regions x 120 cycles >= 200 samples
        write_ok(store, "sg-central", drivers=int(rng.normal(90, 5)))  # drifted: mean 90 vs 40
        write_ok(store, "kl-central", drivers=int(rng.normal(90, 5)))
        report = mon.run_cycle()
    assert report.psi["available_drivers"] > PSI_ALERT
    assert "available_drivers" in report.drifted


def test_redis_outage_does_not_crash_the_monitor(env):
    clock, store, mon = env

    class Boom:
        def pipeline(self, *a, **k):
            raise ConnectionError("down")

    mon.store.r = Boom()
    r = mon.run_cycle()
    assert r.groups == []
    assert metrics.FEATURE_CHECK_RUNS.labels("redis_error")._value.get() >= 1
