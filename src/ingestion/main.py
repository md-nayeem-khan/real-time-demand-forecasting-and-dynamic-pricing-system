"""Event Ingestion API.   uvicorn src.ingestion.main:app --port 8001"""

from __future__ import annotations

import socket
import uuid
from contextlib import asynccontextmanager

import redis.asyncio as aioredis
import structlog
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from src.common.config import Settings, get_settings
from src.common.logging import configure_logging, get_logger
from src.common.metrics import instrument_asgi
from src.common.telemetry import instrument_fastapi, setup_tracing
from src.ingestion.idempotency import RedisIdempotencyStore
from src.ingestion.models import BatchRequest, BatchResponse, EventIn, EventResult
from src.ingestion.ratelimit import RedisTokenBucket
from src.ingestion.registry import build_codecs
from src.ingestion.service import IngestionService
from src.streaming.avro_codec import SchemaRegistryClient
from src.streaming.producer import ReliableProducer, TransactionalProducer, security_config

SERVICE = "ingestion-api"
HARD_DEPENDENCIES = frozenset({"kafka", "schema_registry"})
log = get_logger(__name__)


def build_service(settings: Settings) -> IngestionService:
    registry = SchemaRegistryClient(settings.schema_registry_url)
    security = security_config(settings)
    producer = ReliableProducer(
        settings.kafka_bootstrap_servers, f"{settings.kafka_client_id}-ingestion", security=security
    )
    txn = TransactionalProducer(
        settings.kafka_bootstrap_servers,
        "ingestion-batch",
        f"{settings.kafka_client_id}-ingestion-txn",
        security=security,
    )
    r = aioredis.from_url(
        settings.redis_url, password=settings.redis_password, decode_responses=True
    )
    return IngestionService(
        settings,
        build_codecs(registry),
        producer,
        RedisIdempotencyStore(r, settings.ingestion_idempotency_ttl_seconds),
        RedisTokenBucket(r),
        txn_producer=txn,
        health_checks={
            "redis": r.ping,
            "kafka": producer.healthy,
            "schema_registry": registry.ping,
        },
    )


def create_app(
    service: IngestionService | None = None, settings: Settings | None = None
) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(SERVICE, settings.log_level, settings.log_json, settings.environment)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        owned = service is None
        app.state.service = service or build_service(settings)
        log.info("ingestion_started", host=socket.gethostname())
        yield
        if owned:
            await app.state.service.aclose()

    app = FastAPI(title="Event Ingestion API", version="1.0.0", lifespan=lifespan)
    app.state.settings = settings
    instrument_asgi(app, SERVICE)
    if settings.otel_enabled:
        setup_tracing(SERVICE, settings.otel_exporter_otlp_endpoint, settings.environment)
        instrument_fastapi(app)

    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next):
        rid = request.headers.get("x-request-id") or uuid.uuid4().hex
        structlog.contextvars.bind_contextvars(request_id=rid)
        try:
            response = await call_next(request)
        finally:
            structlog.contextvars.unbind_contextvars("request_id")
        response.headers["x-request-id"] = rid
        return response

    @app.get("/health", include_in_schema=False)
    async def health() -> dict:
        return {"status": "ok"}  # liveness: process is up, nothing else

    @app.get("/ready", include_in_schema=False)
    async def ready(request: Request) -> JSONResponse:
        """Readiness gates traffic on HARD dependencies only (Kafka, schema registry).

        Redis backs idempotency and rate limiting, both of which fail open by design, so a Redis
        outage reports `degraded` but stays 200. Failing readiness for it would make Kubernetes pull
        every pod out of the Service and turn a soft dependency into a full ingestion outage.
        """
        checks = await request.app.state.service.readiness()
        hard_ok = all(ok for name, ok in checks.items() if name in HARD_DEPENDENCIES)
        status = "unavailable" if not hard_ok else ("ready" if all(checks.values()) else "degraded")
        return JSONResponse(
            {"status": status, "checks": checks}, status_code=200 if hard_ok else 503
        )

    @app.post(
        "/api/v1/events",
        status_code=202,
        response_model=EventResult,
        response_model_exclude_none=True,
    )
    async def ingest_event(event: EventIn, request: Request, response: Response):
        result = await request.app.state.service.ingest(event)
        if result.status == "accepted":
            return result
        mapping = {"duplicate": 200, "invalid": 422, "rate_limited": 429, "failed": 503}
        headers = {}
        if result.retry_after_seconds is not None:
            headers["Retry-After"] = str(max(1, round(result.retry_after_seconds + 0.5)))
        return JSONResponse(
            result.model_dump(exclude_none=True),
            status_code=mapping[result.status],
            headers=headers,
        )

    @app.post(
        "/api/v1/events/batch", response_model=BatchResponse, response_model_exclude_none=True
    )
    async def ingest_batch(body: BatchRequest, request: Request):
        limit = request.app.state.settings.ingestion_max_batch_size
        if not 0 < len(body.events) <= limit:
            return JSONResponse(
                {"detail": f"batch must contain 1..{limit} events"}, status_code=413
            )
        return await request.app.state.service.ingest_batch(body.events)

    return app


app = create_app()
