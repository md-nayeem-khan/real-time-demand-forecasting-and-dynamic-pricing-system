"""Two-phase idempotency: claim (short TTL) -> produce -> confirm (long TTL).

If the process dies between claim and confirm, the short ``pending`` TTL expires
and the client's retry is accepted -- an event can be delayed but never lost to
a stale key. Failures after claim release the key immediately.
"""

from __future__ import annotations

import time
from typing import Protocol


class IdempotencyStore(Protocol):
    async def claim(self, scope: str, key: str) -> bool: ...
    async def confirm(self, scope: str, key: str) -> None: ...
    async def release(self, scope: str, key: str) -> None: ...


class RedisIdempotencyStore:
    PENDING_TTL = 30

    def __init__(self, redis, ttl_seconds: int):
        self._r = redis
        self._ttl = ttl_seconds

    @staticmethod
    def _k(scope: str, key: str) -> str:
        return f"idem:{scope}:{key}"

    async def claim(self, scope: str, key: str) -> bool:
        return bool(await self._r.set(self._k(scope, key), "pending", nx=True, ex=self.PENDING_TTL))

    async def confirm(self, scope: str, key: str) -> None:
        await self._r.set(self._k(scope, key), "done", ex=self._ttl)

    async def release(self, scope: str, key: str) -> None:
        await self._r.delete(self._k(scope, key))


class InMemoryIdempotencyStore:
    """Per-process fallback / test double (not shared across pods)."""

    PENDING_TTL = 30

    def __init__(self, ttl_seconds: int = 86400, clock=time.monotonic):
        self._ttl = ttl_seconds
        self._clock = clock
        self._data: dict[str, float] = {}

    def _alive(self, k: str) -> bool:
        exp = self._data.get(k)
        if exp is not None and exp <= self._clock():
            del self._data[k]
            return False
        return exp is not None

    async def claim(self, scope: str, key: str) -> bool:
        k = f"{scope}:{key}"
        if self._alive(k):
            return False
        self._data[k] = self._clock() + self.PENDING_TTL
        return True

    async def confirm(self, scope: str, key: str) -> None:
        self._data[f"{scope}:{key}"] = self._clock() + self._ttl

    async def release(self, scope: str, key: str) -> None:
        self._data.pop(f"{scope}:{key}", None)
