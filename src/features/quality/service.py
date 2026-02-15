"""Run the quality monitor as a service:  python -m src.features.quality.service

Exposes the metrics on QUALITY_METRICS_PORT (default 8002) for Prometheus.
"""

from __future__ import annotations

import os
import signal
import threading

from prometheus_client import start_http_server

from src.common.config import get_settings
from src.common.logging import configure_logging, get_logger
from src.common.metrics import REGISTRY
from src.features.quality.drift import load_profile
from src.features.quality.monitor import FeatureQualityMonitor
from src.features.regions import load_regions
from src.features.registry import get_registry
from src.features.store import OnlineFeatureStore, make_redis_client

log = get_logger(__name__)


def main() -> None:
    s = get_settings()
    configure_logging("feature-quality-monitor", s.log_level, s.log_json, s.environment)
    registry = get_registry()
    regions = load_regions()
    keys = [(r.region_id, p) for r in regions for p in registry.product_types]
    reference = load_profile(
        os.getenv("FEATURE_REFERENCE_PROFILE", "artifacts/training/feature_reference.json")
    )
    interval = float(os.getenv("QUALITY_INTERVAL_SECONDS", "15"))
    monitor = FeatureQualityMonitor(
        OnlineFeatureStore(make_redis_client(s), registry), registry, keys, reference
    )

    start_http_server(int(os.getenv("QUALITY_METRICS_PORT", "8002")), registry=REGISTRY)
    if not reference:
        # Staleness / null / outlier checks still run; only PSI drift needs the training reference.
        log.warning(
            "drift_detection_disabled",
            reason="no feature reference profile found",
            hint="run `python -m src.ml.pipeline` and mount artifacts/training, or set FEATURE_REFERENCE_PROFILE",
        )
    log.info(
        "quality_monitor_started",
        keys=len(keys),
        reference_features=len(reference),
        interval=interval,
    )

    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    while not stop.is_set():
        monitor.run_cycle()
        stop.wait(interval)


if __name__ == "__main__":
    main()
