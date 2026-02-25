"""Fallback chains: try tiers in order, report which one served the answer (issue #20).

A tier returns a value, or ``None`` for "I have nothing" (a miss is not an error: a cache miss or a
stale forecast simply falls through). An exception is logged and also falls through: a fallback
exists so that one dependency failing never fails the request. Only when EVERY tier comes back
empty does :class:`AllTiersFailed` surface, and that is the single case the pricing API answers
with 503 (docs/problem-statement.md, FR-5).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Generic, TypeVar

from src.common import metrics
from src.common.logging import get_logger

T = TypeVar("T")
log = get_logger(__name__)


class AllTiersFailed(RuntimeError):
    def __init__(self, chain: str, errors: dict[str, str]):
        super().__init__(f"every tier of '{chain}' failed: {errors}")
        self.chain = chain
        self.errors = errors


@dataclass(frozen=True)
class Tier(Generic[T]):
    name: str
    fn: Callable[[], Awaitable[T | None]]
    degraded: bool = True  # False only for the primary tier
    timeout: float | None = None  # per-tier budget; None = no extra limit


@dataclass
class FallbackResult(Generic[T]):
    value: T
    tier: str
    degraded: bool
    errors: dict[str, str] = field(default_factory=dict)  # tiers that were skipped and why


async def run_chain(chain: str, tiers: list[Tier[T]]) -> FallbackResult[T]:
    errors: dict[str, str] = {}
    for tier in tiers:
        try:
            coro = tier.fn()
            value = await (asyncio.wait_for(coro, tier.timeout) if tier.timeout else coro)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 -- every failure falls through to the next tier
            errors[tier.name] = f"{type(exc).__name__}: {exc}"[:200]
            metrics.FALLBACK_TIER.labels(chain, tier.name, "error").inc()
            continue
        if value is None:
            errors[tier.name] = "miss"
            metrics.FALLBACK_TIER.labels(chain, tier.name, "miss").inc()
            continue
        metrics.FALLBACK_TIER.labels(chain, tier.name, "served").inc()
        if tier.degraded:
            log.info("fallback_served", chain=chain, tier=tier.name, skipped=errors)
        return FallbackResult(value, tier.name, tier.degraded, errors)
    metrics.FALLBACK_TIER.labels(chain, "none", "exhausted").inc()
    raise AllTiersFailed(chain, errors)
