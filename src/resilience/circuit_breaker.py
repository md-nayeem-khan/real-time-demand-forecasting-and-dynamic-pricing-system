"""Circuit breaker for calls to external dependencies (issue #20).

State machine (per dependency, per process)::

    CLOSED --(failure rate >= threshold over the last N calls, with >= min_calls)--> OPEN
    OPEN   --(open_seconds elapsed)--> HALF_OPEN
    HALF_OPEN --(half_open_max_calls consecutive successes)--> CLOSED
    HALF_OPEN --(any failure)--> OPEN (and the open period starts again)

Why a *rate* over a sliding window, not "N consecutive failures": at 5K req/s a dependency that
fails 40% of calls never produces 5 failures in a row often enough to trip a consecutive counter,
yet it is clearly broken. A slow call (over ``slow_call_seconds``) counts as a failure: a dependency
that answers in 2s is as useless to a 50 ms request budget as one that errors.

While OPEN, calls fail immediately with :class:`CircuitOpenError` -- no network round-trip -- so
the caller can go straight to its fallback tier instead of burning its latency budget on a
dependency known to be down. HALF_OPEN lets a small number of probe calls through; the rest are
rejected until the probes decide.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum
from typing import TypeVar

from src.common import metrics

T = TypeVar("T")


class State(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


STATE_VALUE = {State.CLOSED: 0, State.HALF_OPEN: 1, State.OPEN: 2}


class CircuitOpenError(RuntimeError):
    """Raised instead of calling a dependency whose breaker is open."""

    def __init__(self, name: str, retry_after: float):
        super().__init__(f"circuit '{name}' is open (retry in {retry_after:.1f}s)")
        self.name = name
        self.retry_after = retry_after


@dataclass(frozen=True)
class BreakerConfig:
    failure_rate_threshold: float = 0.5  # open when >= 50% of the window failed ...
    window_size: int = 20  # ... over the last 20 calls ...
    min_calls: int = 10  # ... once at least 10 calls were seen (no tripping on 1/1 failures)
    open_seconds: float = 5.0  # how long to fail fast before probing again
    half_open_max_calls: int = 3  # probes needed (all successful) to close again
    slow_call_seconds: float | None = None  # a call slower than this counts as a failure

    def __post_init__(self) -> None:
        if not 0 < self.failure_rate_threshold <= 1:
            raise ValueError("failure_rate_threshold must be in (0, 1]")
        if self.window_size < 1 or self.min_calls < 1 or self.half_open_max_calls < 1:
            raise ValueError("window_size, min_calls and half_open_max_calls must be >= 1")
        if self.min_calls > self.window_size:
            raise ValueError("min_calls cannot exceed window_size")
        if self.open_seconds <= 0:
            raise ValueError("open_seconds must be > 0")


class CircuitBreaker:
    """Thread-safe and usable from both sync and async code."""

    def __init__(
        self,
        name: str,
        config: BreakerConfig | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        is_failure: Callable[[BaseException], bool] | None = None,
    ):
        self.name = name
        self.cfg = config or BreakerConfig()
        self._clock = clock
        # Exceptions the caller considers "the dependency is fine, the request was bad"
        # (e.g. a 404 / validation error) must not open the circuit.
        self._is_failure = is_failure or (lambda exc: True)
        self._lock = threading.Lock()
        self._window: deque[bool] = deque(maxlen=self.cfg.window_size)  # True = failure
        self._state = State.CLOSED
        self._opened_at = 0.0
        self._half_open_in_flight = 0
        self._half_open_successes = 0
        self._publish_state()

    # ------------------------------------------------------------------ introspection
    @property
    def state(self) -> State:
        with self._lock:
            self._maybe_half_open()
            return self._state

    def failure_rate(self) -> float:
        with self._lock:
            return (sum(self._window) / len(self._window)) if self._window else 0.0

    def snapshot(self) -> dict:
        with self._lock:
            self._maybe_half_open()
            return {
                "name": self.name,
                "state": self._state.value,
                "failure_rate": (
                    round(sum(self._window) / len(self._window), 4) if self._window else 0.0
                ),
                "calls_in_window": len(self._window),
                "retry_after": round(self._retry_after(), 3),
            }

    # ------------------------------------------------------------------ admission
    def _retry_after(self) -> float:
        if self._state is not State.OPEN:
            return 0.0
        return max(0.0, self._opened_at + self.cfg.open_seconds - self._clock())

    def _maybe_half_open(self) -> None:
        if self._state is State.OPEN and self._clock() - self._opened_at >= self.cfg.open_seconds:
            self._transition(State.HALF_OPEN)

    def _acquire(self) -> None:
        with self._lock:
            self._maybe_half_open()
            if self._state is State.OPEN:
                metrics.CIRCUIT_CALLS.labels(self.name, "rejected").inc()
                raise CircuitOpenError(self.name, self._retry_after())
            if self._state is State.HALF_OPEN:
                if self._half_open_in_flight >= self.cfg.half_open_max_calls:
                    metrics.CIRCUIT_CALLS.labels(self.name, "rejected").inc()
                    raise CircuitOpenError(self.name, 0.0)
                self._half_open_in_flight += 1

    def allow_request(self) -> bool:
        """Non-raising admission check (does NOT reserve a half-open probe slot)."""
        with self._lock:
            self._maybe_half_open()
            if self._state is State.OPEN:
                return False
            return not (
                self._state is State.HALF_OPEN
                and self._half_open_in_flight >= self.cfg.half_open_max_calls
            )

    # ------------------------------------------------------------------ outcome recording
    def record_success(self, duration: float = 0.0) -> None:
        if self.cfg.slow_call_seconds is not None and duration > self.cfg.slow_call_seconds:
            self.record_failure(slow=True)
            return
        with self._lock:
            metrics.CIRCUIT_CALLS.labels(self.name, "success").inc()
            if self._state is State.HALF_OPEN:
                self._half_open_in_flight = max(0, self._half_open_in_flight - 1)
                self._half_open_successes += 1
                if self._half_open_successes >= self.cfg.half_open_max_calls:
                    self._transition(State.CLOSED)
                return
            self._window.append(False)

    def record_failure(self, slow: bool = False) -> None:
        with self._lock:
            metrics.CIRCUIT_CALLS.labels(self.name, "slow" if slow else "failure").inc()
            if self._state is State.HALF_OPEN:
                self._half_open_in_flight = max(0, self._half_open_in_flight - 1)
                self._transition(State.OPEN)
                return
            self._window.append(True)
            if (
                self._state is State.CLOSED
                and len(self._window) >= self.cfg.min_calls
                and sum(self._window) / len(self._window) >= self.cfg.failure_rate_threshold
            ):
                self._transition(State.OPEN)

    def _release_probe(self) -> None:
        """A half-open probe ended with an exception that is not a dependency failure."""
        with self._lock:
            if self._state is State.HALF_OPEN:
                self._half_open_in_flight = max(0, self._half_open_in_flight - 1)

    def _transition(self, new: State) -> None:  # caller holds the lock
        if new is self._state:
            if new is State.OPEN:
                self._opened_at = self._clock()
            return
        self._state = new
        if new is State.OPEN:
            self._opened_at = self._clock()
        if new is State.CLOSED:
            self._window.clear()
        self._half_open_in_flight = 0
        self._half_open_successes = 0
        metrics.CIRCUIT_TRANSITIONS.labels(self.name, new.value).inc()
        self._publish_state()

    def _publish_state(self) -> None:
        metrics.CIRCUIT_STATE.labels(self.name).set(STATE_VALUE[self._state])

    def reset(self) -> None:
        """Force CLOSED (admin action / tests)."""
        with self._lock:
            self._window.clear()
            self._transition(State.CLOSED)

    def force_open(self) -> None:
        """Force OPEN (admin kill switch for a misbehaving dependency)."""
        with self._lock:
            self._transition(State.OPEN)

    # ------------------------------------------------------------------ call wrappers
    async def call(self, fn: Callable[..., Awaitable[T]], *args, **kwargs) -> T:
        self._acquire()
        start = self._clock()
        try:
            result = await fn(*args, **kwargs)
        except asyncio.CancelledError:
            self._release_probe()
            raise
        except BaseException as exc:
            if self._is_failure(exc):
                self.record_failure()
            else:
                self._release_probe()
            raise
        self.record_success(self._clock() - start)
        return result

    def call_sync(self, fn: Callable[..., T], *args, **kwargs) -> T:
        self._acquire()
        start = self._clock()
        try:
            result = fn(*args, **kwargs)
        except BaseException as exc:
            if self._is_failure(exc):
                self.record_failure()
            else:
                self._release_probe()
            raise
        self.record_success(self._clock() - start)
        return result


class BreakerRegistry:
    """One breaker per dependency name, shared by everything in the process."""

    def __init__(self, configs: dict[str, BreakerConfig] | None = None, clock=time.monotonic):
        self._configs = configs or {}
        self._clock = clock
        self._breakers: dict[str, CircuitBreaker] = {}
        self._lock = threading.Lock()

    def get(self, name: str, is_failure: Callable[[BaseException], bool] | None = None):
        with self._lock:
            if name not in self._breakers:
                self._breakers[name] = CircuitBreaker(
                    name, self._configs.get(name), clock=self._clock, is_failure=is_failure
                )
            return self._breakers[name]

    def snapshot(self) -> list[dict]:
        with self._lock:
            breakers = list(self._breakers.values())
        return [b.snapshot() for b in breakers]
