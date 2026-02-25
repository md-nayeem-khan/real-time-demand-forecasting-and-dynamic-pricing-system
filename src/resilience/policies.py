"""Load config/resilience.yaml and wrap dependency calls in timeout -> breaker -> retry."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import TypeVar

import yaml

from src.resilience.circuit_breaker import BreakerConfig, BreakerRegistry, CircuitBreaker
from src.resilience.retry import RetryPolicy, retry_async

T = TypeVar("T")
POLICY_FILE = Path(__file__).resolve().parents[2] / "config" / "resilience.yaml"


@dataclass(frozen=True)
class DependencyPolicy:
    name: str
    timeout: float
    breaker: BreakerConfig
    retry: RetryPolicy | None


def _breaker(raw: dict) -> BreakerConfig:
    slow = raw.get("slow_call_ms")
    return BreakerConfig(
        failure_rate_threshold=float(raw.get("failure_rate_threshold", 0.5)),
        window_size=int(raw.get("window_size", 20)),
        min_calls=int(raw.get("min_calls", 10)),
        open_seconds=float(raw.get("open_seconds", 5)),
        half_open_max_calls=int(raw.get("half_open_max_calls", 3)),
        slow_call_seconds=(slow / 1000.0) if slow else None,
    )


def _retry(raw: dict | None) -> RetryPolicy | None:
    if not raw:
        return None
    deadline = raw.get("deadline_ms")
    return RetryPolicy(
        max_attempts=int(raw.get("max_attempts", 2)),
        base_delay=raw.get("base_delay_ms", 5) / 1000.0,
        max_delay=raw.get("max_delay_ms", 50) / 1000.0,
        jitter=raw.get("jitter", "full"),
        deadline_seconds=(deadline / 1000.0) if deadline else None,
    )


def load_policies(path: Path | str = POLICY_FILE) -> dict[str, DependencyPolicy]:
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    out = {}
    for name, d in raw["dependencies"].items():
        out[name] = DependencyPolicy(
            name=name,
            timeout=d["timeout_ms"] / 1000.0,
            breaker=_breaker(d.get("breaker") or {}),
            retry=_retry(d.get("retry")),
        )
    return out


def load_degradation(path: Path | str = POLICY_FILE) -> dict:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))["degradation"]


@lru_cache
def default_policies() -> dict[str, DependencyPolicy]:
    return load_policies()


class Guard:
    """timeout -> circuit breaker -> retry for ONE dependency.

    Order matters: the timeout wraps each attempt (so a hung call is a failure the breaker sees),
    the breaker wraps each attempt (so retries of a dependency that just opened fail fast), and
    the retry loop is outermost (bounded by its own deadline).
    """

    def __init__(self, policy: DependencyPolicy, breaker: CircuitBreaker):
        self.policy = policy
        self.breaker = breaker

    async def call(self, fn: Callable[[], Awaitable[T]], timeout: float | None = None) -> T:
        budget = self.policy.timeout if timeout is None else timeout

        async def attempt() -> T:
            return await self.breaker.call(lambda: asyncio.wait_for(fn(), budget))

        if self.policy.retry is None:
            return await attempt()
        return await retry_async(attempt, self.policy.retry, name=self.policy.name)


class Guards:
    """Process-wide set of guards, one per dependency in config/resilience.yaml."""

    def __init__(
        self,
        policies: dict[str, DependencyPolicy] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.policies = policies if policies is not None else default_policies()
        self.breakers = BreakerRegistry({n: p.breaker for n, p in self.policies.items()}, clock)
        self._guards: dict[str, Guard] = {}

    def __getitem__(self, name: str) -> Guard:
        if name not in self._guards:
            if name not in self.policies:
                raise KeyError(f"no resilience policy for dependency '{name}'")
            self._guards[name] = Guard(self.policies[name], self.breakers.get(name))
        return self._guards[name]

    def snapshot(self) -> list[dict]:
        for name in self.policies:  # make sure every dependency reports, even if never called
            self[name]
        return self.breakers.snapshot()
