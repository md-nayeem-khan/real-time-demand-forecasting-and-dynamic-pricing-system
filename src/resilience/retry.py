"""Retry with exponential backoff and jitter (issue #20).

Jitter strategies (AWS Architecture Blog, "Exponential Backoff And Jitter"):

* ``full``         sleep = U(0, min(cap, base * 2**attempt))     -- default: best at spreading a herd
* ``equal``        sleep = d/2 + U(0, d/2) with d = min(cap, base * 2**attempt)
* ``decorrelated`` sleep = min(cap, U(base, prev_sleep * 3))
* ``none``         sleep = min(cap, base * 2**attempt)          -- tests / single client only

Without jitter every client that failed at the same instant retries at the same instant, so a
dependency that recovers gets hit by a synchronised wave and falls over again.

A retry is only worth it if it can finish inside the caller's budget: with ``deadline_seconds``
the policy never starts a sleep that would end after the deadline, and gives up instead.
Retrying is ALSO wrong for errors that will not go away (validation, 4xx, an open circuit):
``retry_on`` decides which exceptions are transient.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TypeVar

from src.common import metrics
from src.resilience.circuit_breaker import CircuitOpenError

T = TypeVar("T")

JITTER_MODES = ("full", "equal", "decorrelated", "none")


def _default_retry_on(exc: BaseException) -> bool:
    # An open circuit is a deliberate fail-fast: retrying it defeats the purpose.
    if isinstance(exc, CircuitOpenError):
        return False
    return isinstance(exc, (ConnectionError, TimeoutError, OSError, asyncio.TimeoutError))


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3  # total attempts, including the first
    base_delay: float = 0.05
    max_delay: float = 2.0
    jitter: str = "full"
    deadline_seconds: float | None = None  # overall budget across attempts and sleeps
    retry_on: Callable[[BaseException], bool] = field(default=_default_retry_on)

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if self.base_delay < 0 or self.max_delay < self.base_delay:
            raise ValueError("need 0 <= base_delay <= max_delay")
        if self.jitter not in JITTER_MODES:
            raise ValueError(f"jitter must be one of {JITTER_MODES}")

    def backoff(self, attempt: int, prev_sleep: float, rng: random.Random) -> float:
        """Delay before attempt number ``attempt + 1`` (``attempt`` is 0-based: 0 = first retry)."""
        exp = min(self.max_delay, self.base_delay * (2**attempt))
        if self.jitter == "none":
            return exp
        if self.jitter == "full":
            return rng.uniform(0, exp)
        if self.jitter == "equal":
            return exp / 2 + rng.uniform(0, exp / 2)
        # decorrelated
        upper = max(self.base_delay, prev_sleep * 3)
        return min(self.max_delay, rng.uniform(self.base_delay, upper))


class RetryExhausted(RuntimeError):
    def __init__(self, attempts: int, last: BaseException):
        super().__init__(f"gave up after {attempts} attempt(s): {last!r}")
        self.attempts = attempts
        self.last = last


async def retry_async(
    fn: Callable[[], Awaitable[T]],
    policy: RetryPolicy,
    *,
    name: str = "call",
    rng: random.Random | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> T:
    """Run ``fn`` until it succeeds, raises a non-retryable error, or the policy is exhausted.

    Non-retryable errors propagate unchanged; exhausting the policy raises the LAST error
    (wrapped in :class:`RetryExhausted` only when more than one attempt was made).
    """
    rng = rng or random.Random()
    start = clock()
    prev_sleep = policy.base_delay
    for attempt in range(policy.max_attempts):
        try:
            return await fn()
        except BaseException as exc:
            if isinstance(exc, asyncio.CancelledError) or not policy.retry_on(exc):
                raise
            last_attempt = attempt == policy.max_attempts - 1
            delay = policy.backoff(attempt, prev_sleep, rng)
            over_budget = (
                policy.deadline_seconds is not None
                and clock() - start + delay >= policy.deadline_seconds
            )
            if last_attempt or over_budget:
                metrics.RETRY_ATTEMPTS.labels(name, "exhausted").inc()
                if attempt == 0:
                    raise
                raise RetryExhausted(attempt + 1, exc) from exc
            metrics.RETRY_ATTEMPTS.labels(name, "retry").inc()
            prev_sleep = delay
            await sleep(delay)
    raise AssertionError("unreachable")  # pragma: no cover


def retry_sync(
    fn: Callable[[], T],
    policy: RetryPolicy,
    *,
    name: str = "call",
    rng: random.Random | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> T:
    rng = rng or random.Random()
    start = clock()
    prev_sleep = policy.base_delay
    for attempt in range(policy.max_attempts):
        try:
            return fn()
        except Exception as exc:
            if not policy.retry_on(exc):
                raise
            last_attempt = attempt == policy.max_attempts - 1
            delay = policy.backoff(attempt, prev_sleep, rng)
            over_budget = (
                policy.deadline_seconds is not None
                and clock() - start + delay >= policy.deadline_seconds
            )
            if last_attempt or over_budget:
                metrics.RETRY_ATTEMPTS.labels(name, "exhausted").inc()
                if attempt == 0:
                    raise
                raise RetryExhausted(attempt + 1, exc) from exc
            metrics.RETRY_ATTEMPTS.labels(name, "retry").inc()
            prev_sleep = delay
            sleep(delay)
    raise AssertionError("unreachable")  # pragma: no cover
