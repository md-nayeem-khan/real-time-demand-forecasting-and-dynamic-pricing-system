"""Resilience patterns and policy (issue #20): circuit breaker, retry, fallback chains, the
per-dependency policy file, and that the documented degradation policy is what the code does."""

from __future__ import annotations

import asyncio
import random
from pathlib import Path

import pytest

from src.resilience import (
    AllTiersFailed,
    BreakerConfig,
    CircuitBreaker,
    CircuitOpenError,
    Guards,
    RetryExhausted,
    RetryPolicy,
    State,
    Tier,
    load_policies,
    retry_async,
    retry_sync,
    run_chain,
)
from src.resilience.policies import load_degradation

ROOT = Path(__file__).resolve().parents[2]


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def breaker(clock=None, **kw):
    cfg = BreakerConfig(
        **{"window_size": 10, "min_calls": 4, "open_seconds": 5, "half_open_max_calls": 2, **kw}
    )
    return CircuitBreaker("dep", cfg, clock=clock or Clock())


async def ok():
    return "ok"


async def boom():
    raise ConnectionError("down")


# ------------------------------------------------------------------------------------ breaker
async def test_opens_on_failure_rate_not_before_min_calls():
    b = breaker()
    for _ in range(3):
        with pytest.raises(ConnectionError):
            await b.call(boom)
    assert b.state is State.CLOSED  # 3 < min_calls
    with pytest.raises(ConnectionError):
        await b.call(boom)
    assert b.state is State.OPEN


async def test_rate_below_threshold_stays_closed():
    b = breaker()
    for i in range(10):
        with pytest.raises(ConnectionError) if i % 3 == 1 else _null():
            await b.call(boom if i % 3 == 1 else ok)
    assert b.state is State.CLOSED and b.failure_rate() == pytest.approx(0.3)


class _null:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


async def test_open_fails_fast_then_half_open_probes_close_it():
    clock = Clock()
    b = breaker(clock)
    b.force_open()
    calls = []

    async def counted():
        calls.append(1)
        return "ok"

    with pytest.raises(CircuitOpenError) as exc:
        await b.call(counted)
    assert not calls and exc.value.retry_after == pytest.approx(5)
    clock.t = 5.0
    assert b.state is State.HALF_OPEN
    assert await b.call(counted) == "ok" and await b.call(counted) == "ok"
    assert b.state is State.CLOSED


async def test_half_open_failure_reopens_and_restarts_the_timer():
    clock = Clock()
    b = breaker(clock)
    b.force_open()
    clock.t = 5.0
    with pytest.raises(ConnectionError):
        await b.call(boom)
    assert b.state is State.OPEN
    clock.t = 9.0
    assert b.state is State.OPEN  # timer restarted at t=5
    clock.t = 10.0
    assert b.state is State.HALF_OPEN


async def test_half_open_limits_concurrent_probes():
    clock = Clock()
    b = breaker(clock, half_open_max_calls=1)
    b.force_open()
    clock.t = 5.0
    gate = asyncio.Event()

    async def slow():
        await gate.wait()
        return "ok"

    probe = asyncio.create_task(b.call(slow))
    await asyncio.sleep(0)
    with pytest.raises(CircuitOpenError):
        await b.call(ok)  # second caller rejected while the probe is in flight
    gate.set()
    assert await probe == "ok" and b.state is State.CLOSED


async def test_slow_calls_count_as_failures():
    b = CircuitBreaker("dep", BreakerConfig(window_size=4, min_calls=4, slow_call_seconds=0.01))

    async def slow():
        await asyncio.sleep(0.03)
        return "late"

    for _ in range(4):
        assert await b.call(slow) == "late"  # the caller still gets its answer ...
    assert b.state is State.OPEN  # ... but the dependency is marked unhealthy


async def test_client_errors_can_be_excluded():
    b = CircuitBreaker(
        "dep",
        BreakerConfig(window_size=4, min_calls=4),
        is_failure=lambda e: not isinstance(e, KeyError),
    )

    async def bad_request():
        raise KeyError("not found")

    for _ in range(6):
        with pytest.raises(KeyError):
            await b.call(bad_request)
    assert b.state is State.CLOSED


def test_sync_calls_and_config_validation():
    b = breaker()
    assert b.call_sync(lambda: 3) == 3
    with pytest.raises(ValueError):
        BreakerConfig(min_calls=30, window_size=20)
    with pytest.raises(ValueError):
        BreakerConfig(failure_rate_threshold=0)


# ------------------------------------------------------------------------------------ retry
async def test_retries_transient_errors_with_bounded_backoff():
    sleeps, attempts = [], []

    async def flaky():
        attempts.append(1)
        if len(attempts) < 3:
            raise TimeoutError()
        return "ok"

    async def fake_sleep(d):
        sleeps.append(d)

    p = RetryPolicy(max_attempts=3, base_delay=0.01, max_delay=0.05)
    assert await retry_async(flaky, p, sleep=fake_sleep, rng=random.Random(1)) == "ok"
    assert len(sleeps) == 2 and all(0 <= s <= 0.05 for s in sleeps)


async def test_never_retries_bugs_or_open_circuits():
    attempts = []

    async def bug():
        attempts.append(1)
        raise ValueError("bug")

    with pytest.raises(ValueError):
        await retry_async(bug, RetryPolicy(max_attempts=5, base_delay=0))
    assert len(attempts) == 1

    async def open_circuit():
        attempts.append(1)
        raise CircuitOpenError("x", 1.0)

    with pytest.raises(CircuitOpenError):
        await retry_async(open_circuit, RetryPolicy(max_attempts=5, base_delay=0))
    assert len(attempts) == 2


async def test_exhaustion_and_deadline():
    with pytest.raises(RetryExhausted) as exc:
        await retry_async(boom, RetryPolicy(max_attempts=3, base_delay=0, max_delay=0))
    assert exc.value.attempts == 3 and isinstance(exc.value.last, ConnectionError)
    clock = Clock()

    async def advancing_sleep(d):
        clock.t += d

    attempts = []

    async def failing():
        attempts.append(1)
        clock.t += 0.01
        raise ConnectionError()

    p = RetryPolicy(
        max_attempts=10, base_delay=0.01, max_delay=0.01, jitter="none", deadline_seconds=0.05
    )
    with pytest.raises(RetryExhausted):
        await retry_async(failing, p, sleep=advancing_sleep, clock=clock)
    assert len(attempts) < 10 and clock.t < 0.06  # the deadline, not max_attempts, stopped it


@pytest.mark.parametrize("jitter", ["full", "equal", "decorrelated", "none"])
def test_backoff_never_exceeds_max_delay(jitter):
    p = RetryPolicy(base_delay=0.01, max_delay=0.2, jitter=jitter)
    rng, prev = random.Random(7), 0.01
    for attempt in range(20):
        prev = p.backoff(attempt, prev, rng)
        assert 0 <= prev <= 0.2


def test_retry_sync():
    n = []

    def flaky():
        n.append(1)
        if len(n) == 1:
            raise ConnectionError()
        return 5

    assert retry_sync(flaky, RetryPolicy(max_attempts=2, base_delay=0), sleep=lambda d: None) == 5


# ------------------------------------------------------------------------------------ fallback
async def test_chain_falls_through_misses_and_errors_and_reports_the_tier():
    async def miss():
        return None

    res = await run_chain("t", [Tier("a", boom, degraded=False), Tier("b", miss), Tier("c", ok)])
    assert res.value == "ok" and res.tier == "c" and res.degraded
    assert res.errors["a"].startswith("ConnectionError") and res.errors["b"] == "miss"
    primary = await run_chain("t", [Tier("a", ok, degraded=False)])
    assert not primary.degraded


async def test_chain_tier_timeout_and_exhaustion():
    async def hang():
        await asyncio.sleep(10)

    res = await run_chain("t", [Tier("slow", hang, timeout=0.01), Tier("fast", ok)])
    assert res.tier == "fast" and "TimeoutError" in res.errors["slow"]
    with pytest.raises(AllTiersFailed) as exc:
        await run_chain("t", [Tier("a", boom), Tier("b", boom)])
    assert set(exc.value.errors) == {"a", "b"}


# ------------------------------------------------------------------------------------ policies
def test_policy_file_budgets():
    pol = load_policies()
    for dep in ("forecast_store", "feature_store", "cache"):
        assert pol[dep].timeout <= 0.010, f"{dep}: request-path reads must fit the 50 ms P99 budget"
        if pol[dep].retry is not None:
            assert pol[dep].retry.deadline_seconds <= 0.020
    assert pol["cache"].retry is None and pol["audit_log"].retry is None
    assert set(pol) >= {
        "forecast_store",
        "feature_store",
        "ml_inference",
        "database",
        "cache",
        "audit_log",
        "clickhouse",
    }


async def test_guard_counts_timeouts_and_fails_fast_once_open():
    guards = Guards(load_policies())
    g = guards["forecast_store"]
    calls = []

    async def hang():
        calls.append(1)
        await asyncio.sleep(1)

    for _ in range(12):
        with pytest.raises((TimeoutError, RetryExhausted, CircuitOpenError)):
            await g.call(hang)
    assert g.breaker.state is State.OPEN
    before = len(calls)
    with pytest.raises(CircuitOpenError):
        await g.call(hang)
    assert len(calls) == before  # no call reached the dependency
    with pytest.raises(KeyError):
        guards["not-a-dependency"]


def test_degradation_policy_matches_the_engine():
    from src.pricing import engine as eng
    from tests.unit.pricing_fixtures import make_engine

    deg = load_degradation()
    engine, _, _ = make_engine()
    tiers = [t.name for t in engine._forecast_tiers("sg-central", "standard_ride", 5, 0.0, None)]
    assert deg["forecast_store"]["ladder"] == tiers
    assert deg["forecast_store"]["last_known_good_max_age_seconds"] == eng.LKG_MAX_AGE_S
    assert (ROOT / deg["database"]["fallback_rules"]).exists()
    assert deg["all_tiers_exhausted"]["response"] == {"status": 503, "code": "PRICING_UNAVAILABLE"}
    for dep in ("forecast_store", "feature_store", "database"):
        assert deg[dep]["response"] == {"status": 200, "degraded": True}
    assert (ROOT / "docs/resilience.md").exists()
