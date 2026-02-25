"""PricingEngine gRPC service (protos/pricing.proto, issue #13).

The REST API runs the engine in-process by default (lowest latency). This server exists for
internal callers that want prices without HTTP/JSON (dispatch, the booking service) and for
running the engine as its own deployment (``PRICING_ENGINE_GRPC_TARGET`` on the API side).

    python -m src.pricing.server        (port PRICING_GRPC_PORT, metrics on API_PORT + 10)
"""

from __future__ import annotations

import asyncio
import contextlib
import signal

import grpc
from prometheus_client import start_http_server

from src.common.config import Settings, get_settings
from src.common.logging import configure_logging, get_logger
from src.common.metrics import REGISTRY
from src.grpc_gen import pricing_pb2 as pb
from src.grpc_gen import pricing_pb2_grpc as pb_grpc
from src.pricing.engine import InvalidRequest, PriceRequest, PricingEngine
from src.pricing.models import PriceDecision
from src.resilience import AllTiersFailed

SERVICE = "pricing-engine"
log = get_logger(__name__)


def to_pb(d: PriceDecision) -> pb.ComputePriceResponse:
    return pb.ComputePriceResponse(
        request_id=d.request_id,
        quote_id=d.quote_id,
        price=d.price,
        base_price=d.base_price,
        surge_multiplier=d.surge_multiplier,
        demand_score=d.demand_score or 0.0,
        confidence=d.confidence,
        factors=[pb.Factor(name=k, value=v) for k, v in d.factors.items()],
        model_version=d.model_version or "",
        rule_version=d.rule_version or 0,
        valid_until_ms=d.valid_until_ms,
        degraded=d.degraded,
        fallback_tier=d.forecast_tier,
        constraints_applied=d.constraints_applied,
        experiment_id=d.experiment_id or "",
        variant=d.variant or "",
        explanation=d.explanation or "",
        cached=d.cached,
    )


class PricingServicer(pb_grpc.PricingEngineServicer):
    def __init__(self, engine: PricingEngine):
        self.engine = engine

    async def ComputePrice(self, request, context):
        try:
            d = await self.engine.compute(
                PriceRequest(
                    region_id=request.region_id,
                    product_type=request.product_type,
                    subject_hash=request.subject_hash or None,
                    horizon_minutes=request.horizon_minutes or None,
                    at=request.requested_at_ms / 1000 if request.requested_at_ms else None,
                    explain=request.explain,
                )
            )
        except InvalidRequest as exc:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(exc))
        except AllTiersFailed:
            await context.abort(grpc.StatusCode.UNAVAILABLE, "PRICING_UNAVAILABLE")
        return to_pb(d)

    async def Explain(self, request, context):
        d = await self.engine.explain(request.request_id)
        if d is None:
            return pb.ExplainResponse(request_id=request.request_id, found=False)
        return pb.ExplainResponse(
            request_id=d.request_id,
            found=True,
            explanation=d.explanation or "",
            factors=[pb.Factor(name=k, value=v) for k, v in d.factors.items()],
            shap=[pb.Factor(name=s["feature"], value=s["effect"]) for s in d.shap],
            price=d.price,
            surge_multiplier=d.surge_multiplier,
        )


class PricingClient:
    """Remote engine with the same ``compute`` signature (used when the API runs with
    PRICING_ENGINE_GRPC_TARGET). Wrapped in the ml_inference-style guard by the caller."""

    def __init__(self, target: str, ca_file: str | None = None, timeout: float = 0.1):
        from src.inference.client import channel

        self._channel = channel(target, ca_file)
        self._stub = pb_grpc.PricingEngineStub(self._channel)
        self.timeout = timeout

    async def compute(self, req: PriceRequest) -> pb.ComputePriceResponse:
        return await self._stub.ComputePrice(
            pb.ComputePriceRequest(
                request_id=req.request_id or "",
                region_id=req.region_id,
                product_type=req.product_type,
                subject_hash=req.subject_hash or "",
                horizon_minutes=req.horizon_minutes or 0,
                requested_at_ms=int(req.at * 1000) if req.at else 0,
                explain=req.explain,
            ),
            timeout=self.timeout,
        )

    async def close(self) -> None:
        await self._channel.close()


def server_credentials(s: Settings):
    """TLS for the gRPC port when a cert/key pair is configured (local CA: scripts/gen_certs.py).
    Kept here, not imported from src.inference.server: that module pulls onnxruntime, which the
    API image (where this server runs) does not install."""
    from pathlib import Path

    if not (s.tls_cert_file and s.tls_key_file):
        return None
    root = Path(s.tls_ca_file).read_bytes() if s.tls_ca_file else None
    return grpc.ssl_server_credentials(
        [(Path(s.tls_key_file).read_bytes(), Path(s.tls_cert_file).read_bytes())],
        root_certificates=root,
    )


async def serve(s: Settings | None = None) -> None:  # pragma: no cover -- process entrypoint
    from src.api.container import build_container

    s = s or get_settings()
    configure_logging(SERVICE, s.log_level, s.log_json, s.environment)
    container = build_container(s)
    await container.start()
    server = grpc.aio.server()
    pb_grpc.add_PricingEngineServicer_to_server(PricingServicer(container.engine), server)
    creds = server_credentials(s)
    addr = f"[::]:{s.pricing_grpc_port}"
    (server.add_secure_port(addr, creds) if creds else server.add_insecure_port(addr))
    start_http_server(s.api_port + 10, registry=REGISTRY)
    await server.start()
    log.info("pricing_engine_started", port=s.pricing_grpc_port, tls=bool(creds))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    await server.stop(grace=5)
    await container.close()


def main() -> None:  # pragma: no cover
    asyncio.run(serve())


if __name__ == "__main__":
    main()
