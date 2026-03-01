"""Steady-state probes: constant synthetic load, health checks and the zero-data-loss ledger.

* :class:`PricingLoad` sends ``POST /api/v1/pricing/compute`` at a fixed rate and keeps every
  sample (status, latency, degraded, fallback tier). Windows of samples become :class:`Stats`.
* :class:`EventLedger` sends events to the ingestion API and records every event the API
  *acknowledged* (202). After the drill, :func:`verify_ledger` reads the topics and proves each
  acknowledged event is in Kafka: an acknowledged event that is missing is data loss. Events
  answered 503 were never acknowledged (the client is told to retry), so they are not loss.
"""

from __future__ import annotations

import itertools
import math
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass

import httpx

PRICE_BODY = {"region_id": "sg-central", "product_type": "standard_ride"}


@dataclass(frozen=True)
class Sample:
    t: float  # monotonic seconds
    status: int  # 0 = transport error (connection refused, timeout)
    latency_ms: float
    degraded: bool = False
    tier: str | None = None


def percentile(values: list[float], q: float) -> float:
    if not values:
        return math.nan
    s = sorted(values)
    k = max(0, min(len(s) - 1, math.ceil(q / 100.0 * len(s)) - 1))
    return s[k]


@dataclass
class Stats:
    n: int
    errors: int
    error_rate: float
    rate_limited: int
    degraded_share: float
    p50_ms: float
    p95_ms: float
    p99_ms: float
    tiers: dict[str, int]

    @classmethod
    def of(cls, samples: Iterable[Sample]) -> Stats:
        samples = list(samples)
        ok = [s for s in samples if 200 <= s.status < 300]
        errors = sum(1 for s in samples if s.status == 0 or s.status >= 500)
        tiers: dict[str, int] = {}
        for s in ok:
            if s.tier:
                tiers[s.tier] = tiers.get(s.tier, 0) + 1
        lat = [s.latency_ms for s in ok]
        n = len(samples)
        return cls(
            n=n,
            errors=errors,
            error_rate=errors / n if n else 0.0,
            rate_limited=sum(1 for s in samples if s.status == 429),
            degraded_share=(sum(1 for s in ok if s.degraded) / len(ok)) if ok else 0.0,
            p50_ms=round(percentile(lat, 50), 2),
            p95_ms=round(percentile(lat, 95), 2),
            p99_ms=round(percentile(lat, 99), 2),
            tiers=tiers,
        )

    def to_dict(self) -> dict:
        return {
            k: (None if isinstance(v, float) and math.isnan(v) else v)
            for k, v in vars(self).items()
        }


class TokenSource:
    """OAuth2 client-credentials token, refreshed a minute before it expires."""

    def __init__(self, base_url: str, client_id: str, secret: str | None = None, timeout=5.0):
        self.base_url, self.client_id = base_url.rstrip("/"), client_id
        self.secret = secret or f"{client_id}-dev-secret"  # docs/security/api-security.md
        self.timeout = timeout
        self._token: str | None = None
        self._expires = 0.0
        self._lock = threading.Lock()

    def get(self, force: bool = False) -> str:
        with self._lock:
            if force or self._token is None or time.time() > self._expires - 60:
                r = httpx.post(
                    f"{self.base_url}/api/v1/auth/token",
                    data={
                        "grant_type": "client_credentials",
                        "client_id": self.client_id,
                        "client_secret": self.secret,
                    },
                    timeout=self.timeout,
                )
                r.raise_for_status()
                body = r.json()
                self._token = body["access_token"]
                self._expires = time.time() + float(body.get("expires_in", 900))
            return self._token


class _Ticker(threading.Thread):
    """Calls ``tick`` at ``rate`` per second on a small worker pool until stopped."""

    def __init__(self, rate: float, workers: int, name: str):
        super().__init__(name=name, daemon=True)
        self.rate, self.workers = rate, max(1, workers)
        self._stop_evt = threading.Event()
        self._sem = threading.Semaphore(self.workers)

    def tick(self) -> None:  # pragma: no cover -- overridden
        raise NotImplementedError

    def _guarded(self) -> None:
        try:
            self.tick()
        finally:
            self._sem.release()

    def run(self) -> None:
        interval = 1.0 / self.rate
        nxt = time.monotonic()
        while not self._stop_evt.is_set():
            if self._sem.acquire(timeout=0.5):
                threading.Thread(target=self._guarded, daemon=True).start()
            nxt += interval
            delay = nxt - time.monotonic()
            if delay > 0:
                self._stop_evt.wait(delay)
            else:
                nxt = time.monotonic()  # fell behind (pool saturated): do not burst to catch up

    def stop(self) -> None:
        self._stop_evt.set()
        self.join(timeout=10)


class PricingLoad(_Ticker):
    def __init__(
        self,
        base_url: str,
        tokens: TokenSource,
        rate: float = 10.0,
        workers: int = 8,
        timeout: float = 5.0,
        body: dict | None = None,
        client: httpx.Client | None = None,
    ):
        super().__init__(rate, workers, "chaos-pricing-load")
        self.base_url, self.tokens, self.timeout = base_url.rstrip("/"), tokens, timeout
        self.body = body or PRICE_BODY
        self.client = client or httpx.Client(timeout=timeout)
        self.samples: list[Sample] = []
        self._lock = threading.Lock()

    def tick(self) -> None:
        t0 = time.monotonic()
        status, degraded, tier = 0, False, None
        try:
            r = self.client.post(
                f"{self.base_url}/api/v1/pricing/compute",
                json=self.body,
                headers={"Authorization": f"Bearer {self.tokens.get()}"},
            )
            status = r.status_code
            if status == 401:
                self.tokens.get(force=True)
            elif status == 200:
                body = r.json()
                degraded, tier = bool(body.get("degraded")), body.get("fallback_tier")
        except Exception:  # noqa: BLE001 -- connection refused / timeout / token endpoint down
            status = 0
        sample = Sample(t0, status, (time.monotonic() - t0) * 1000.0, degraded, tier)
        with self._lock:
            self.samples.append(sample)

    def window(self, start: float, end: float | None = None) -> list[Sample]:
        end = end if end is not None else math.inf
        with self._lock:
            return [s for s in self.samples if start <= s.t < end]


class EventLedger(_Ticker):
    """Acknowledged-event ledger for the zero-data-loss check."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8001",
        rate: float = 20.0,
        workers: int = 8,
        timeout: float = 10.0,
        client: httpx.Client | None = None,
    ):
        super().__init__(rate, workers, "chaos-event-ledger")
        self.base_url = base_url.rstrip("/")
        self.client = client or httpx.Client(timeout=timeout)
        self.acked: set[str] = set()
        self.rejected = 0
        self.errors = 0
        self._lock = threading.Lock()
        self._seq = itertools.count()

    def tick(self) -> None:
        i = next(self._seq)
        event = {
            "event_type": "search",
            "region_id": "sg-central",
            "product_type": "standard_ride",
            "user_id": f"chaos-user-{i % 97}",
            "metadata": {"source": "chaos-drill"},
        }
        try:
            r = self.client.post(f"{self.base_url}/api/v1/events", json=event)
        except Exception:  # noqa: BLE001
            with self._lock:
                self.errors += 1
            return
        with self._lock:
            if r.status_code == 202:
                self.acked.add(r.json()["event_id"])
            else:
                self.rejected += 1


def kafka_event_ids(
    bootstrap: str, topic: str, expected: int, timeout_s: float = 60.0
) -> set[str]:  # pragma: no cover -- needs a live broker; covered by the drill itself
    """Every ``event_id`` header on ``topic`` (read from the beginning by a fresh group)."""
    import uuid

    from confluent_kafka import Consumer

    c = Consumer(
        {
            "bootstrap.servers": bootstrap,
            "group.id": f"chaos-ledger-{uuid.uuid4().hex[:8]}",
            "auto.offset.reset": "earliest",
            "enable.auto.commit": False,
            "isolation.level": "read_committed",
        }
    )
    seen: set[str] = set()
    try:
        c.subscribe([topic])
        deadline = time.monotonic() + timeout_s
        idle_since = time.monotonic()
        while time.monotonic() < deadline:
            msg = c.poll(1.0)
            if msg is None:
                if len(seen) >= expected and time.monotonic() - idle_since > 5:
                    break
                continue
            if msg.error():
                continue
            idle_since = time.monotonic()
            for k, v in msg.headers() or []:
                if k == "event_id" and v:
                    seen.add(v.decode())
    finally:
        c.close()
    return seen


def verify_ledger(acked: set[str], read_ids: Callable[[int], set[str]]) -> dict:
    seen = read_ids(len(acked))
    missing = acked - seen
    return {
        "acknowledged": len(acked),
        "found_in_kafka": len(acked & seen),
        "lost": len(missing),
        "lost_sample": sorted(missing)[:10],
    }
