"""Bounded LRU cache with per-entry TTL and optional jitter, plus single-flight de-duplication.

Used as the inference prediction cache (#11) and the pricing API's L1 cache (#16).
Not a general-purpose library: single process, asyncio-friendly, O(1) get/set.
"""

from __future__ import annotations

import asyncio
import random
import threading
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Hashable
from typing import Generic, TypeVar

K = TypeVar("K", bound=Hashable)
V = TypeVar("V")

_MISSING = object()


class TTLCache(Generic[K, V]):
    def __init__(
        self,
        max_entries: int,
        ttl_seconds: float,
        *,
        jitter: float = 0.0,  # +-fraction of the TTL, so hot keys never expire in waves
        clock: Callable[[], float] = time.monotonic,
        rng: random.Random | None = None,
    ):
        if max_entries < 1 or ttl_seconds <= 0 or not 0 <= jitter < 1:
            raise ValueError("need max_entries >= 1, ttl_seconds > 0, 0 <= jitter < 1")
        self.max_entries = max_entries
        self.ttl = ttl_seconds
        self.jitter = jitter
        self._clock = clock
        self._rng = rng or random.Random()
        self._data: OrderedDict[K, tuple[float, V]] = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def _expiry(self, ttl: float | None) -> float:
        base = self.ttl if ttl is None else ttl
        if self.jitter:
            base *= 1 + self._rng.uniform(-self.jitter, self.jitter)
        return self._clock() + base

    def get(self, key: K, default=None):
        with self._lock:
            item = self._data.get(key, _MISSING)
            if item is _MISSING:
                self.misses += 1
                return default
            expires, value = item
            if expires <= self._clock():
                del self._data[key]
                self.misses += 1
                return default
            self._data.move_to_end(key)
            self.hits += 1
            return value

    def set(self, key: K, value: V, ttl: float | None = None) -> None:
        with self._lock:
            self._data[key] = (self._expiry(ttl), value)
            self._data.move_to_end(key)
            while len(self._data) > self.max_entries:
                self._data.popitem(last=False)

    def delete(self, key: K) -> None:
        with self._lock:
            self._data.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def delete_where(self, predicate: Callable[[K], bool]) -> int:
        with self._lock:
            doomed = [k for k in self._data if predicate(k)]
            for k in doomed:
                del self._data[k]
            return len(doomed)

    def __len__(self) -> int:
        return len(self._data)


class SingleFlight(Generic[K, V]):
    """Collapse concurrent computations of the same key into one (cache-stampede protection).

    On a cache miss at surge onset thousands of requests for the same (region, product) arrive
    together; only the first computes, the rest await its result. A failure is shared too, and is
    NOT cached: the next caller after it retries.
    """

    def __init__(self) -> None:
        self._inflight: dict[K, asyncio.Future] = {}

    async def do(self, key: K, fn: Callable[[], Awaitable[V]]) -> tuple[V, bool]:
        """Returns (value, shared) -- shared=True when this caller piggy-backed on another."""
        fut = self._inflight.get(key)
        if fut is not None:
            return await asyncio.shield(fut), True
        fut = asyncio.get_running_loop().create_future()
        self._inflight[key] = fut
        try:
            value = await fn()
        except BaseException as exc:
            if not fut.done():
                fut.set_exception(exc)
                fut.exception()  # mark retrieved: waiters may not exist
            raise
        else:
            fut.set_result(value)
            return value, False
        finally:
            self._inflight.pop(key, None)

    def __len__(self) -> int:
        return len(self._inflight)
