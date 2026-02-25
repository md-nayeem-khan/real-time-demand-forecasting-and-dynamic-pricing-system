"""Inference engine: routing -> cache -> micro-batched ONNX -> intervals, with a hard deadline.

Transport-agnostic (the gRPC servicer in ``server.py`` is a thin adapter), so it is unit-tested
without a network and reused in-process by the forecast refresher.

Per request:
1. route to a model version (pinned > A/B arm > canary split > champion)       -- rollout.py
2. prediction cache (version + exact feature vector) -- the refresher re-asks for regions whose
   features did not change since the last cycle; a cache hit is ~1 us instead of a model call
3. micro-batched ``session.run`` under ``timeout`` (default 50 ms): a request that cannot be
   answered in time fails fast with ``InferenceTimeout`` instead of queueing behind a backlog
4. per-horizon prediction interval + confidence
5. outcome recorded for the canary health check; a sample of champion requests is shadow-scored
   on the canary (off the response path) to measure divergence
"""

from __future__ import annotations

import asyncio
import math
import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field

import numpy as np

from src.common import metrics
from src.common.logging import get_logger
from src.common.ttl_cache import TTLCache
from src.inference.batcher import MicroBatcher
from src.inference.model_store import LoadedModel, ModelRepository
from src.inference.rollout import RolloutController
from src.inference.shap import DEFAULT_EXPLAIN_HORIZON, Explanation

log = get_logger(__name__)
Z90 = 1.6448536269514722  # two-sided 90% interval


class InferenceTimeout(TimeoutError):
    pass


@dataclass(frozen=True)
class PredictInput:
    region_id: str
    product_type: str
    features: dict[str, float | None]
    routing_key: str = ""
    model_version: str | None = None
    explain: bool = False
    bypass_cache: bool = False


@dataclass(frozen=True)
class HorizonForecast:
    horizon_minutes: int
    demand: float
    lower: float
    upper: float
    confidence: float


@dataclass
class PredictOutput:
    forecasts: list[HorizonForecast]
    model_version: str
    variant: str
    cached: bool
    latency_ms: float
    explanation: Explanation | None = None
    extra: dict = field(default_factory=dict)

    def horizon(self, h: int) -> HorizonForecast:
        return min(self.forecasts, key=lambda f: abs(f.horizon_minutes - h))


def interval(demand: float, mape: float | None) -> tuple[float, float, float]:
    """~90% interval for a count forecast: Poisson noise (var = mu) plus the model's own error
    (sd ~ validation MAPE x mu, added in quadrature). Confidence = 1 - relative half-width, so a
    stable, well-modelled region scores near 1 and a thin, noisy one near 0."""
    mu = max(float(demand), 0.0)
    model_sd = (mape if mape is not None else 0.15) * mu
    sd = math.sqrt(mu + model_sd**2)
    half = Z90 * sd
    conf = 1.0 - half / max(mu, 1.0)
    return max(0.0, mu - half), mu + half, float(min(1.0, max(0.0, conf)))


class InferenceEngine:
    def __init__(
        self,
        repo: ModelRepository,
        rollout: RolloutController,
        *,
        timeout: float = 0.050,
        max_batch: int = 32,
        max_wait: float = 0.002,
        cache: TTLCache | None = None,
        shadow_sample_rate: float = 0.2,
        offload: bool = False,  # 1-2 ms batches: inline beats a thread hop (measured, see docs)
        rng: random.Random | None = None,
        clock: Callable[[], float] = time.perf_counter,
    ):
        self.repo = repo
        self.rollout = rollout
        self.timeout = timeout
        self.max_batch = max_batch
        self.max_wait = max_wait
        self.cache = cache if cache is not None else TTLCache(50_000, ttl_seconds=30.0)
        self.shadow_sample_rate = shadow_sample_rate
        self.offload = offload
        self._rng = rng or random.Random()
        self._clock = clock
        self._batchers: dict[str, MicroBatcher] = {}
        self._shadow_tasks: set[asyncio.Task] = set()

    # ---------------------------------------------------------------- model access
    async def model(self, version: str) -> LoadedModel:
        if self.repo.is_loaded(version):
            return self.repo.get(version)
        return await asyncio.to_thread(self.repo.get, version)

    def _batcher(self, model: LoadedModel) -> MicroBatcher:
        b = self._batchers.get(model.version)
        if b is None:
            b = MicroBatcher(
                model.predict,
                max_batch=self.max_batch,
                max_wait=self.max_wait,
                label=model.version,
                offload=self.offload,
            )
            self._batchers[model.version] = b
        return b

    async def warm(self) -> list[str]:
        """Load every version the rollout routes to (startup + after each state change)."""
        versions = sorted(self.rollout.state.routed_versions())
        self.repo.pin(set(versions))
        loaded = []
        for v in versions:
            try:
                m = await self.model(v)
                await asyncio.to_thread(self._warm_explainer, m)
                loaded.append(v)
            except Exception:  # noqa: BLE001 -- a missing old version must not block the champion
                log.exception("model_warm_failed", model_version=v)
        return loaded

    @staticmethod
    def _warm_explainer(m: LoadedModel) -> None:
        # Load the native trees AND run one explanation: XGBoost's first predict initialises its
        # thread pool (~1 s); that must not land on the first refresher cycle.
        if m.explainer is not None:
            m.explainer.explain_row(np.zeros(len(m.features), dtype=np.float32))

    async def close(self) -> None:
        for b in self._batchers.values():
            await b.stop()
        for t in list(self._shadow_tasks):
            t.cancel()

    # ---------------------------------------------------------------- predict
    @staticmethod
    def _cache_key(version: str, row: np.ndarray) -> tuple:
        return (version, row.tobytes())

    def _build(self, model: LoadedModel, raw: np.ndarray) -> list[HorizonForecast]:
        out = []
        for i, h in enumerate(model.horizons):
            lo, hi, conf = interval(float(raw[i]), model.manifest.val_mape.get(h))
            out.append(HorizonForecast(h, float(raw[i]), lo, hi, conf))
        return out

    async def _run(self, model: LoadedModel, row: np.ndarray, timeout: float) -> np.ndarray:
        try:
            return await asyncio.wait_for(self._batcher(model).submit(row), timeout)
        except TimeoutError as exc:
            raise InferenceTimeout(f"inference exceeded {timeout * 1000:.0f} ms") from exc

    async def predict(self, req: PredictInput, timeout: float | None = None) -> PredictOutput:
        start = self._clock()
        budget = self.timeout if timeout is None else min(timeout, self.timeout)
        version, variant = self.rollout.route(
            req.routing_key or f"{req.region_id}:{req.product_type}", req.model_version
        )
        ok = False
        try:
            model = await self.model(version)
            row = model.vectorize(req.features)
            key = self._cache_key(version, row)
            raw = None if req.bypass_cache else self.cache.get(key)
            cached = raw is not None
            metrics.INFERENCE_CACHE.labels("hit" if cached else "miss").inc()
            if raw is None:
                remaining = budget - (self._clock() - start)
                if remaining <= 0:
                    raise InferenceTimeout("deadline already exceeded before inference")
                raw = await self._run(model, row, remaining)
                self.cache.set(key, raw)
            explanation = None
            if req.explain and model.explainer is not None:
                explanation = await asyncio.to_thread(
                    model.explainer.explain_row, row, DEFAULT_EXPLAIN_HORIZON
                )
            ok = True
        except InferenceTimeout:
            metrics.INFERENCE_REQUESTS.labels(version, variant, "timeout").inc()
            raise
        except Exception:
            metrics.INFERENCE_REQUESTS.labels(version, variant, "error").inc()
            raise
        finally:
            elapsed = self._clock() - start
            self.rollout.record(version, ok, elapsed)
            metrics.INFERENCE_REQUEST_LATENCY.labels(version, variant).observe(elapsed)
        metrics.INFERENCE_REQUESTS.labels(version, variant, "cached" if cached else "ok").inc()
        self._maybe_shadow(variant, row, raw, model)
        return PredictOutput(
            forecasts=self._build(model, raw),
            model_version=version,
            variant=variant,
            cached=cached,
            latency_ms=round(elapsed * 1000, 3),
            explanation=explanation,
        )

    async def predict_many(self, reqs: list[PredictInput], timeout: float | None = None) -> list:
        """Concurrent predictions; each element is a PredictOutput or the exception it raised."""
        return await asyncio.gather(
            *(self.predict(r, timeout) for r in reqs), return_exceptions=True
        )

    # ---------------------------------------------------------------- shadow scoring
    def _maybe_shadow(
        self, variant: str, row: np.ndarray, served: np.ndarray, model: LoadedModel
    ) -> None:
        target = self.rollout.shadow_target(variant)
        if not target or self._rng.random() >= self.shadow_sample_rate:
            return
        task = asyncio.get_running_loop().create_task(self._shadow(target, row, served, model))
        self._shadow_tasks.add(task)
        task.add_done_callback(self._shadow_tasks.discard)

    async def _shadow(
        self, version: str, row: np.ndarray, served: np.ndarray, champ: LoadedModel
    ) -> None:
        try:
            canary = await self.model(version)
            if canary.features != champ.features:
                row = canary.vectorize(dict(zip(champ.features, row.tolist(), strict=True)))
            out = await self._run(canary, row, self.timeout * 4)  # shadow is not latency critical
            common = [h for h in canary.horizons if h in champ.horizons]
            diffs = [
                abs(out[canary.horizons.index(h)] - served[champ.horizons.index(h)])
                / max(abs(float(served[champ.horizons.index(h)])), 1.0)
                for h in common
            ]
            if diffs:
                self.rollout.record_divergence(version, float(np.mean(diffs)))
        except Exception:  # noqa: BLE001 -- shadow scoring never affects serving
            log.debug("shadow_score_failed", model_version=version, exc_info=True)
