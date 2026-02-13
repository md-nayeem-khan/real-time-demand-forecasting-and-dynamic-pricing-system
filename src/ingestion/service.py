"""Ingestion pipeline: validate -> enrich -> rate-limit -> dedupe -> Avro -> Kafka.

Failure policy (deliberate, documented in docs/ingestion.md):
* Redis down  -> rate limiting falls back to a pod-local limiter, idempotency
  fails open (a rare duplicate is cheaper than rejecting traffic; every
  downstream sink is idempotent on event_id).
* Kafka down  -> 503, idempotency claim released, so the client's retry works.
* Kafka rejects a message permanently -> parked on ``<topic>.dlq`` and reported
  as accepted + ``dead_lettered`` (it is durable and replayable, not lost).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import time
import zlib
from dataclasses import dataclass

from pydantic import ValidationError

from src.common import metrics
from src.common.config import Settings
from src.common.logging import get_logger
from src.ingestion.idempotency import IdempotencyStore
from src.ingestion.ids import uuid7
from src.ingestion.models import BatchResponse, EventIn, EventResult, EventType
from src.ingestion.ratelimit import Decision, InMemoryTokenBucket, RateLimiter
from src.ingestion.registry import Route, route_for
from src.streaming.avro_codec import AvroCodec, SchemaRegistryError, SchemaValidationError
from src.streaming.producer import OutMessage, ProducerError

log = get_logger(__name__)
SERVICE = "ingestion-api"
PRODUCE_TIMEOUT_S = 10.0
ADMIT_CONCURRENCY = (
    32  # in-flight Redis checks per batch: bounded so a 500-event batch cannot open 500 connections
)


class InvalidEvent(ValueError):
    pass


@dataclass
class Prepared:
    route: Route
    event_type: str
    event_id: str
    region_id: str
    record: dict
    kafka_key: bytes
    actor: str | None
    idem_key: str | None


class IngestionService:
    def __init__(
        self,
        settings: Settings,
        codecs: dict[str, AvroCodec],
        producer,
        idempotency: IdempotencyStore,
        limiter: RateLimiter,
        *,
        txn_producer=None,
        fallback_limiter: RateLimiter | None = None,
        clock=time.time,
        health_checks: dict | None = None,
    ):
        self.s = settings
        self.codecs = codecs
        self.producer = producer
        self.idem = idempotency
        self.limiter = limiter
        self.fallback = fallback_limiter or InMemoryTokenBucket()
        self.txn = txn_producer
        self.clock = clock
        self._hot = {r.strip() for r in settings.ingestion_hot_regions.split(",") if r.strip()}
        self._health = health_checks or {}

    # ---- enrichment / validation ----------------------------------------
    def _hash(self, raw: str) -> str:
        return hmac.new(
            self.s.ingestion_hash_salt.encode(), raw.encode(), hashlib.sha256
        ).hexdigest()[:32]

    def _partition_key(self, region_id: str, event_id: str) -> bytes:
        if region_id in self._hot:  # spread one hot region over N sub-keys; Flink re-aggregates
            return f"{region_id}#{zlib.crc32(event_id.encode()) % self.s.ingestion_hot_region_subkeys}".encode()
        return region_id.encode()

    def prepare(self, ev: EventIn) -> Prepared:
        now_ms = int(self.clock() * 1000)
        event_ms = int(ev.timestamp.timestamp() * 1000) if ev.timestamp else now_ms
        if event_ms < now_ms - self.s.ingestion_max_event_age_seconds * 1000:
            raise InvalidEvent(f"timestamp older than {self.s.ingestion_max_event_age_seconds}s")
        if event_ms > now_ms + self.s.ingestion_max_future_skew_seconds * 1000:
            raise InvalidEvent(
                f"timestamp more than {self.s.ingestion_max_future_skew_seconds}s in the future"
            )

        route = route_for(ev.event_type)
        event_id = uuid7()
        base = {
            "event_id": event_id,
            "region_id": ev.region_id,
            "event_time": event_ms,
            "ingested_at": now_ms,
            "idempotency_key": ev.idempotency_key,
            "metadata": {k: str(v) for k, v in ev.metadata.items()},
        }
        actor = None
        if route.category == "user":
            actor = self._hash(ev.user_id)  # raw user ids never leave this function
            record = {
                **base,
                "event_type": ev.event_type.value,
                "product_type": ev.product_type,
                "user_hash": actor,
            }
        elif route.category == "supply":
            actor = self._hash(ev.driver_id)
            record = {
                **base,
                "product_type": ev.product_type,
                "driver_hash": actor,
                "status": ev.status,
            }
        else:
            record = {**base, "kind": ev.event_type.value, "value": float(ev.value)}
        return Prepared(
            route,
            ev.event_type.value,
            event_id,
            ev.region_id,
            record,
            self._partition_key(ev.region_id, event_id),
            actor,
            ev.idempotency_key,
        )

    # ---- stages -----------------------------------------------------------
    async def _rate_limit(self, p: Prepared) -> Decision:
        checks: list[tuple[str, int, float]] = []
        if p.actor and p.route.category == "user":
            checks.append((f"user:{p.actor}", self.s.ingestion_rate_limit_user_per_min, 60.0))
        checks.append((f"region:{p.region_id}", self.s.ingestion_rate_limit_region_per_sec, 1.0))
        for key, cap, per in checks:
            try:
                d = await self.limiter.check(key, cap, per)
            except Exception as exc:  # noqa: BLE001  Redis unavailable -> pod-local limits
                metrics.DEPENDENCY_DEGRADED.labels(SERVICE, "redis_ratelimit").inc()
                log.warning("ratelimit_fallback", error=str(exc))
                d = await self.fallback.check(key, cap, per)
            if not d.allowed:
                return d
        return Decision(True)

    async def _claim(self, p: Prepared) -> bool:
        if not p.idem_key:
            return True
        try:
            return await self.idem.claim(p.route.topic, p.idem_key)
        except Exception as exc:  # noqa: BLE001  fail open
            metrics.DEPENDENCY_DEGRADED.labels(SERVICE, "redis_idempotency").inc()
            log.warning("idempotency_unavailable", error=str(exc))
            return True

    async def _settle(self, p: Prepared, ok: bool) -> None:
        if not p.idem_key:
            return
        try:
            await (self.idem.confirm if ok else self.idem.release)(p.route.topic, p.idem_key)
        except Exception as exc:  # noqa: BLE001
            log.warning("idempotency_settle_failed", ok=ok, error=str(exc))

    def _message(self, p: Prepared) -> OutMessage:
        payload = self.codecs[p.route.topic].encode(p.record)
        return OutMessage(
            p.route.topic,
            payload,
            p.kafka_key,
            (("event_id", p.event_id.encode()), ("event_type", p.event_type.encode())),
        )

    @staticmethod
    def _count(event_type: str, outcome: str) -> None:
        metrics.EVENTS_RECEIVED.labels(event_type, outcome).inc()

    # ---- single event ------------------------------------------------------
    async def ingest(self, ev: EventIn, index: int | None = None) -> EventResult:
        et = ev.event_type.value
        try:
            p = self.prepare(ev)
        except InvalidEvent as exc:
            self._count(et, "invalid")
            return EventResult(index=index, status="invalid", detail=str(exc))

        decision = await self._rate_limit(p)
        if not decision.allowed:
            self._count(et, "rate_limited")
            return EventResult(
                index=index,
                status="rate_limited",
                retry_after_seconds=decision.retry_after,
                detail="rate limit exceeded",
            )

        if not await self._claim(p):
            self._count(et, "duplicate")
            return EventResult(
                index=index, status="duplicate", detail="idempotency_key already processed"
            )

        try:
            msg = self._message(p)
            fut = self.producer.produce(msg.topic, msg.value, msg.key, msg.headers)
            delivered = await asyncio.wait_for(asyncio.wrap_future(fut), PRODUCE_TIMEOUT_S)
        except (SchemaValidationError, SchemaRegistryError) as exc:
            await self._settle(p, ok=False)
            self._count(et, "invalid" if isinstance(exc, SchemaValidationError) else "failed")
            return EventResult(
                index=index,
                status="invalid" if isinstance(exc, SchemaValidationError) else "failed",
                detail=f"schema: {exc}",
            )
        except (ProducerError, TimeoutError, asyncio.TimeoutError) as exc:
            await self._settle(p, ok=False)
            self._count(et, "failed")
            log.error("produce_failed", event_id=p.event_id, error=str(exc))
            return EventResult(
                index=index, status="failed", event_id=p.event_id, detail="kafka unavailable"
            )

        await self._settle(p, ok=True)
        self._count(et, "accepted")
        return EventResult(
            index=index,
            status="accepted",
            event_id=p.event_id,
            topic=delivered.topic,
            dead_lettered=delivered.dead_lettered,
        )

    # ---- batch ---------------------------------------------------------------
    async def ingest_batch(self, raw_events: list[dict]) -> BatchResponse:
        results: list[EventResult | None] = [None] * len(raw_events)
        prepared: list[tuple[int, Prepared]] = []

        # phase 1 (CPU only): validate + enrich
        for i, raw in enumerate(raw_events):
            try:
                ev = EventIn.model_validate(raw)
                prepared.append((i, self.prepare(ev)))
            except ValidationError as exc:
                et = str(raw.get("event_type", "unknown")) if isinstance(raw, dict) else "unknown"
                self._count(et, "invalid")
                results[i] = EventResult(index=i, status="invalid", detail=_first_error(exc))
            except InvalidEvent as exc:
                self._count(ev.event_type.value, "invalid")
                results[i] = EventResult(index=i, status="invalid", detail=str(exc))

        # phase 2 (Redis): rate limit + idempotency claim, concurrently. Sequential awaits cost
        # ~2 round-trips per event (400 events ~ 1 s); both Redis operations are atomic, so running
        # them concurrently cannot admit a duplicate key twice or overspend a bucket.
        sem = asyncio.Semaphore(ADMIT_CONCURRENCY)
        verdicts = await asyncio.gather(*(self._admit(i, p, sem) for i, p in prepared))

        ready: list[tuple[int, Prepared, OutMessage]] = []
        for (i, p), verdict in zip(prepared, verdicts, strict=True):
            if verdict is not None:
                results[i] = verdict
                continue
            try:
                ready.append((i, p, self._message(p)))
            except (SchemaValidationError, SchemaRegistryError) as exc:
                await self._settle(p, ok=False)
                self._count(p.event_type, "invalid")
                results[i] = EventResult(index=i, status="invalid", detail=f"schema: {exc}")

        if ready:
            await self._publish_ready(ready, results)

        final = [r for r in results if r is not None]
        return BatchResponse(
            accepted=sum(r.status == "accepted" for r in final),
            duplicates=sum(r.status == "duplicate" for r in final),
            rejected=sum(r.status not in ("accepted", "duplicate") for r in final),
            results=final,
        )

    async def _admit(self, i: int, p: Prepared, sem: asyncio.Semaphore) -> EventResult | None:
        """None = admitted; otherwise the rejection to report for this event."""
        async with sem:
            decision = await self._rate_limit(p)
            if not decision.allowed:
                self._count(p.event_type, "rate_limited")
                return EventResult(
                    index=i, status="rate_limited", retry_after_seconds=decision.retry_after
                )
            if not await self._claim(p):
                self._count(p.event_type, "duplicate")
                return EventResult(
                    index=i, status="duplicate", detail="idempotency_key already processed"
                )
        return None

    async def _settle_many(self, items: list[tuple[Prepared, bool]]) -> None:
        sem = asyncio.Semaphore(ADMIT_CONCURRENCY)

        async def one(p: Prepared, ok: bool) -> None:
            async with sem:
                await self._settle(p, ok=ok)

        await asyncio.gather(*(one(p, ok) for p, ok in items))

    async def _publish_ready(self, ready, results) -> None:
        if self.txn is not None:  # atomic: all valid events of the batch land, or none do
            try:
                await asyncio.to_thread(self.txn.send_atomic, [m for _, _, m in ready])
            except ProducerError as exc:
                for i, p, _ in ready:
                    await self._settle(p, ok=False)
                    self._count(p.event_type, "failed")
                    results[i] = EventResult(
                        index=i, status="failed", event_id=p.event_id, detail=str(exc)[:200]
                    )
                return
            await self._settle_many([(p, True) for _, p, _ in ready])
            for i, p, m in ready:
                self._count(p.event_type, "accepted")
                results[i] = EventResult(
                    index=i, status="accepted", event_id=p.event_id, topic=m.topic
                )
            return

        futs = [self.producer.produce(m.topic, m.value, m.key, m.headers) for _, _, m in ready]
        outcomes = await asyncio.gather(
            *(asyncio.wait_for(asyncio.wrap_future(f), PRODUCE_TIMEOUT_S) for f in futs),
            return_exceptions=True,
        )
        for (i, p, _m), out in zip(ready, outcomes, strict=True):
            if isinstance(out, BaseException):
                await self._settle(p, ok=False)
                self._count(p.event_type, "failed")
                results[i] = EventResult(
                    index=i, status="failed", event_id=p.event_id, detail="kafka unavailable"
                )
            else:
                await self._settle(p, ok=True)
                self._count(p.event_type, "accepted")
                results[i] = EventResult(
                    index=i,
                    status="accepted",
                    event_id=p.event_id,
                    topic=out.topic,
                    dead_lettered=out.dead_lettered,
                )

    # ---- health ----------------------------------------------------------------
    async def readiness(self) -> dict[str, bool]:
        out = {}
        for name, check in self._health.items():
            try:
                res = check()
                out[name] = bool(await res) if asyncio.iscoroutine(res) else bool(res)
            except Exception:  # noqa: BLE001
                out[name] = False
        return out

    async def aclose(self) -> None:
        for closer in (getattr(self.producer, "close", None), getattr(self.txn, "close", None)):
            if closer:
                await asyncio.to_thread(closer)


def _first_error(exc: ValidationError) -> str:
    e = exc.errors()[0]
    loc = ".".join(str(x) for x in e["loc"])
    return f"{loc}: {e['msg']}" if loc else e["msg"]


__all__ = ["IngestionService", "InvalidEvent", "EventType"]
