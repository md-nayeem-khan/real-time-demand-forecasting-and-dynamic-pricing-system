"""Model performance monitor (issue #12): online accuracy join, drift, retrain triggering."""

import json

import fakeredis
import httpx
import numpy as np
import pytest
from fakeredis import aioredis as fake_aioredis

from src.common import metrics
from src.features.quality.drift import build_reference, psi
from src.features.regions import RegionMeta
from src.features.registry import get_registry
from src.features.store import OnlineFeatureStore
from src.forecast.store import ForecastRecord, ForecastStore
from src.monitoring.model_monitor import (
    ModelMonitor,
    MonitorConfig,
    OnlineAccuracy,
    ReferenceCache,
    RollingHistogram,
)
from src.monitoring.reference import ALL_REGIONS, build_prediction_reference, save
from src.monitoring.retrain import COOLDOWN_KEY, RetrainRequest, RetrainTrigger

REGION, PRODUCT = "sg-central", "standard_ride"
META = RegionMeta(REGION, 1.29, 103.85, "Asia/Singapore", "hot")
T0_MIN = 30_000_000  # an arbitrary epoch minute


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class DirSource:
    def __init__(self, root):
        self.root = root

    def fetch(self, version):
        d = self.root / version
        if not d.exists():
            raise FileNotFoundError(version)
        return d


def make_version(root, version="v1", pred_center=100.0, val_mape=None):
    d = root / version
    d.mkdir(parents=True)
    rng = np.random.default_rng(0)
    save(
        {ALL_REGIONS: build_reference(rng.normal(pred_center, 10, 2000))},
        d / "prediction_reference.json",
    )
    save(
        {
            "booking_count_1min": build_reference(rng.normal(100, 10, 2000)),
            # a calendar input whose reference no live value can match: it must be ignored
            "hour_of_day": build_reference(rng.normal(1000, 1, 2000)),
        },
        d / "feature_reference.json",
    )
    (d / "manifest.json").write_text(
        json.dumps({"version": version, "val_mape": val_mape or {"1": 0.05, "5": 0.06}})
    )


@pytest.fixture
def env(tmp_path):
    for g in (
        metrics.MODEL_ONLINE_MAPE,
        metrics.MODEL_ONLINE_SAMPLES,
        metrics.MODEL_MAPE,
        metrics.PREDICTION_DRIFT,
        metrics.FEATURE_DRIFT_SHARE,
    ):
        g.clear()  # the registry is process-global: start every test from a clean slate
    clock = Clock()
    fs = OnlineFeatureStore(fakeredis.FakeRedis(decode_responses=True), get_registry(), clock=clock)
    r = fake_aioredis.FakeRedis(decode_responses=True)
    store = ForecastStore(r)
    make_version(tmp_path)
    trigger = RetrainTrigger(r, None, cooldown_seconds=3600, clock=clock)
    cfg = MonitorConfig(
        min_samples=3,
        min_pooled_samples=3,
        min_prediction_samples=5,
        min_feature_samples=5,
        drift_window_seconds=7200,  # 2 h of 1-minute steps instead of a day
        drift_bucket_seconds=60,
        sustain_cycles=2,
    )
    mon = ModelMonitor(
        fs,
        store,
        [META],
        [PRODUCT],
        ReferenceCache(DirSource(tmp_path)),
        trigger,
        cfg,
        [1, 5],
        clock,
    )
    return clock, fs, store, mon, trigger


async def minute(env, m, actual, pred, version="v1", variant="champion", cycles=1):
    """Minute ``m`` just closed with ``actual`` bookings; the refresher forecasts ``pred``."""
    clock, fs, store, mon, _ = env
    end_ms = (m + 1) * 60_000
    clock.t = end_ms / 1000 + 5
    fs.write(REGION, PRODUCT, "demand_1m", {"booking_count_1min": actual}, window_end_ms=end_ms)
    recs = [
        ForecastRecord(
            REGION,
            PRODUCT,
            h,
            pred,
            pred * 0.9,
            pred * 1.1,
            0.9,
            100.0,
            version,
            variant,
            int(clock.t * 1000),
            end_ms,
        )
        for h in (1, 5)
    ]
    await store.write(recs)
    reports = [await mon.run_cycle() for _ in range(cycles)]
    return reports[-1]


def gauge(g, *labels):
    return g.labels(*labels)._value.get()


async def test_forecast_joins_the_actual_of_the_minute_it_predicts(env):
    await minute(env, T0_MIN, actual=100, pred=110)  # forecasts minute T0+1 (h1) and T0+5 (h5)
    r = await minute(env, T0_MIN + 1, actual=100, pred=110)
    assert r.actuals_joined == 1  # h1 made one minute ago
    for k in range(2, 6):
        r = await minute(env, T0_MIN + k, actual=100, pred=110)
    _, _, _, mon, _ = env
    errs = mon.accuracy.errors
    assert len(errs[("v1", REGION, 1)]) == 5
    assert len(errs[("v1", REGION, 5)]) == 1  # only T0+5 has closed for h5
    assert all(abs(e - 0.10) < 1e-9 for _, e in errs[("v1", REGION, 1)])
    assert r.mape[("v1", REGION, 1)] == pytest.approx(0.10)
    assert gauge(metrics.MODEL_ONLINE_MAPE, "v1", REGION, "1") == pytest.approx(0.10)
    assert gauge(metrics.MODEL_ONLINE_MAPE, "v1", ALL_REGIONS, "1") == pytest.approx(0.10)
    assert gauge(metrics.MODEL_MAPE, "v1", "1") == pytest.approx(0.10)


async def test_repeated_cycles_within_a_minute_do_not_double_count(env):
    await minute(env, T0_MIN, actual=100, pred=100)
    r = await minute(env, T0_MIN + 1, actual=50, pred=100, cycles=3)
    assert r.actuals_joined == 0  # 2nd and 3rd cycles saw the same closed window
    _, _, _, mon, _ = env
    assert len(mon.accuracy.errors[("v1", REGION, 1)]) == 1
    assert mon.feature_hists[("v1", "booking_count_1min")].n == 2  # one sample per closed minute
    assert mon.prediction_hists[("v1", ALL_REGIONS)].n == 2  # one per refresher write


def test_near_zero_actuals_are_excluded_and_old_entries_expire():
    acc = OnlineAccuracy([1], window_minutes=10, grace_minutes=2)
    rec = ForecastRecord(
        REGION, PRODUCT, 1, 5.0, 4, 6, 0.9, None, "v1", "champion", 0, 60_000 * 101
    )
    acc.add_forecast(rec)  # targets minute 101
    assert acc.add_actual(REGION, PRODUCT, 101, 0.0) == 0  # 0 bookings: APE undefined
    assert acc.errors == {}
    acc.add_forecast(
        ForecastRecord(REGION, PRODUCT, 1, 5.0, 4, 6, 0.9, None, "v1", "champion", 0, 60_000 * 102)
    )
    acc.expire(now_minute=110)  # actual for minute 102 never arrived (outage)
    assert acc.pending == {}
    acc.errors[("v1", REGION, 1)].append((100, 0.5))
    acc.expire(now_minute=111)
    assert acc.errors == {}  # older than the 10-minute window


async def test_forecast_without_as_of_is_not_tracked(env):
    _, _, _, mon, _ = env
    mon.accuracy.add_forecast(
        ForecastRecord(REGION, PRODUCT, 1, 5.0, 4, 6, 0.9, None, "v1", "champion", 0)
    )
    assert mon.accuracy.pending == {}


async def test_prediction_and_feature_drift(env):
    _, _, _, mon, _ = env
    mon.cfg = MonitorConfig(
        min_samples=3,
        min_prediction_samples=100,
        min_feature_samples=100,
        drift_window_seconds=7200,
        drift_bucket_seconds=60,
        sustain_cycles=10**6,
    )
    rng = np.random.default_rng(1)
    for k in range(150):  # predictions & inputs drawn from the training distribution
        a, p = rng.normal(100, 10, 2)
        r = await minute(env, T0_MIN + k, actual=round(a), pred=float(p))
        if k == 60:  # half the window observed: too early to judge, nothing published
            assert r.prediction_psi == {} and r.feature_drift_share == {}
    # Below the alert band (sampling noise alone gives PSI ~0.1 at n=120).
    assert r.prediction_psi[("v1", ALL_REGIONS)] < 0.25
    assert r.feature_drift_share["v1"] == 0.0  # hour_of_day's absurd reference is exempt
    assert ("v1", "hour_of_day") not in mon.feature_hists
    for k in range(150, 300):  # demand tripled: forecasts and inputs both leave the reference
        r = await minute(env, T0_MIN + k, actual=300, pred=300.0)
    assert r.prediction_psi[("v1", ALL_REGIONS)] > 0.25
    assert r.feature_drift_share["v1"] == 1.0
    assert r.drifted_features["v1"] == ["booking_count_1min"]
    assert gauge(metrics.PREDICTION_DRIFT, "v1", REGION) > 0.25


async def test_sustained_accuracy_breach_requests_retraining_once(env):
    _, _, _, mon, trigger = env
    outcomes = []
    for k in range(12):  # forecasts 2x the actual: 100% MAPE
        r = await minute(env, T0_MIN + k, actual=100, pred=200)
        outcomes.append(r.retrain)
    assert "accuracy" in r.breaches
    limit = r.breaches["accuracy"]["horizons"][1]["limit"]
    assert limit == pytest.approx(0.15)  # max(target 15%, 1.5 x validation 5%)
    assert outcomes.count("dry_run") == 1  # first sustained breach
    assert "cooldown" in outcomes  # re-raised every sustain_cycles, suppressed by the cooldown
    assert [s.reason for s in trigger.sent] == ["accuracy"]
    assert trigger.sent[0].model_version == "v1"


async def test_canary_degradation_never_triggers_retraining(env):
    for k in range(12):
        r = await minute(env, T0_MIN + k, actual=100, pred=200, version="v2", variant="canary")
        assert r.retrain is None
    assert r.champion is None
    assert r.pooled_mape[("v2", 1)] == pytest.approx(1.0)  # still measured and published


async def test_gauges_of_a_retired_version_are_removed(env):
    for k in range(6):
        await minute(env, T0_MIN + k, actual=100, pred=110)
    assert ("v1", REGION, "1") in {
        s.labels and tuple(s.labels.values()) for s in _samples("ml_model_online_mape")
    }
    _, _, _, mon, _ = env
    mon.accuracy.errors.clear()
    mon.clock.t += 3 * 3600  # the drift windows empty out as well
    await mon.run_cycle()
    assert mon.prediction_hists == {} and mon.feature_hists == {}
    assert not [
        s for s in _samples("ml_model_online_mape") if s.labels.get("model_version") == "v1"
    ]


def _samples(name):
    return [s for fam in metrics.REGISTRY.collect() if fam.name == name for s in fam.samples]


def test_reference_cache_tolerates_a_version_without_references(tmp_path):
    (tmp_path / "v9").mkdir()
    (tmp_path / "v9" / "manifest.json").write_text("{}")
    ref = ReferenceCache(DirSource(tmp_path)).get("v9")
    assert ref.predictions == {} and ref.features == {} and ref.val_mape == {}
    assert ReferenceCache(DirSource(tmp_path)).get("nope").predictions == {}


def test_prediction_reference_uses_the_recent_tail_per_region():
    import pandas as pd

    n = 1000
    df = pd.DataFrame(
        {
            "ts": pd.date_range("2026-01-01", periods=n, freq="min").tolist() * 2,
            "region_id": ["a"] * n + ["b"] * n,
            "x": np.r_[np.arange(n), np.arange(n) + 10_000].astype(float),
        }
    )
    ref = build_prediction_reference(
        df, lambda X: np.repeat(X, 2, axis=1), ["x"], [1, 5], tail_frac=0.3
    )
    assert set(ref) == {ALL_REGIONS, "a", "b"}
    assert ref["a"].n == 300 and ref["a"].edges[0] >= 700  # only the last 30% of region a
    assert ref["b"].edges[0] >= 10_700


# ------------------------------------------------------------------------- retrain trigger
async def test_webhook_receives_repository_dispatch_payload():
    seen = []

    def handler(request):
        seen.append((request.headers.get("authorization"), json.loads(request.content)))
        return httpx.Response(204)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    r = fake_aioredis.FakeRedis(decode_responses=True)
    t = RetrainTrigger(
        r, "https://example.invalid/dispatches", "tok", cooldown_seconds=3600, http=http
    )
    assert await t.fire(RetrainRequest("feature_drift", "v1", {"share": 0.4})) == "sent"
    auth, body = seen[0]
    assert auth == "Bearer tok"
    assert body["event_type"] == "retrain"
    assert body["client_payload"]["reason"] == "feature_drift"
    assert await r.ttl(COOLDOWN_KEY) > 3500
    assert await t.fire(RetrainRequest("accuracy", "v1")) == "cooldown"
    assert len(seen) == 1


async def test_failed_webhook_releases_the_cooldown():
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(500)))
    r = fake_aioredis.FakeRedis(decode_responses=True)
    t = RetrainTrigger(r, "https://example.invalid/hook", cooldown_seconds=3600, http=http)
    before = metrics.RETRAIN_TRIGGERS.labels("accuracy", "failed")._value.get()
    assert await t.fire(RetrainRequest("accuracy", "v1")) == "failed"
    assert await r.get(COOLDOWN_KEY) is None  # next cycle may retry
    assert metrics.RETRAIN_TRIGGERS.labels("accuracy", "failed")._value.get() == before + 1


async def test_two_replicas_share_one_cooldown():
    r = fake_aioredis.FakeRedis(decode_responses=True)
    a = RetrainTrigger(r, None, cooldown_seconds=60)
    b = RetrainTrigger(r, None, cooldown_seconds=60)
    assert await a.fire(RetrainRequest("accuracy", "v1")) == "dry_run"
    assert await b.fire(RetrainRequest("accuracy", "v1")) == "cooldown"


def test_rolling_histogram_keeps_only_the_window():
    ref = build_reference(np.arange(100.0))
    h = RollingHistogram(ref, window_seconds=600, bucket_seconds=60)
    for s in range(0, 1200, 30):  # 20 minutes, 2 samples per minute
        h.add(float(s % 100), s)
    h.prune(1200)
    assert h.n == 20  # the last 10 one-minute buckets
    assert h.coverage(1200) == 1.0
    assert RollingHistogram(ref, 600, 60).coverage(1200) == 0.0
    assert h.psi() == pytest.approx(psi(ref, [float(s % 100) for s in range(600, 1200, 30)]))
