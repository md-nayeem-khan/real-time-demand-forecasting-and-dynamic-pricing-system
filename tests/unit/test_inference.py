"""ML inference service (issue #11): routing, rollout lifecycle, engine, batching, caching.

Models here are fake ONNX sessions (deterministic arithmetic), so the tests exercise the service
logic in milliseconds; tests/unit/test_model_store.py covers real ONNX loading.
"""

import asyncio
import random
import time

import numpy as np
import pytest

from src.common import metrics
from src.common.ttl_cache import SingleFlight, TTLCache
from src.inference.batcher import MicroBatcher
from src.inference.engine import InferenceEngine, InferenceTimeout, PredictInput, interval
from src.inference.model_store import LoadedModel, Manifest
from src.inference.rollout import (
    ABArm,
    MemoryRolloutStore,
    ModelABTest,
    RolloutController,
    RolloutPolicy,
    RolloutState,
    bucket,
)

FEATURES = ["a", "b"]
HORIZONS = [1, 5]


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeSession:
    """forecast[h] = scale * (a + b) * h; optional delay / failure."""

    def __init__(self, scale=1.0, delay=0.0, fail=False):
        self.scale, self.delay, self.fail = scale, delay, fail
        self.calls = 0
        self.rows = 0

    def run(self, outputs, feeds):
        X = next(iter(feeds.values()))
        self.calls += 1
        self.rows += len(X)
        if self.delay:
            time.sleep(self.delay)
        if self.fail:
            raise RuntimeError("model exploded")
        base = np.nan_to_num(X[:, 0]) + np.nan_to_num(X[:, 1])
        return [np.stack([self.scale * base * h for h in HORIZONS], axis=1).astype(np.float32)]


def make_model(version, tmp_path, **kw) -> LoadedModel:
    m = Manifest(version, FEATURES, HORIZONS, "sha", {1: 0.05, 5: 0.06})
    d = tmp_path / version
    d.mkdir(exist_ok=True)
    return LoadedModel(m, FakeSession(**kw), d)


class FakeRepo:
    def __init__(self, models):
        self.models = {m.version: m for m in models}
        self.pinned = set()

    def is_loaded(self, v):
        return v in self.models

    def get(self, v):
        return self.models[v]

    def pin(self, versions):
        self.pinned = set(versions)

    def loaded(self):
        return list(self.models.values())


def controller(clock=None, **policy) -> RolloutController:
    p = RolloutPolicy(
        min_stage_seconds=60,
        min_requests_per_stage=20,
        min_requests_for_judgement=10,
        min_divergence_samples=5,
        **policy,
    )
    ctl = RolloutController(MemoryRolloutStore(), p, clock=clock or Clock())
    ctl.set_champion("v1")
    return ctl


# ------------------------------------------------------------------------------------ routing
def test_routing_is_stable_and_splits_close_to_the_canary_percent():
    ctl = controller()
    ctl.start_canary("v2")
    keys = [f"region-{i}:standard_ride" for i in range(6000)]
    first = [ctl.route(k)[0] for k in keys]
    assert first == [ctl.route(k)[0] for k in keys]  # same key -> same model, every time
    share = first.count("v2") / len(keys)
    assert 0.035 < share < 0.065  # stage 1 = 5%
    assert ctl.route("anything", pinned="v9") == ("v9", "pinned")


def test_each_canary_samples_a_different_slice_of_keys():
    keys = [f"k{i}" for i in range(2000)]
    a = {k for k in keys if bucket(k, "canary:v2") < 500}
    b = {k for k in keys if bucket(k, "canary:v3") < 500}
    assert len(a & b) < 0.3 * len(a)  # salted by version: not the same unlucky regions each time


def test_no_champion_is_an_explicit_error():
    ctl = RolloutController(MemoryRolloutStore())
    with pytest.raises(LookupError):
        ctl.route("k")


def test_ab_arms_split_by_percent_and_validate():
    ctl = controller()
    ctl.set_ab_test(
        ModelABTest("m-ab-1", [ABArm("control", "v1", 70), ABArm("treatment", "v2", 30)]), "t", "me"
    )
    variants = [ctl.route(f"user-{i}")[1] for i in range(4000)]
    assert 0.26 < variants.count("ab:m-ab-1:treatment") / 4000 < 0.34
    with pytest.raises(ValueError):
        ModelABTest("bad", [ABArm("a", "v1", 60), ABArm("b", "v2", 30)])
    with pytest.raises(ValueError):
        ModelABTest("bad", [ABArm("a", "v1", 100)])
    raw = ctl.state.to_json()
    assert RolloutState.from_json(raw).ab_test.arms[1].version == "v2"  # survives the store


# ------------------------------------------------------------------------------------ lifecycle
def feed(ctl, version, n, ok=True, latency=0.005):
    for _ in range(n):
        ctl.record(version, ok, latency)


def test_healthy_canary_walks_5_25_100_then_promotes():
    clock = Clock()
    ctl = controller(clock)
    ctl.start_canary("v2", "weekly retrain", "alice")
    seen = []
    for _ in range(4):
        feed(ctl, "v1", 50)
        feed(ctl, "v2", 30)
        assert ctl.tick().action == "none"  # healthy but the stage is too young
        clock.t += 61
        d = ctl.tick()
        seen.append((d.action, ctl.state.canary_percent))
    assert seen == [("advance", 25.0), ("advance", 100.0), ("promote", 0.0), ("none", 0.0)]
    st = ctl.state
    assert (st.champion, st.previous, st.canary, st.stage) == ("v2", "v1", None, "promoted")
    assert [h["action"] for h in st.history][-4:] == ["start", "advance", "advance", "promote"]
    assert st.history[1]["actor"] == "alice"


def test_canary_errors_roll_back_immediately_but_not_on_a_handful_of_requests():
    ctl = controller()
    ctl.start_canary("v2")
    feed(ctl, "v2", 5, ok=False)
    assert ctl.tick().action == "none"  # 5 failures < min_requests_for_judgement
    feed(ctl, "v2", 10, ok=True)
    d = ctl.tick()  # 5/15 = 33% errors
    assert d.action == "rollback" and "error rate" in d.reason
    assert ctl.state.canary is None and ctl.state.stage == "rolled_back"
    assert ctl.route("any")[0] == "v1"


def test_canary_latency_is_judged_against_the_champion():
    ctl = controller(max_p99_latency_ms=50, max_latency_ratio=1.5)
    ctl.start_canary("v2")
    feed(ctl, "v1", 50, latency=0.040)  # champion P99 40 ms -> limit max(50, 60) = 60 ms
    feed(ctl, "v2", 50, latency=0.055)
    assert ctl.tick().action == "none"
    feed(ctl, "v2", 50, latency=0.090)
    d = ctl.tick()
    assert d.action == "rollback" and "P99" in d.reason


def test_canary_whose_forecasts_diverge_is_rolled_back():
    ctl = controller(max_divergence=0.2)
    ctl.start_canary("v2")
    for _ in range(5):
        ctl.record_divergence("v2", 0.5)
    d = ctl.tick()
    assert d.action == "rollback" and "diverge" in d.reason


def test_rollback_champion_restores_the_previous_version():
    ctl = controller()
    ctl.set_champion("v2", "hotfix", "bob")
    assert (ctl.state.champion, ctl.state.previous) == ("v2", "v1")
    ctl.rollback_champion("v2 is bad", "bob")
    assert (ctl.state.champion, ctl.state.previous) == ("v1", "v2")
    with pytest.raises(ValueError):
        RolloutController(MemoryRolloutStore()).rollback_champion("x", "y")
    with pytest.raises(ValueError):
        ctl.start_canary("v1")  # already champion


def test_pods_share_state_through_compare_and_set():
    store = MemoryRolloutStore()
    a = RolloutController(store, RolloutPolicy(min_stage_seconds=1))
    a.set_champion("v1")
    b = RolloutController(store, RolloutPolicy(min_stage_seconds=1))
    a.start_canary("v2")
    assert b.state.canary is None  # b has not refreshed yet ...
    assert b.rollback("pod b saw errors")  # ... but its write is based on the STORED state
    assert store.load().revision == 3 and store.load().canary is None
    assert [h["action"] for h in store.load().history] == ["set_champion", "start", "rollback"]
    a.refresh()
    assert a.state.stage == "rolled_back"
    stale = RolloutState.from_json(store.load().to_json())
    assert not store.save(stale, expected_revision=1)  # CAS rejects a stale writer


def test_transition_hook_failure_never_undoes_a_rollback():
    def boom(state, action):
        raise RuntimeError("postgres down")

    ctl = RolloutController(MemoryRolloutStore(), on_transition=boom)
    assert ctl.set_champion("v1")
    assert ctl.state.champion == "v1"


def test_traffic_gauge_reflects_the_split():
    ctl = controller()
    ctl.start_canary("v2")
    assert metrics.ROLLOUT_TRAFFIC.labels("v2", "canary")._value.get() == 5.0
    assert metrics.ROLLOUT_TRAFFIC.labels("v1", "champion")._value.get() == 95.0


# ------------------------------------------------------------------------------------ engine
@pytest.fixture
def engine(tmp_path):
    ctl = controller()
    repo = FakeRepo([make_model("v1", tmp_path), make_model("v2", tmp_path, scale=2.0)])
    eng = InferenceEngine(repo, ctl, timeout=0.5, rng=random.Random(0))
    return eng, ctl, repo  # each test closes its engine


async def test_predict_returns_every_horizon_with_an_interval(engine):
    eng, ctl, _ = engine
    out = await eng.predict(PredictInput("sg", "ride", {"a": 30, "b": 10, "junk": 1}))
    assert out.model_version == "v1" and out.variant == "champion" and not out.cached
    assert [f.horizon_minutes for f in out.forecasts] == HORIZONS
    assert [f.demand for f in out.forecasts] == [40.0, 200.0]
    for f in out.forecasts:
        assert f.lower <= f.demand <= f.upper and 0 <= f.confidence <= 1
    assert out.horizon(4).horizon_minutes == 5
    assert ctl.stats("v1").summary()["requests"] == 1
    await eng.close()


async def test_identical_feature_vectors_hit_the_cache_unless_bypassed(engine):
    eng, _, repo = engine
    req = PredictInput("sg", "ride", {"a": 1, "b": 2})
    await eng.predict(req)
    again = await eng.predict(req)
    assert again.cached and repo.models["v1"].session.calls == 1
    await eng.predict(PredictInput("sg", "ride", {"a": 1, "b": 2}, bypass_cache=True))
    assert repo.models["v1"].session.calls == 2
    await eng.close()


async def test_missing_and_junk_features_become_nan_not_errors(engine):
    eng, _, _ = engine
    out = await eng.predict(PredictInput("sg", "ride", {"a": None, "b": "not-a-number"}))
    assert out.forecasts[0].demand == 0.0  # NaN -> the fake model's nan_to_num
    await eng.close()


async def test_slow_model_fails_fast_with_a_timeout(tmp_path):
    ctl = controller()
    slow = make_model("v1", tmp_path, delay=0.2)
    eng = InferenceEngine(FakeRepo([slow]), ctl, timeout=0.05, offload=True)
    before = metrics.INFERENCE_REQUESTS.labels("v1", "champion", "timeout")._value.get()
    t0 = time.perf_counter()
    with pytest.raises(InferenceTimeout):
        await eng.predict(PredictInput("sg", "ride", {"a": 1, "b": 1}))
    assert time.perf_counter() - t0 < 0.15  # the caller is released at the deadline
    assert metrics.INFERENCE_REQUESTS.labels("v1", "champion", "timeout")._value.get() == before + 1
    assert ctl.stats("v1").summary()["error_rate"] == 1.0  # counts against a canary's health
    with pytest.raises(InferenceTimeout):  # a caller deadline below the server's is honoured
        await eng.predict(PredictInput("sg", "ride", {"a": 2, "b": 1}), timeout=0.0)
    await eng.close()


async def test_model_errors_are_counted_and_raised(tmp_path):
    ctl = controller()
    eng = InferenceEngine(FakeRepo([make_model("v1", tmp_path, fail=True)]), ctl, timeout=0.5)
    with pytest.raises(RuntimeError, match="exploded"):
        await eng.predict(PredictInput("sg", "ride", {"a": 1, "b": 1}))
    assert ctl.stats("v1").summary()["error_rate"] == 1.0
    await eng.close()


async def test_concurrent_requests_are_micro_batched(engine):
    eng, _, repo = engine
    reqs = [PredictInput("sg", "ride", {"a": i, "b": 0}, bypass_cache=True) for i in range(64)]
    outs = await eng.predict_many(reqs)
    assert all(not isinstance(o, BaseException) for o in outs)
    assert [o.forecasts[0].demand for o in outs] == [float(i) for i in range(64)]  # order kept
    s = repo.models["v1"].session
    assert s.rows == 64 and s.calls <= 4  # 64 rows in <= 4 model calls (max_batch 32)
    await eng.close()


async def test_canary_gets_its_share_and_champion_traffic_is_shadow_scored(engine):
    eng, ctl, repo = engine
    eng.shadow_sample_rate = 1.0
    ctl.start_canary("v2")
    outs = [
        await eng.predict(PredictInput("r", "p", {"a": 1, "b": 1}, routing_key=f"k{i}"))
        for i in range(400)
    ]
    variants = [o.variant for o in outs]
    assert 0 < variants.count("canary") < 60  # ~5% of 400
    await asyncio.sleep(0.05)  # shadow tasks run off the response path
    div = ctl.stats("v2").summary()
    assert div["divergence_samples"] > 0
    assert div["divergence"] == pytest.approx(1.0)  # v2 forecasts 2x the champion
    await eng.close()


async def test_pinned_version_and_warm_up(engine):
    eng, ctl, repo = engine
    ctl.start_canary("v2")
    assert await eng.warm() == ["v1", "v2"]
    assert repo.pinned == {"v1", "v2"}
    out = await eng.predict(PredictInput("r", "p", {"a": 1, "b": 1}, model_version="v2"))
    assert (out.model_version, out.variant) == ("v2", "pinned")
    await eng.close()


def test_interval_widens_with_model_error_and_handles_zero():
    lo, hi, conf = interval(100.0, 0.05)
    lo2, hi2, conf2 = interval(100.0, 0.30)
    assert lo2 < lo < 100 < hi < hi2 and conf2 < conf
    assert interval(0.0, 0.1) == (0.0, 0.0, 1.0)
    assert interval(-3.0, None)[0] == 0.0


# ------------------------------------------------------------------------------------ batcher
async def test_batcher_failure_reaches_every_caller_and_stop_releases_the_queue():
    def boom(X):
        raise ValueError("bad batch")

    b = MicroBatcher(boom, max_batch=8, max_wait=0.01)
    results = await asyncio.gather(
        *(b.submit(np.zeros(2, np.float32)) for _ in range(5)), return_exceptions=True
    )
    assert all(isinstance(r, ValueError) for r in results)
    await b.stop()

    blocked = MicroBatcher(lambda X: X, max_batch=1, max_wait=0, max_queue=1)
    queued = asyncio.get_running_loop().create_future()
    blocked._queue.put_nowait(type("Item", (), {"future": queued}))  # queue full, loop not started
    with pytest.raises(RuntimeError, match="queue full"):  # back-pressure, not unbounded queueing
        await blocked.submit(np.zeros(2, np.float32))
    await blocked.stop()
    with pytest.raises(RuntimeError, match="batcher stopped"):  # queued callers are released
        queued.result()
    with pytest.raises(ValueError):
        MicroBatcher(lambda X: X, max_batch=0)


# ------------------------------------------------------------------------------------ cache
def test_ttl_cache_expires_and_evicts_least_recently_used():
    clock = Clock(0)
    c = TTLCache(2, ttl_seconds=10, clock=clock)
    c.set("a", 1)
    c.set("b", 2)
    assert c.get("a") == 1  # a is now most recently used
    c.set("c", 3)
    assert c.get("b") is None and c.get("a") == 1 and c.get("c") == 3
    clock.t = 11
    assert c.get("a") is None and len(c) == 1
    c.set("x1", 1)
    c.set("y1", 1)
    assert c.delete_where(lambda k: k.endswith("1")) == 2
    with pytest.raises(ValueError):
        TTLCache(0, 1)


def test_ttl_jitter_spreads_expiry():
    c = TTLCache(100, 100, jitter=0.2, clock=lambda: 0.0, rng=random.Random(1))
    for i in range(50):
        c.set(i, i)
    expiries = {round(c._data[i][0]) for i in range(50)}
    assert len(expiries) > 10 and min(expiries) >= 80 and max(expiries) <= 120


async def test_single_flight_collapses_concurrent_misses_and_does_not_cache_failures():
    sf = SingleFlight()
    calls = 0

    async def compute():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        return 42

    results = await asyncio.gather(*(sf.do("k", compute) for _ in range(20)))
    assert calls == 1 and [v for v, _ in results] == [42] * 20
    assert sum(shared for _, shared in results) == 19

    async def fail():
        raise ConnectionError("down")

    with pytest.raises(ConnectionError):
        await sf.do("k", fail)
    assert len(sf) == 0
    assert (await sf.do("k", compute))[0] == 42  # the failure was not remembered
