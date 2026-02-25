"""Shared pricing state in Redis, each with a pod-local fallback (issues #13, #20).

Keys (standalone Redis, ``REDIS_URL``):

    surge:{region}:{product}:{arm}   JSON SurgeState       EX 3600   damping anchor, per experiment arm
    surge_now:{product}              HASH region -> "m|ts"  EX 3600   latest multiplier (neighbour parity)
    quote:{quote_id}                 JSON Quote            EX 150    FR-8: valid 120 s, kept 30 s longer
                                                                     so an expired quote can be re-priced
    decision:{request_id}            JSON PriceDecision    EX 900    explain() fast path (then ClickHouse)

The policy for the ``cache`` dependency is "compute uncached, not degraded": when Redis fails,
every store silently continues on a bounded in-process TTL cache. Damping then runs per pod
(still bounded, just not shared) and quotes are only confirmable on the pod that issued them.
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass

from src.common.logging import get_logger
from src.common.ttl_cache import TTLCache
from src.pricing.algorithm import SurgeState
from src.pricing.models import PriceDecision

log = get_logger(__name__)
SURGE_TTL_S = 3600
QUOTE_KEEP_S = 150
NEIGHBOR_MAX_AGE_S = 300
NEIGHBOR_RADIUS_KM = 30.0


class _Store:
    """Redis via the ``cache`` guard, with a local TTL cache behind it."""

    def __init__(
        self, redis=None, guard=None, local_entries: int = 50_000, local_ttl: float = 3600
    ):
        self.redis = redis
        self.guard = guard
        self.local: TTLCache[str, str] = TTLCache(local_entries, local_ttl)

    async def _call(self, fn: Callable[[], Awaitable]):
        if self.guard is not None:
            return await self.guard.call(fn)
        return await fn()

    async def get(self, key: str) -> str | None:
        if self.redis is not None:
            try:
                raw = await self._call(lambda: self.redis.get(key))
                if raw is not None:
                    return raw if isinstance(raw, str) else raw.decode()
                return self.local.get(key)  # written locally while Redis was down
            except Exception as exc:  # noqa: BLE001 -- cache dependency: fall back, not degraded
                log.debug("pricing_state_get_failed", key=key.split(":")[0], error=str(exc)[:120])
        return self.local.get(key)

    async def set(self, key: str, value: str, ttl: int) -> None:
        self.local.set(key, value, ttl)
        if self.redis is not None:
            try:
                await self._call(lambda: self.redis.set(key, value, ex=ttl))
            except Exception as exc:  # noqa: BLE001
                log.debug("pricing_state_set_failed", key=key.split(":")[0], error=str(exc)[:120])


class SurgeStateStore(_Store):
    @staticmethod
    def key(region_id: str, product_type: str, arm: str) -> str:
        return f"surge:{region_id}:{product_type}:{arm}"

    async def load(self, region_id: str, product_type: str, arm: str) -> SurgeState | None:
        raw = await self.get(self.key(region_id, product_type, arm))
        return SurgeState.from_dict(json.loads(raw)) if raw else None

    async def save(self, region_id: str, product_type: str, arm: str, state: SurgeState) -> None:
        await self.set(
            self.key(region_id, product_type, arm), json.dumps(state.to_dict()), SURGE_TTL_S
        )


class NeighborIndex(_Store):
    """Latest control-arm multiplier per region: the parity constraint keeps a region from
    surging far above its neighbours (people just walk across the boundary)."""

    def __init__(self, neighbors: dict[str, list[str]], redis=None, guard=None, clock=time.time):
        super().__init__(redis, guard, local_entries=1000)
        self.neighbors = neighbors
        self.clock = clock

    async def publish(self, region_id: str, product_type: str, multiplier: float) -> None:
        key = f"surge_now:{product_type}"
        value = f"{multiplier:.4f}|{self.clock():.0f}"
        self.local.set(f"{key}:{region_id}", value)
        if self.redis is not None:
            try:

                async def write():
                    pipe = self.redis.pipeline(transaction=False)
                    pipe.hset(key, region_id, value)
                    pipe.expire(key, SURGE_TTL_S)
                    return await pipe.execute()

                await self._call(write)
            except Exception as exc:  # noqa: BLE001
                log.debug("neighbor_publish_failed", error=str(exc)[:120])

    async def neighbor_max(self, region_id: str, product_type: str) -> float | None:
        names = self.neighbors.get(region_id) or []
        if not names:
            return None
        key = f"surge_now:{product_type}"
        values: list = []
        if self.redis is not None:
            try:
                values = await self._call(lambda: self.redis.hmget(key, names))
            except Exception:  # noqa: BLE001
                values = []
        if not values:
            values = [self.local.get(f"{key}:{n}") for n in names]
        now = self.clock()
        best = None
        for v in values:
            if not v:
                continue
            v = v if isinstance(v, str) else v.decode()
            m, ts = v.split("|")
            if now - float(ts) <= NEIGHBOR_MAX_AGE_S:
                best = max(best or 0.0, float(m))
        return best


@dataclass(frozen=True)
class Quote:
    quote_id: str
    request_id: str
    region_id: str
    product_type: str
    price: float
    currency: str
    surge_multiplier: float
    decided_at_ms: int
    valid_until_ms: int
    experiment_id: str | None = None
    variant: str | None = None

    def expired(self, now: float) -> bool:
        return now * 1000 > self.valid_until_ms


class QuoteStore(_Store):
    async def put(self, q: Quote) -> None:
        await self.set(f"quote:{q.quote_id}", json.dumps(asdict(q)), QUOTE_KEEP_S)

    async def fetch(self, quote_id: str) -> Quote | None:
        raw = await self.get(f"quote:{quote_id}")
        return Quote(**json.loads(raw)) if raw else None


class DecisionCache(_Store):
    def __init__(self, redis=None, guard=None, ttl_seconds: int = 900):
        super().__init__(redis, guard, local_entries=20_000, local_ttl=ttl_seconds)
        self.ttl = ttl_seconds

    async def put(self, d: PriceDecision) -> None:
        await self.set(
            f"decision:{d.request_id}", json.dumps(d.to_dict(), separators=(",", ":")), self.ttl
        )

    async def fetch(self, request_id: str) -> PriceDecision | None:
        raw = await self.get(f"decision:{request_id}")
        return PriceDecision.from_dict(json.loads(raw)) if raw else None


def _haversine_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 2 * 6371.0 * math.asin(math.sqrt(h))


def neighbors_from_rows(
    rows: list[dict], radius_km: float = NEIGHBOR_RADIUS_KM
) -> dict[str, list[str]]:
    """Regions in the same country whose centres are within ``radius_km`` of each other."""
    out: dict[str, list[str]] = {r["region_id"]: [] for r in rows}
    for a in rows:
        for b in rows:
            if a is b or a.get("country_code") != b.get("country_code"):
                continue
            if (
                _haversine_km((a["latitude"], a["longitude"]), (b["latitude"], b["longitude"]))
                <= radius_km
            ):
                out[a["region_id"]].append(b["region_id"])
    return out
