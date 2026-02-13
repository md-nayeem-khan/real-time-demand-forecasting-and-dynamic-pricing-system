"""Token-bucket rate limiting: per user and per region.

The Redis implementation runs the refill-and-take step in one Lua script so it is
atomic across pods (no read-modify-write race). The in-memory implementation
mirrors the same algorithm and is used as a pod-local fallback when Redis is
unavailable (degraded, but still bounded) and as a unit-test double.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Protocol

_LUA = """
local capacity = tonumber(ARGV[1])
local rate = tonumber(ARGV[2])      -- tokens per second
local now_ms = tonumber(ARGV[3])
local cost = tonumber(ARGV[4])
local d = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(d[1])
local ts = tonumber(d[2])
if tokens == nil then tokens = capacity; ts = now_ms end
tokens = math.min(capacity, tokens + math.max(0, now_ms - ts) * rate / 1000)
local allowed = 0
local retry_ms = 0
if tokens >= cost then
  tokens = tokens - cost
  allowed = 1
else
  retry_ms = math.ceil((cost - tokens) * 1000 / rate)
end
redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'ts', now_ms)
redis.call('PEXPIRE', KEYS[1], math.ceil(capacity / rate * 1000) + 1000)
return {allowed, retry_ms}
"""


@dataclass(frozen=True)
class Decision:
    allowed: bool
    retry_after: float = 0.0  # seconds


class RateLimiter(Protocol):
    async def check(
        self, key: str, capacity: int, per_seconds: float, cost: int = 1
    ) -> Decision: ...


class RedisTokenBucket:
    def __init__(self, redis, clock=time.time):
        self._script = redis.register_script(_LUA)
        self._clock = clock

    async def check(self, key: str, capacity: int, per_seconds: float, cost: int = 1) -> Decision:
        rate = capacity / per_seconds
        allowed, retry_ms = await self._script(
            keys=[f"rl:{key}"], args=[capacity, rate, int(self._clock() * 1000), cost]
        )
        return Decision(bool(allowed), retry_ms / 1000.0)


class InMemoryTokenBucket:
    def __init__(self, clock=time.monotonic, max_keys: int = 100_000):
        self._clock = clock
        self._buckets: dict[str, tuple[float, float]] = {}
        self._max_keys = max_keys

    async def check(self, key: str, capacity: int, per_seconds: float, cost: int = 1) -> Decision:
        rate = capacity / per_seconds
        now = self._clock()
        tokens, ts = self._buckets.get(key, (float(capacity), now))
        tokens = min(float(capacity), tokens + max(0.0, now - ts) * rate)
        if tokens >= cost:
            self._store(key, tokens - cost, now)
            return Decision(True)
        self._store(key, tokens, now)
        return Decision(False, math.ceil((cost - tokens) / rate * 1000) / 1000)

    def _store(self, key: str, tokens: float, now: float) -> None:
        if len(self._buckets) >= self._max_keys and key not in self._buckets:
            self._buckets.clear()  # crude bound on memory; a flood of keys resets limits, never OOMs
        self._buckets[key] = (tokens, now)
