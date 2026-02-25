"""Pricing-decision audit trail (issue #14; resilience policy ``audit_log``).

Every served price -- cache hits included -- becomes one record on Kafka ``pricing-decisions``
(Avro, schemas/avro/pricing_decision.avsc), which Kafka Connect sinks into ClickHouse
``pricing_decisions`` (2-year retention, bloom index on request_id for explain lookups).

Never on the response path: ``publish()`` appends to a bounded in-memory buffer and returns.
A background task drains it. If Kafka is unavailable the buffer absorbs the outage; when it is
full the OLDEST record is dropped and counted (alerted on ``pricing_audit_events_total
{outcome="dropped"}``) -- the policy is "buffer then drop oldest", never "block pricing".
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections import deque
from typing import Protocol

from src.common import metrics
from src.common.logging import get_logger
from src.pricing.models import PriceDecision

log = get_logger(__name__)
TOPIC = "pricing-decisions"


def to_record(d: PriceDecision) -> dict:
    """PriceDecision -> Avro record (field names = ClickHouse column names)."""
    return {
        "request_id": d.request_id,
        "quote_id": d.quote_id,
        "region_id": d.region_id,
        "product_type": d.product_type,
        "decided_at": int(d.decided_at_ms),
        "base_price": float(d.base_price),
        "surge_multiplier": float(d.surge_multiplier),
        "final_price": float(d.price),
        "demand_score": d.demand_score,
        "confidence": d.confidence,
        "factors": {k: float(v) for k, v in d.factors.items()},
        "model_version": d.model_version,
        "feature_snapshot_ref": d.feature_snapshot_ref,
        "cached": bool(d.cached),
        "degraded": bool(d.degraded),
        "raw_multiplier": float(d.raw_multiplier),
        "currency": d.currency,
        "forecast_tier": d.forecast_tier,
        "horizon_minutes": int(d.horizon_minutes),
        "contributions": {k: float(v) for k, v in d.contributions.items()},
        "constraints_applied": list(d.constraints_applied),
        "degraded_reasons": list(d.degraded_reasons),
        "rule_id": d.rule_id,
        "rule_version": d.rule_version,
        "experiment_id": d.experiment_id,
        "variant": d.variant,
        "override_id": d.override_id,
        "valid_until": int(d.valid_until_ms),
        "explanation": d.explanation,
        "shap_json": json.dumps(d.shap, separators=(",", ":")) if d.shap else None,
    }


def from_record(r: dict) -> PriceDecision:
    """Audit row (Avro record or ClickHouse row dict) -> PriceDecision, for explain()."""

    def ms(v):
        return int(v.timestamp() * 1000) if hasattr(v, "timestamp") else int(v or 0)

    return PriceDecision(
        request_id=r["request_id"],
        quote_id=r["quote_id"],
        region_id=r["region_id"],
        product_type=r["product_type"],
        price=float(r["final_price"]),
        base_price=float(r["base_price"]),
        surge_multiplier=float(r["surge_multiplier"]),
        raw_multiplier=float(r.get("raw_multiplier") or r["surge_multiplier"]),
        demand_score=r.get("demand_score"),
        confidence=float(r.get("confidence") or 0.0),
        factors=dict(r.get("factors") or {}),
        contributions=dict(r.get("contributions") or {}),
        constraints_applied=list(r.get("constraints_applied") or []),
        currency=r.get("currency") or "",
        decided_at_ms=ms(r["decided_at"]),
        valid_until_ms=ms(r.get("valid_until")),
        horizon_minutes=int(r.get("horizon_minutes") or 0),
        forecast_tier=r.get("forecast_tier") or "unknown",
        degraded=bool(r.get("degraded")),
        model_version=r.get("model_version"),
        rule_id=r.get("rule_id"),
        rule_version=r.get("rule_version"),
        experiment_id=r.get("experiment_id"),
        variant=r.get("variant"),
        override_id=r.get("override_id"),
        cached=bool(r.get("cached")),
        feature_snapshot_ref=r.get("feature_snapshot_ref"),
        explanation=r.get("explanation"),
        shap=json.loads(r["shap_json"]) if r.get("shap_json") else [],
        degraded_reasons=list(r.get("degraded_reasons") or []),
    )


class AuditSink(Protocol):
    async def send(self, records: list[dict]) -> None: ...


class MemoryAuditSink:
    """Tests and local runs without Kafka."""

    def __init__(self, fail: bool = False):
        self.records: list[dict] = []
        self.fail = fail

    async def send(self, records: list[dict]) -> None:
        if self.fail:
            raise ConnectionError("audit sink unavailable")
        self.records.extend(records)


class KafkaAuditSink:
    """Avro-encoded, keyed by region (per-region ordering), via the shared ReliableProducer
    (idempotent, retries + DLQ). ``produce`` only enqueues into librdkafka; a full local queue
    raises BufferError, which the publisher treats as 'Kafka unavailable: keep buffering'."""

    def __init__(self, producer, codec, topic: str = TOPIC):
        self.producer = producer
        self.codec = codec
        self.topic = topic

    def _send(self, records: list[dict]) -> None:
        for i, r in enumerate(records):
            try:
                self.producer.produce(self.topic, self.codec.encode(r), key=r["region_id"].encode())
            except BufferError as exc:
                raise _PartialSend(i) from exc

    async def send(self, records: list[dict]) -> None:
        # worker thread: Avro encoding of a batch and the one-off (sync) schema registration
        # must not stall the event loop that serves prices
        await asyncio.to_thread(self._send, records)


class _PartialSend(Exception):
    def __init__(self, sent: int):
        super().__init__(f"sent {sent} records before the producer queue filled")
        self.sent = sent


class AuditPublisher:
    def __init__(
        self,
        sink: AuditSink,
        *,
        max_buffer: int = 10_000,
        batch_size: int = 500,
        flush_interval: float = 0.05,
        guard=None,  # ``audit_log`` Guard: an open breaker skips sends until it half-opens
    ):
        self.sink = sink
        self.buffer: deque[dict] = deque()
        self.max_buffer = max_buffer
        self.batch_size = batch_size
        self.flush_interval = flush_interval
        self.guard = guard
        self.dropped = 0
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None

    def publish(self, d: PriceDecision) -> None:
        if len(self.buffer) >= self.max_buffer:
            self.buffer.popleft()
            self.dropped += 1
            metrics.AUDIT_EVENTS.labels("dropped").inc()
        self.buffer.append(to_record(d))
        metrics.AUDIT_EVENTS.labels("buffered").inc()
        if len(self.buffer) >= self.batch_size:
            self._wake.set()

    async def flush_once(self) -> int:
        """Send up to one batch. Returns how many records were delivered to the sink."""
        if not self.buffer:
            return 0
        batch = [self.buffer[i] for i in range(min(self.batch_size, len(self.buffer)))]
        try:
            if self.guard is not None:
                await self.guard.call(lambda: self.sink.send(batch))
            else:
                await self.sink.send(batch)
            sent = len(batch)
        except _PartialSend as exc:
            sent = exc.sent
        except Exception as exc:  # noqa: BLE001 -- keep the records; retry on the next tick
            metrics.AUDIT_EVENTS.labels("failed").inc(len(batch))
            log.warning("audit_publish_failed", error=str(exc)[:200], buffered=len(self.buffer))
            return 0
        for _ in range(sent):
            self.buffer.popleft()
        metrics.AUDIT_EVENTS.labels("published").inc(sent)
        return sent

    async def run(self) -> None:
        backoff = self.flush_interval
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), backoff)
            self._wake.clear()
            had = len(self.buffer)
            sent = await self.flush_once()
            # back off while the sink is failing (up to 2 s), drain fast while it is healthy
            backoff = self.flush_interval if sent or not had else min(2.0, backoff * 2)
            while sent and len(self.buffer) >= self.batch_size:
                sent = await self.flush_once()

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self.run(), name="pricing-audit")

    async def close(self, timeout: float = 5.0) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        deadline = asyncio.get_running_loop().time() + timeout
        while self.buffer and asyncio.get_running_loop().time() < deadline:
            if not await self.flush_once():
                break
        if self.buffer:
            log.warning("audit_records_lost_on_shutdown", count=len(self.buffer))


class ClickHouseDecisionArchive:
    """explain() for decisions older than the Redis fast path (900 s)."""

    COLUMNS = (
        "request_id, quote_id, region_id, product_type, decided_at, base_price, surge_multiplier,"
        " final_price, demand_score, confidence, factors, model_version, feature_snapshot_ref,"
        " cached, degraded, raw_multiplier, currency, forecast_tier, horizon_minutes, contributions,"
        " constraints_applied, degraded_reasons, rule_id, rule_version, experiment_id, variant,"
        " override_id, valid_until, explanation, shap_json"
    )

    def __init__(self, client_factory, guard=None):
        self._factory = client_factory
        self._client = None
        self.guard = guard

    def _query(self, request_id: str) -> dict | None:
        if self._client is None:
            self._client = self._factory()
        res = self._client.query(
            f"SELECT {self.COLUMNS} FROM pricing_decisions WHERE request_id = {{rid:String}}"  # nosec B608
            " ORDER BY decided_at DESC LIMIT 1",
            parameters={"rid": request_id},
        )
        if not res.result_rows:
            return None
        return dict(zip(res.column_names, res.result_rows[0], strict=True))

    async def fetch(self, request_id: str) -> PriceDecision | None:
        async def call():
            return await asyncio.to_thread(self._query, request_id)

        row = await (self.guard.call(call) if self.guard is not None else call())
        return from_record(row) if row else None
