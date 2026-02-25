"""gRPC inference server:   python -m src.inference.server

* InferenceService on INFERENCE_GRPC_PORT (50051); TLS when TLS_CERT_FILE/TLS_KEY_FILE are set
* Prometheus metrics on INFERENCE_METRICS_PORT (8004)
* background: rollout controller tick (5s) -- canary advance / promote / automatic rollback
* background: forecast refresher (REFRESHER_ENABLED) -- writes forecasts for the pricing API

Deadlines: the effective timeout is min(client deadline, INFERENCE_TIMEOUT_MS). An exceeded
deadline returns DEADLINE_EXCEEDED immediately; the caller's fallback ladder takes it from there.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
from pathlib import Path

import grpc
from prometheus_client import start_http_server

from src.common.config import Settings, get_settings
from src.common.logging import configure_logging, get_logger
from src.common.metrics import REGISTRY
from src.common.ttl_cache import TTLCache
from src.grpc_gen import inference_pb2 as pb
from src.grpc_gen import inference_pb2_grpc as pb_grpc
from src.inference.engine import InferenceEngine, InferenceTimeout, PredictInput, PredictOutput
from src.inference.model_store import (
    ModelIntegrityError,
    ModelNotFound,
    ModelRepository,
    source_from_uri,
)
from src.inference.rollout import (
    FileRolloutStore,
    MemoryRolloutStore,
    RedisRolloutStore,
    RolloutController,
    RolloutPolicy,
)

SERVICE = "ml-inference"
log = get_logger(__name__)


def to_pb(out: PredictOutput) -> pb.PredictResponse:
    resp = pb.PredictResponse(
        model_version=out.model_version,
        variant=out.variant,
        cached=out.cached,
        latency_ms=out.latency_ms,
        forecasts=[
            pb.HorizonForecast(
                horizon_minutes=f.horizon_minutes,
                demand=f.demand,
                lower=f.lower,
                upper=f.upper,
                confidence=f.confidence,
            )
            for f in out.forecasts
        ],
    )
    if out.explanation is not None:
        resp.base_demand = out.explanation.base_demand
        resp.contributions.extend(
            pb.Contribution(
                feature=c.feature,
                value=c.value if c.value is not None else float("nan"),
                log_effect=c.log_effect,
                relative_effect=c.relative_effect,
            )
            for c in out.explanation.top(15)
        )
    return resp


def from_pb(req: pb.PredictRequest) -> PredictInput:
    return PredictInput(
        region_id=req.region_id,
        product_type=req.product_type,
        features=dict(req.row.features),
        routing_key=req.routing_key,
        model_version=req.model_version or None,
        explain=req.explain,
        bypass_cache=req.bypass_cache,
    )


class InferenceServicer(pb_grpc.InferenceServiceServicer):
    def __init__(self, engine: InferenceEngine):
        self.engine = engine

    def _deadline(self, context) -> float | None:
        remaining = context.time_remaining()
        return remaining if remaining is not None else None

    async def Predict(self, request, context):
        if not request.region_id:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "region_id is required")
        try:
            out = await self.engine.predict(from_pb(request), self._deadline(context))
        except InferenceTimeout as exc:
            await context.abort(grpc.StatusCode.DEADLINE_EXCEEDED, str(exc))
        except (ModelNotFound, LookupError) as exc:
            await context.abort(grpc.StatusCode.UNAVAILABLE, str(exc))
        except ModelIntegrityError as exc:
            await context.abort(grpc.StatusCode.FAILED_PRECONDITION, str(exc))
        return to_pb(out)

    async def PredictBatch(self, request, context):
        if len(request.requests) > 512:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "at most 512 rows per batch")
        results = await self.engine.predict_many(
            [from_pb(r) for r in request.requests], self._deadline(context)
        )
        responses = []
        for r in results:
            if isinstance(r, BaseException):
                # per-row failure: an empty response with variant "error" keeps positions aligned
                responses.append(pb.PredictResponse(variant=f"error:{type(r).__name__}"))
            else:
                responses.append(to_pb(r))
        return pb.PredictBatchResponse(responses=responses)

    async def GetModelStatus(self, request, context):
        st = self.engine.rollout.state
        return pb.ModelStatusResponse(
            models=[
                pb.LoadedModel(
                    version=m.version,
                    features=m.features,
                    horizons=m.horizons,
                    sha256=m.manifest.sha256,
                    loaded_at=m.loaded_at.isoformat(),
                )
                for m in self.engine.repo.loaded()
            ],
            rollout=pb.RolloutStatus(
                champion=st.champion or "",
                canary=st.canary or "",
                canary_percent=st.canary_percent,
                stage=st.stage,
                last_change_reason=st.last_change_reason,
                updated_at=str(st.updated_at),
            ),
        )


def build_rollout(s: Settings, on_transition=None) -> RolloutController:
    if s.rollout_store == "redis":
        import redis

        store = RedisRolloutStore(
            redis.Redis.from_url(s.redis_url, password=s.redis_password, decode_responses=True)
        )
    elif s.rollout_store == "memory":
        store = MemoryRolloutStore()
    else:
        store = FileRolloutStore(s.rollout_state_file)
    policy = RolloutPolicy(
        min_stage_seconds=s.rollout_min_stage_seconds,
        min_requests_per_stage=s.rollout_min_requests_per_stage,
        max_p99_latency_ms=s.inference_timeout_ms,
    )
    ctl = RolloutController(store, policy, on_transition=on_transition)
    if not ctl.state.champion and s.initial_champion:
        ctl.set_champion(s.initial_champion, "bootstrap from INITIAL_CHAMPION", "inference-server")
    return ctl


def build_engine(s: Settings, rollout: RolloutController) -> InferenceEngine:
    repo = ModelRepository(
        source_from_uri(s.model_registry_uri, s.model_cache_dir), s.model_max_loaded
    )
    return InferenceEngine(
        repo,
        rollout,
        timeout=s.inference_timeout_ms / 1000.0,
        max_batch=s.inference_max_batch,
        max_wait=s.inference_batch_wait_ms / 1000.0,
        cache=TTLCache(50_000, s.inference_cache_ttl_seconds),
        offload=s.inference_offload_thread,
    )


def server_credentials(s: Settings):
    if not (s.tls_cert_file and s.tls_key_file):
        return None
    root = Path(s.tls_ca_file).read_bytes() if s.tls_ca_file else None
    return grpc.ssl_server_credentials(
        [(Path(s.tls_key_file).read_bytes(), Path(s.tls_cert_file).read_bytes())],
        root_certificates=root,
        require_client_auth=False,
    )


async def rollout_loop(engine: InferenceEngine, stop: asyncio.Event, every: float = 5.0) -> None:
    last_rev = -1
    while not stop.is_set():
        try:
            await asyncio.to_thread(engine.rollout.tick)
            if engine.rollout.state.revision != last_rev:
                last_rev = engine.rollout.state.revision
                await engine.warm()  # load newly routed versions before (more) traffic needs them
        except Exception:  # noqa: BLE001
            log.exception("rollout_tick_failed")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), every)


async def serve(s: Settings | None = None) -> None:
    s = s or get_settings()
    configure_logging(SERVICE, s.log_level, s.log_json, s.environment)
    recorder = None
    try:
        from src.inference.deployments import make_recorder

        recorder = make_recorder(s)
    except Exception:  # noqa: BLE001 -- deployment audit is best-effort locally
        log.warning("deployment_recorder_disabled", exc_info=True)
    rollout = build_rollout(s, recorder)
    engine = build_engine(s, rollout)
    loaded = await engine.warm()
    log.info("models_warm", versions=loaded, champion=rollout.state.champion)

    server = grpc.aio.server(options=[("grpc.max_receive_message_length", 4 << 20)])
    pb_grpc.add_InferenceServiceServicer_to_server(InferenceServicer(engine), server)
    creds = server_credentials(s)
    addr = f"[::]:{s.inference_grpc_port}"
    if creds:
        server.add_secure_port(addr, creds)
    else:
        server.add_insecure_port(addr)
    start_http_server(s.inference_metrics_port, registry=REGISTRY)
    await server.start()
    log.info("inference_server_started", port=s.inference_grpc_port, tls=bool(creds))

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows dev shells
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))

    tasks = [asyncio.create_task(rollout_loop(engine, stop))]
    if s.refresher_enabled:
        tasks.append(asyncio.create_task(_run_refresher(s, engine, stop)))
    await stop.wait()
    log.info("inference_server_stopping")
    await server.stop(grace=5)
    for t in tasks:
        t.cancel()
    await engine.close()


async def _run_refresher(s: Settings, engine: InferenceEngine, stop: asyncio.Event) -> None:
    import redis.asyncio as aioredis

    from src.features.registry import get_registry
    from src.features.store import OnlineFeatureStore, make_redis_client
    from src.forecast.store import ForecastStore
    from src.inference.refresher import ForecastRefresher, load_targets

    registry = get_registry()
    fs = OnlineFeatureStore(make_redis_client(s), registry)
    store = ForecastStore(
        aioredis.from_url(s.redis_url, password=s.redis_password, decode_responses=True)
    )
    refresher = ForecastRefresher(engine, fs, store, load_targets(registry.product_types))
    log.info("forecast_refresher_started", targets=len(refresher.targets))
    await refresher.run_forever(stop)


def main() -> None:
    asyncio.run(serve())


if __name__ == "__main__":
    main()
