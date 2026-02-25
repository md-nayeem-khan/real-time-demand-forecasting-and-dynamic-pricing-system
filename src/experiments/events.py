"""Experiment event collection (issue #15).

Unit of analysis = the QUOTE (one priced exposure). Events per quote:

    exposure     the engine served an experiment price           (recorded server-side)
    impression   the client actually displayed it                (client -> API)
    click        the rider tapped "book" / opened the fare       (client -> API)
    conversion   the ride was booked at that quote (+ revenue)   (client / booking service -> API)

Client events carry only the quote id: the experiment and arm are looked up from the stored
quote, so a client cannot attribute an event to an arm it was not shown. Each (event, quote)
counts once.

Aggregates are kept as sufficient statistics -- counts, revenue sum and sum of squares -- in
Redis ``exp:{experiment}:{variant}`` (a HASH, no TTL: deleted with the experiment). That is
exactly what the z-test and Welch's t-test need, at O(1) memory per arm. Increments are
accumulated in memory and flushed in batches (one pipeline per second), so the pricing hot path
never waits on Redis for experiment bookkeeping.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections import defaultdict
from dataclasses import dataclass

from src.common import metrics
from src.common.logging import get_logger
from src.common.ttl_cache import TTLCache

log = get_logger(__name__)
EVENTS = ("exposure", "impression", "click", "conversion")
FIELDS = ("exposures", "impressions", "clicks", "conversions", "revenue_sum", "revenue_sq")
DEDUP_TTL_S = 7 * 24 * 3600


@dataclass
class ArmTotals:
    exposures: int = 0
    impressions: int = 0
    clicks: int = 0
    conversions: int = 0
    revenue_sum: float = 0.0
    revenue_sq: float = 0.0

    @classmethod
    def from_hash(cls, h: dict) -> ArmTotals:
        return cls(
            int(float(h.get("exposures", 0))),
            int(float(h.get("impressions", 0))),
            int(float(h.get("clicks", 0))),
            int(float(h.get("conversions", 0))),
            float(h.get("revenue_sum", 0.0)),
            float(h.get("revenue_sq", 0.0)),
        )

    def add(self, other: ArmTotals) -> ArmTotals:
        return ArmTotals(*(getattr(self, f) + getattr(other, f) for f in FIELDS))


class EventCollector:
    def __init__(self, redis=None, flush_interval: float = 1.0):
        self.redis = redis
        self.flush_interval = flush_interval
        self._pending: dict[tuple[str, str], dict[str, float]] = defaultdict(
            lambda: defaultdict(float)
        )
        self._local: dict[tuple[str, str], ArmTotals] = defaultdict(ArmTotals)  # when no Redis
        self._seen: TTLCache[str, bool] = TTLCache(200_000, DEDUP_TTL_S)
        self._lock = threading.Lock()
        self._task: asyncio.Task | None = None

    def _incr(self, experiment_id: str, variant: str, **fields: float) -> None:
        with self._lock:
            acc = self._pending[(experiment_id, variant)]
            for k, v in fields.items():
                acc[k] += v

    def exposure(self, decision) -> None:
        """Hot path: called by the pricing engine for every experiment-priced response."""
        self._incr(decision.experiment_id, decision.variant, exposures=1)
        metrics.EXPERIMENT_EVENTS.labels(decision.experiment_id, decision.variant, "exposure").inc()

    async def _first_time(self, event: str, quote_id: str) -> bool:
        key = f"exp_evt:{event}:{quote_id}"
        if self.redis is not None:
            try:
                return bool(await self.redis.set(key, "1", nx=True, ex=DEDUP_TTL_S))
            except Exception:  # noqa: BLE001 -- fall back to pod-local dedup
                pass
        if self._seen.get(key):
            return False
        self._seen.set(key, True)
        return True

    async def record(self, event: str, quote, revenue: float | None = None) -> bool:
        """Client-reported event for a stored quote. Returns False for a duplicate."""
        if event not in EVENTS or event == "exposure":
            raise ValueError(f"event must be one of {EVENTS[1:]}")
        if not quote.experiment_id:
            raise ValueError("quote was not priced by an experiment")
        if revenue is not None and revenue < 0:
            raise ValueError("revenue must be >= 0")
        if not await self._first_time(event, quote.quote_id):
            return False
        exp, var = quote.experiment_id, quote.variant
        if event == "conversion":
            r = float(revenue if revenue is not None else quote.price)
            self._incr(exp, var, conversions=1, revenue_sum=r, revenue_sq=r * r)
            metrics.EXPERIMENT_REVENUE.labels(exp, var).inc(r)
        else:
            self._incr(exp, var, **{event + "s": 1})
        metrics.EXPERIMENT_EVENTS.labels(exp, var, event).inc()
        return True

    async def flush(self) -> int:
        with self._lock:
            pending, self._pending = self._pending, defaultdict(lambda: defaultdict(float))
        if not pending:
            return 0
        if self.redis is None:
            for key, acc in pending.items():
                self._local[key] = self._local[key].add(ArmTotals.from_hash(acc))
            return len(pending)
        try:
            pipe = self.redis.pipeline(transaction=False)
            for (exp, var), acc in pending.items():
                for k, v in acc.items():
                    if k.startswith("revenue"):
                        pipe.hincrbyfloat(f"exp:{exp}:{var}", k, v)
                    else:
                        pipe.hincrby(f"exp:{exp}:{var}", k, int(v))
            await pipe.execute()
        except Exception as exc:  # noqa: BLE001 -- merge back, retry next flush
            log.warning("experiment_flush_failed", error=str(exc)[:200])
            with self._lock:
                for key, acc in pending.items():
                    for k, v in acc.items():
                        self._pending[key][k] += v
            return 0
        return len(pending)

    async def totals(self, experiment_id: str, variants: list[str]) -> dict[str, ArmTotals]:
        await self.flush()
        out = {}
        for v in variants:
            if self.redis is not None:
                out[v] = ArmTotals.from_hash(await self.redis.hgetall(f"exp:{experiment_id}:{v}"))
            else:
                out[v] = self._local.get((experiment_id, v), ArmTotals())
        return out

    async def run(self) -> None:
        while True:
            await asyncio.sleep(self.flush_interval)
            await self.flush()

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self.run(), name="experiment-events")

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self.flush()
