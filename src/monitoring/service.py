"""Run the model monitor:  python -m src.monitoring.service

Reads the feature store (actuals + model inputs) and the forecast store (served forecasts), loads
drift references from the model registry, and exposes everything on MODEL_MONITOR_PORT (8005).
Needs no model runtime: it never executes a model.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal

from prometheus_client import start_http_server

from src.common.config import Settings, get_settings
from src.common.logging import configure_logging, get_logger
from src.common.metrics import REGISTRY
from src.features.regions import load_regions
from src.features.registry import get_registry
from src.monitoring.model_monitor import ModelMonitor, ReferenceCache
from src.monitoring.retrain import RetrainTrigger

log = get_logger(__name__)


async def serve(s: Settings | None = None) -> None:
    import redis.asyncio as aioredis

    from src.features.store import OnlineFeatureStore, make_redis_client
    from src.forecast.store import ForecastStore
    from src.inference.model_store import source_from_uri

    s = s or get_settings()
    configure_logging("model-monitor", s.log_level, s.log_json, s.environment)
    registry = get_registry()
    cache_redis = aioredis.from_url(s.redis_url, password=s.redis_password, decode_responses=True)
    monitor = ModelMonitor(
        OnlineFeatureStore(make_redis_client(s), registry),
        ForecastStore(cache_redis),
        load_regions(),
        registry.product_types,
        ReferenceCache(source_from_uri(s.model_registry_uri, s.model_cache_dir)),
        RetrainTrigger(
            cache_redis,
            s.retrain_webhook_url,
            s.retrain_webhook_token,
            cooldown_seconds=s.retrain_cooldown_hours * 3600,
        ),
    )
    start_http_server(s.model_monitor_port, registry=REGISTRY)
    log.info(
        "model_monitor_started",
        keys=len(monitor.keys),
        interval=s.model_monitor_interval_seconds,
        retrain_webhook=bool(s.retrain_webhook_url),
        port=s.model_monitor_port,
    )

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
    while not stop.is_set():
        try:
            r = await monitor.run_cycle()
            log.debug(
                "model_monitor_cycle",
                forecasts=r.forecasts_seen,
                joined=r.actuals_joined,
                champion=r.champion,
                breaches=list(r.breaches),
            )
        except Exception:  # noqa: BLE001 -- the monitor must outlive any single bad cycle
            log.exception("model_monitor_cycle_failed")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), s.model_monitor_interval_seconds)
    await cache_redis.aclose()


def main() -> None:
    asyncio.run(serve())


if __name__ == "__main__":
    main()
