"""Background forecast refresher: features -> model -> forecast store (never on the request path).

Every ``refresh`` seconds per (region, product) -- 60s for hot regions, 300s for others, from
config/regions.yaml -- read the online features, assemble the model vector with the SAME code the
training pipeline uses (src/features/engineering.py: no training/serving skew), predict all
horizons in one call, explain the 5-minute horizon with TreeSHAP, and write it all to Redis.

Failure policy (docs/architecture/data-flow.md): if the real-time feature groups are missing the
cycle is SKIPPED and the previous forecast stays valid until its 180s TTL -- three missed cycles --
after which the pricing API's fallback ladder takes over. A refresh failure never deletes data.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from dataclasses import dataclass
from datetime import UTC, datetime

from src.common import metrics
from src.common.logging import get_logger
from src.features.engineering import assemble_online_features
from src.features.regions import RegionMeta, load_region_rows
from src.forecast.store import ExplainSummary, ForecastRecord, ForecastStore, hour_of_week
from src.inference.engine import InferenceEngine, PredictInput

log = get_logger(__name__)
REQUIRED_GROUPS = ("demand_1m", "supply_realtime")  # without these a forecast is a guess


@dataclass(frozen=True)
class RefreshTarget:
    meta: RegionMeta
    product_type: str
    every_seconds: float


def load_targets(product_types: list[str]) -> list[RefreshTarget]:
    out = []
    for r in load_region_rows():
        meta = RegionMeta(r["region_id"], r["latitude"], r["longitude"], r["timezone"], r["tier"])
        for p in product_types:
            out.append(RefreshTarget(meta, p, float(r.get("refresh", 300))))
    return out


class ForecastRefresher:
    def __init__(
        self,
        engine: InferenceEngine,
        feature_store,  # src.features.store.OnlineFeatureStore (sync client -> run in a thread)
        forecast_store: ForecastStore,
        targets: list[RefreshTarget],
        *,
        clock=time.time,
        concurrency: int = 16,
        explain: bool = True,
    ):
        self.engine = engine
        self.features = feature_store
        self.store = forecast_store
        self.targets = targets
        self._clock = clock
        self._sem = asyncio.Semaphore(concurrency)
        self.explain = explain
        self._last: dict[tuple[str, str], float] = {}
        self.consecutive_misses: dict[tuple[str, str], int] = {}

    def due(self, now: float) -> list[RefreshTarget]:
        return [
            t
            for t in self.targets
            if now - self._last.get((t.meta.region_id, t.product_type), 0.0) >= t.every_seconds
        ]

    async def refresh_one(self, t: RefreshTarget, now: float | None = None) -> str:
        now = now if now is not None else self._clock()
        key = (t.meta.region_id, t.product_type)
        async with self._sem:
            try:
                vec = await asyncio.to_thread(self.features.read, t.meta.region_id, t.product_type)
                missing = [g for g in REQUIRED_GROUPS if g in vec.missing_groups]
                if missing:
                    self.consecutive_misses[key] = self.consecutive_misses.get(key, 0) + 1
                    metrics.FORECAST_REFRESH.labels("missing_features").inc()
                    log.warning(
                        "forecast_refresh_skipped",
                        region_id=t.meta.region_id,
                        product_type=t.product_type,
                        missing_groups=missing,
                        consecutive=self.consecutive_misses[key],
                    )
                    return "missing_features"
                flat = vec.flat()
                at = datetime.fromtimestamp(now, UTC)
                feats = assemble_online_features(flat, t.meta, at)
                out = await self.engine.predict(
                    PredictInput(
                        t.meta.region_id,
                        t.product_type,
                        feats,
                        routing_key=f"{t.meta.region_id}:{t.product_type}",
                        explain=self.explain,
                    ),
                    timeout=self.engine.timeout * 4,  # background: a little slack, still bounded
                )
                baseline = flat.get("rolling_avg_7d") or flat.get("same_hour_last_week")
                computed = int(now * 1000)
                demand_win = vec.groups.get("demand_1m")
                as_of = demand_win.window_end_ms if demand_win else None
                records = [
                    ForecastRecord(
                        t.meta.region_id,
                        t.product_type,
                        f.horizon_minutes,
                        round(f.demand, 4),
                        round(f.lower, 4),
                        round(f.upper, 4),
                        round(f.confidence, 4),
                        float(baseline) if baseline else None,
                        out.model_version,
                        out.variant,
                        computed,
                        as_of,
                    )
                    for f in out.forecasts
                ]
                summary = None
                if out.explanation is not None:
                    e = out.explanation
                    summary = ExplainSummary(
                        horizon=e.horizon,
                        base_demand=round(e.base_demand, 4),
                        forecast=round(e.forecast, 4),
                        model_version=out.model_version,
                        computed_at_ms=computed,
                        contributions=[
                            {
                                "feature": c.feature,
                                "value": c.value,
                                "log_effect": round(c.log_effect, 5),
                                "relative_effect": round(c.relative_effect, 5),
                            }
                            for c in e.top(10)
                        ],
                    )
                await self.store.write(records, summary)
                hist = flat.get("same_hour_last_week") or flat.get("rolling_avg_7d")
                if hist is not None:
                    offset = feats.get("utc_offset_hours") or 0.0
                    await self.store.write_historical(
                        t.meta.region_id, t.product_type, hour_of_week(now, offset), float(hist)
                    )
                self._last[key] = now
                self.consecutive_misses[key] = 0
                metrics.FORECAST_REFRESH.labels("ok").inc()
                return "ok"
            except Exception:  # noqa: BLE001 -- one region failing never stops the others
                metrics.FORECAST_REFRESH.labels("error").inc()
                log.exception(
                    "forecast_refresh_failed",
                    region_id=t.meta.region_id,
                    product_type=t.product_type,
                )
                return "error"

    async def run_cycle(self, now: float | None = None) -> dict[str, int]:
        now = now if now is not None else self._clock()
        results = await asyncio.gather(*(self.refresh_one(t, now) for t in self.due(now)))
        counts: dict[str, int] = {}
        for r in results:
            counts[r] = counts.get(r, 0) + 1
        if counts.get("ok"):
            metrics.FORECAST_REFRESH_LAST.set(now)
        return counts

    async def run_forever(self, stop: asyncio.Event, tick_seconds: float = 5.0) -> None:
        while not stop.is_set():
            try:
                await self.run_cycle()
            except Exception:  # noqa: BLE001
                log.exception("forecast_refresh_cycle_failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), tick_seconds)
