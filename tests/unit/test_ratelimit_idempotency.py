import pytest

from src.ingestion.idempotency import InMemoryIdempotencyStore
from src.ingestion.ratelimit import InMemoryTokenBucket


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


async def test_token_bucket_allows_burst_then_limits_then_refills():
    clock = Clock()
    rl = InMemoryTokenBucket(clock=clock)
    assert all([(await rl.check("u", 3, 60.0)).allowed for _ in range(3)])
    d = await rl.check("u", 3, 60.0)
    assert not d.allowed and d.retry_after == pytest.approx(20.0, abs=0.01)  # 3 tokens/60s
    clock.t += 20
    assert (await rl.check("u", 3, 60.0)).allowed


async def test_token_bucket_isolates_keys():
    rl = InMemoryTokenBucket(clock=Clock())
    assert (await rl.check("a", 1, 60)).allowed
    assert not (await rl.check("a", 1, 60)).allowed
    assert (await rl.check("b", 1, 60)).allowed


async def test_token_bucket_never_exceeds_capacity_after_idle():
    clock = Clock()
    rl = InMemoryTokenBucket(clock=clock)
    await rl.check("u", 2, 1.0)
    clock.t += 10_000
    assert (await rl.check("u", 2, 1.0)).allowed and (await rl.check("u", 2, 1.0)).allowed
    assert not (await rl.check("u", 2, 1.0)).allowed


async def test_idempotency_claim_confirm_release_and_expiry():
    clock = Clock()
    s = InMemoryIdempotencyStore(ttl_seconds=100, clock=clock)
    assert await s.claim("t", "k1")
    assert not await s.claim("t", "k1")  # in-flight duplicate
    await s.release("t", "k1")
    assert await s.claim("t", "k1")  # released after failure -> retry allowed
    await s.confirm("t", "k1")
    clock.t += 99
    assert not await s.claim("t", "k1")  # still remembered
    clock.t += 2
    assert await s.claim("t", "k1")  # expired


async def test_pending_claim_expires_if_process_dies():
    clock = Clock()
    s = InMemoryIdempotencyStore(clock=clock)
    assert await s.claim("t", "k")
    clock.t += InMemoryIdempotencyStore.PENDING_TTL + 1
    assert await s.claim("t", "k")


async def test_scopes_do_not_collide():
    s = InMemoryIdempotencyStore()
    assert await s.claim("user-events", "same")
    assert await s.claim("supply-events", "same")
