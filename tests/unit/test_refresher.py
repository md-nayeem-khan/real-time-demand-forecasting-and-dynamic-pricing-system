"""Forecast refresher (issue #11): features -> model -> forecast store, off the request path."""

import fakeredis
import pytest
from fakeredis import aioredis as fake_aioredis

from src.features.regions import RegionMeta
from src.features.registry import get_registry
from src.features.store import OnlineFeatureStore
from src.forecast.store import ForecastStore, hour_of_week
from src.inference.engine import InferenceEngine
from src.inference.model_store import LoadedModel, Manifest
from src.inference.refresher import ForecastRefresher, RefreshTarget
from tests.unit.test_inference import Clock, FakeRepo, controller

HOT = RegionMeta("sg-central", 1.29, 103.85, "Asia/Singapore", "hot")
COLD = RegionMeta("dhk-gulshan", 23.79, 90.41, "Asia/Dhaka", "standard")
P = "standard_ride"


class DemandSession:
    """forecast[h] = bookings + h (so the test can see which inputs reached the model)."""

    def __init__(self, fail=False):
        self.fail = fail

    def run(self, outputs, feeds):
        import numpy as np

        if self.fail:
            raise RuntimeError("model down")
        X = next(iter(feeds.values()))
        return [np.stack([X[:, 0] + h for h in (1, 5, 15)], axis=1)]


@pytest.fixture
def env(tmp_path):
    clock = Clock(1_800_000_000.0)
    fs = OnlineFeatureStore(fakeredis.FakeRedis(decode_responses=True), get_registry(), clock=clock)
    store = ForecastStore(fake_aioredis.FakeRedis(decode_responses=True))
    manifest = Manifest("v1", ["booking_count_1min", "available_drivers"], [1, 5, 15], "x")
    model = LoadedModel(manifest, DemandSession(), tmp_path)
    engine = InferenceEngine(FakeRepo([model]), controller(clock), timeout=1.0)
    targets = [RefreshTarget(HOT, P, 60), RefreshTarget(COLD, P, 300)]
    ref = ForecastRefresher(engine, fs, store, targets, clock=clock, explain=False)
    return clock, fs, store, ref, model


def write_features(fs, region, bookings=50, end_ms=1_800_000_000_000):
    fs.write(region, P, "demand_1m", {"booking_count_1min": bookings}, window_end_ms=end_ms)
    fs.write(region, P, "supply_realtime", {"available_drivers": 40, "busy_drivers": 10})
    fs.write(region, P, "historical", {"rolling_avg_7d": 45.0, "same_hour_last_week": 44.0})


async def test_refresh_writes_every_horizon_with_baseline_and_as_of(env):
    clock, fs, store, ref, _ = env
    write_features(fs, HOT.region_id)
    assert await ref.refresh_one(ref.targets[0]) == "ok"
    recs = await store.get_many(HOT.region_id, P, [1, 5, 15])
    assert [(r.horizon_minutes, r.demand) for r in recs] == [(1, 51.0), (5, 55.0), (15, 65.0)]
    r5 = recs[1]
    assert r5.baseline == 45.0 and r5.demand_score == pytest.approx(55 / 45)
    assert r5.model_version == "v1" and r5.variant == "champion"
    assert r5.as_of_ms == 1_800_000_000_000
    assert r5.target_minute() == 1_800_000_000_000 // 60_000 - 1 + 5
    assert len(await store.last_known_good(HOT.region_id, P)) == 3
    how = hour_of_week(clock.t, 8.0)  # Asia/Singapore
    assert await store.historical(HOT.region_id, P, how) == 44.0


async def test_missing_realtime_features_skip_the_cycle_and_keep_the_old_forecast(env):
    _, fs, store, ref, _ = env
    write_features(fs, HOT.region_id, bookings=50)
    await ref.refresh_one(ref.targets[0])
    fs.r.delete(get_registry().key(HOT.region_id, P, "supply_realtime"))
    assert await ref.refresh_one(ref.targets[0]) == "missing_features"
    assert await ref.refresh_one(ref.targets[0]) == "missing_features"
    assert ref.consecutive_misses[(HOT.region_id, P)] == 2
    assert (await store.get(HOT.region_id, P, 5)).demand == 55.0  # never deleted, TTL decides


async def test_refresh_cadence_follows_the_region_tier(env):
    clock, fs, _, ref, _ = env
    write_features(fs, HOT.region_id)
    write_features(fs, COLD.region_id)
    assert await ref.run_cycle() == {"ok": 2}
    clock.t += 61
    assert [t.meta.region_id for t in ref.due(clock.t)] == [HOT.region_id]
    clock.t += 240
    assert len(ref.due(clock.t)) == 2


async def test_a_failing_model_is_contained_per_region(env):
    _, fs, store, ref, model = env
    model.session.fail = True
    write_features(fs, HOT.region_id)
    write_features(fs, COLD.region_id)
    assert await ref.run_cycle() == {"error": 2}  # logged and counted, nothing raised
    assert await store.get(HOT.region_id, P, 5) is None
