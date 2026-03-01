"""Pricing engine: one place that turns (region, product, time) into a price (issues #13, #14, #20).

Request flow (architecture/data-flow.md, "Real-time pricing request"):

1. resolve rules from the in-pod rule cache: rule, live override, seasonal base-price factor
2. experiment assignment (hash of the subject id; never a price input itself)
3. price cache: L1 in-process (30 s) -> L2 Redis (60 s +-10%) -> single-flight compute.
   The key includes the experiment arm, the rule-set fingerprint and the live override id, so an
   admin change or kill switch bypasses every cached price at once (FR-9: < 5 s)
4. compute, with the forecast and supply reads in parallel:
     forecast ladder  fresh_forecast -> last_known_good (<= 10 min) -> historical_average
                      -> static_base_price           (each step marks the answer degraded)
     supply features  missing / stale -> supply factor neutral (degraded, never surge on a guess)
   factors -> composite -> damping (shared state per arm) -> constraints -> override -> price
5. per request: new request / quote id, quote stored (FR-8), decision cached for explain(),
   audit record published asynchronously (every served price, cache hits included)

Errors: only when even the static tier cannot price (no rule at all) does AllTiersFailed reach
the caller, which answers 503 PRICING_UNAVAILABLE.
"""

from __future__ import annotations

import asyncio
import random
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Protocol
from zoneinfo import ZoneInfo

from src.common import metrics
from src.common.logging import get_logger
from src.common.ttl_cache import SingleFlight, TTLCache
from src.forecast.store import FORECAST_TTL_S, ForecastRecord, ForecastStore, hour_of_week
from src.ml.config import HORIZONS_MIN
from src.pricing import algorithm as alg
from src.pricing.audit import AuditPublisher
from src.pricing.explain import explain as explain_text
from src.pricing.explain import shap_top
from src.pricing.models import PriceDecision
from src.pricing.rules import ResolvedRules, RuleCache
from src.pricing.state import DecisionCache, NeighborIndex, Quote, QuoteStore, SurgeStateStore
from src.resilience import AllTiersFailed, Guards, Tier, run_chain

log = get_logger(__name__)
LKG_MAX_AGE_S = (
    600  # config/resilience.yaml degradation.forecast_store.last_known_good_max_age_seconds
)
LKG_CONFIDENCE_FACTOR = 0.8
HISTORICAL_CONFIDENCE = 0.3
QUOTE_TOLERANCE = 0.05  # FR-8: an expired quote is honoured if the re-quote is within +5%
CONTROL_ARM = "control"


class InvalidRequest(ValueError):
    pass


class ExplainUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class PriceRequest:
    region_id: str
    product_type: str
    subject_hash: str | None = None  # hashed user id: experiment bucketing ONLY
    horizon_minutes: int | None = None
    at: float | None = None  # epoch seconds; None = now
    request_id: str | None = None
    explain: bool = False


@dataclass(frozen=True)
class ForecastView:
    tier: str
    demand: float | None
    demand_score: float | None
    confidence: float
    model_version: str | None = None
    snapshot_ref: str | None = None

    @classmethod
    def of(cls, rec: ForecastRecord, tier: str, confidence_factor: float = 1.0) -> ForecastView:
        return cls(
            tier,
            rec.demand,
            rec.demand_score,
            round(rec.confidence * confidence_factor, 4),
            rec.model_version,
            f"forecast:{rec.region_id}:{rec.product_type}:{rec.horizon_minutes}@{rec.computed_at_ms}",
        )


@dataclass(frozen=True)
class SupplyView:
    available: float | None = None
    event_score: float | None = None
    weather_temp: float | None = None
    stale: bool = False  # supply group older than its max staleness: treated as unknown


class FeatureReader(Protocol):
    async def read(self, region_id: str, product_type: str) -> SupplyView: ...


class FeatureStoreUnavailable(ConnectionError):
    pass


class OnlineFeatureReader:
    """Adapter over the (sync, Redis Cluster) OnlineFeatureStore.

    With a ``factory`` the store is built on first use, not at boot: constructing a RedisCluster
    client connects to it, and the API must start (degraded: supply factor neutral) while the
    feature store is down (found by the chaos drill, issue #21). While the cluster is unreachable
    a failed build is retried at most every ``retry_seconds``, and only one thread tries at a
    time; every other read fails fast instead of piling up in the thread pool.
    """

    GROUPS = ["supply_realtime", "external"]

    def __init__(
        self,
        store,
        registry,
        factory: Callable[[], object] | None = None,
        retry_seconds: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        if store is None and factory is None:
            raise ValueError("store or factory required")
        self.store = store
        self.registry = registry
        self.factory = factory
        self.retry_seconds = retry_seconds
        self.clock = clock
        self._lock = threading.Lock()
        self._failed_at: float | None = None

    def _get_store(self):
        if self.store is not None:
            return self.store
        if self._failed_at is not None and self.clock() - self._failed_at < self.retry_seconds:
            raise FeatureStoreUnavailable("feature store unreachable (retrying later)")
        if not self._lock.acquire(blocking=False):
            raise FeatureStoreUnavailable("feature store connection in progress")
        try:
            if self.store is None:
                try:
                    self.store = self.factory()
                    self._failed_at = None
                    log.info("feature_store_connected")
                except Exception:
                    self._failed_at = self.clock()
                    raise
            return self.store
        finally:
            self._lock.release()

    def _read(self, region_id: str, product_type: str) -> SupplyView:
        vec = self._get_store().read(region_id, product_type, self.GROUPS)
        stale = set(vec.stale_groups(self.registry))
        supply = vec.groups.get("supply_realtime")
        external = vec.groups.get("external")
        ext = external.values if external is not None and "external" not in stale else {}
        return SupplyView(
            available=(
                supply.values.get("available_drivers")
                if supply is not None and "supply_realtime" not in stale
                else None
            ),
            event_score=ext.get("event_score"),
            weather_temp=ext.get("weather_temp"),
            stale="supply_realtime" in stale,
        )

    async def read(self, region_id: str, product_type: str) -> SupplyView:
        return await asyncio.to_thread(self._read, region_id, product_type)


class Assigner(Protocol):
    def assign(self, region_id: str, product_type: str, subject_hash: str, now: float): ...


@dataclass(frozen=True)
class QuoteCheck:
    status: str  # valid | honoured | reconfirm | unknown
    price: float | None
    quote: Quote | None
    decision: PriceDecision | None = None  # the re-quote, when one was needed


class PriceCache:
    def __init__(
        self,
        *,
        l1_entries: int = 10_000,
        l1_ttl: float = 30.0,
        l2_ttl: float = 60.0,
        redis=None,
        guard=None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.l1: TTLCache[tuple, PriceDecision] = TTLCache(
            l1_entries, l1_ttl, jitter=0.1, clock=clock
        )
        self.l2_ttl = l2_ttl
        self.redis = redis
        self.guard = guard
        self.flight: SingleFlight[tuple, PriceDecision] = SingleFlight()

    @staticmethod
    def l2_key(key: tuple) -> str:
        return "price:" + ":".join(str(k) for k in key)

    async def _l2_get(self, key: tuple) -> PriceDecision | None:
        if self.redis is None:
            return None
        import json

        try:
            fn = lambda: self.redis.get(self.l2_key(key))  # noqa: E731
            raw = await (self.guard.call(fn) if self.guard else fn())
        except Exception:  # noqa: BLE001 -- cache policy: compute uncached
            metrics.PRICE_CACHE.labels("l2", "error").inc()
            return None
        metrics.PRICE_CACHE.labels("l2", "hit" if raw else "miss").inc()
        return PriceDecision.from_dict(json.loads(raw)) if raw else None

    async def _l2_set(self, key: tuple, d: PriceDecision) -> None:
        if self.redis is None:
            return
        import json

        ttl = max(
            1, int(self.l2_ttl * random.uniform(0.9, 1.1))
        )  # nosec B311 -- jitter, not crypto
        try:
            payload = json.dumps(d.to_dict(), separators=(",", ":"))
            fn = lambda: self.redis.set(self.l2_key(key), payload, ex=ttl)  # noqa: E731
            await (self.guard.call(fn) if self.guard else fn())
        except Exception:  # noqa: BLE001
            metrics.PRICE_CACHE.labels("l2", "error").inc()

    async def get_or_compute(
        self, key: tuple, compute: Callable[[], Awaitable[PriceDecision]]
    ) -> tuple[PriceDecision, str]:
        """Returns (decision template, source): l1 | l2 | shared | computed."""
        hit = self.l1.get(key)
        if hit is not None:
            metrics.PRICE_CACHE.labels("l1", "hit").inc()
            return hit, "l1"
        metrics.PRICE_CACHE.labels("l1", "miss").inc()

        async def fill() -> tuple[PriceDecision, str]:
            d = await self._l2_get(key)
            if d is not None:
                self.l1.set(key, d)
                return d, "l2"
            d = await compute()
            self.l1.set(key, d)
            await self._l2_set(key, d)
            return d, "computed"

        (d, source), shared = await self.flight.do(key, fill)
        if shared:
            metrics.PRICE_CACHE.labels("singleflight", "shared").inc()
            return d, "shared"
        return d, source

    def clear(self) -> None:
        self.l1.clear()


class PricingEngine:
    def __init__(
        self,
        rules: RuleCache,
        *,
        forecasts: ForecastStore | None = None,
        features: FeatureReader | None = None,
        guards: Guards | None = None,
        surge_state: SurgeStateStore | None = None,
        neighbors: NeighborIndex | None = None,
        quotes: QuoteStore | None = None,
        decisions: DecisionCache | None = None,
        cache: PriceCache | None = None,
        audit: AuditPublisher | None = None,
        archive=None,  # ClickHouseDecisionArchive
        experiments: Assigner | None = None,
        exposures=None,  # src.experiments.events.EventCollector
        timezones: dict[str, str] | None = None,
        products: set[str] | None = None,
        default_horizon: int = 5,
        quote_ttl_seconds: int = 120,
        clock: Callable[[], float] = time.time,
    ):
        self.rules = rules
        self.forecasts = forecasts
        self.features = features
        self.guards = guards or Guards()
        self.surge_state = surge_state or SurgeStateStore()
        self.neighbors = neighbors
        self.quotes = quotes or QuoteStore()
        self.decisions = decisions or DecisionCache()
        self.cache = cache or PriceCache()
        self.audit = audit
        self.archive = archive
        self.experiments = experiments
        self.exposures = exposures
        self.timezones = timezones or {}
        self.products = products
        if default_horizon not in HORIZONS_MIN:
            raise ValueError(f"default horizon must be one of {HORIZONS_MIN}")
        self.default_horizon = default_horizon
        self.quote_ttl = quote_ttl_seconds
        self.clock = clock
        self._tz: dict[str, ZoneInfo] = {}

    # ------------------------------------------------------------------------------ validation
    def _validate(self, req: PriceRequest) -> int:
        if self.timezones and req.region_id not in self.timezones:
            raise InvalidRequest(f"unknown region '{req.region_id}'")
        if self.products is not None and req.product_type not in self.products:
            raise InvalidRequest(f"unknown product type '{req.product_type}'")
        h = req.horizon_minutes or self.default_horizon
        if h not in HORIZONS_MIN:
            raise InvalidRequest(f"horizon_minutes must be one of {HORIZONS_MIN}")
        return h

    def _local(self, region_id: str, now: float) -> datetime:
        tz = self._tz.get(region_id)
        if tz is None:
            tz = self._tz[region_id] = ZoneInfo(self.timezones.get(region_id, "UTC"))
        return datetime.fromtimestamp(now, tz)

    def _assign(self, req: PriceRequest, now: float):
        if self.experiments is None or not req.subject_hash:
            return None
        try:
            return self.experiments.assign(req.region_id, req.product_type, req.subject_hash, now)
        except Exception as exc:  # noqa: BLE001 -- an experiment bug must never break pricing
            log.warning("experiment_assign_failed", error=str(exc)[:200])
            return None

    # ------------------------------------------------------------------------------ public API
    async def compute(self, req: PriceRequest) -> PriceDecision:
        h = self._validate(req)
        now = req.at if req.at is not None else self.clock()
        await self.rules.ensure_loaded()
        local = self._local(req.region_id, now)
        resolved = self.rules.resolve(req.region_id, req.product_type, local, now)
        assignment = self._assign(req, now)
        arm = f"{assignment.experiment_id}:{assignment.variant}" if assignment else CONTROL_ARM
        key = (
            req.region_id,
            req.product_type,
            h,
            arm,
            self.rules.fingerprint,
            resolved.override.id if resolved.override else "-",
        )
        decide = lambda: self._decide(  # noqa: E731
            req.region_id, req.product_type, h, now, local, resolved, assignment, arm
        )
        if req.at is not None:  # explicit time = what-if / replay pricing: never from the cache
            template, source = await decide(), "computed"
        else:
            template, source = await self.cache.get_or_compute(key, decide)
        cached = source != "computed"
        now_ms = int(now * 1000)
        d = replace(
            template,
            request_id=req.request_id or str(uuid.uuid4()),
            quote_id=str(uuid.uuid4()),
            decided_at_ms=now_ms,
            valid_until_ms=now_ms + self.quote_ttl * 1000,
            cached=cached,
            factors=dict(template.factors),
            contributions=dict(template.contributions),
            constraints_applied=list(template.constraints_applied),
            shap=list(template.shap),
            degraded_reasons=list(template.degraded_reasons),
        )
        if req.explain:
            d.explanation = explain_text(d)
        await self._record(d)
        return d

    async def _record(self, d: PriceDecision) -> None:
        q = Quote(
            d.quote_id, d.request_id, d.region_id, d.product_type, d.price, d.currency,
            d.surge_multiplier, d.decided_at_ms, d.valid_until_ms, d.experiment_id, d.variant,
        )  # fmt: skip
        await asyncio.gather(self.quotes.put(q), self.decisions.put(d))
        if self.audit is not None:
            self.audit.publish(d)
        if d.experiment_id and self.exposures is not None:
            self.exposures.exposure(d)  # in-memory counter, flushed in the background
        metrics.PRICING_DECISIONS.labels(d.region_id, d.forecast_tier, str(d.cached).lower()).inc()
        metrics.SURGE_MULTIPLIER.labels(d.region_id).observe(d.surge_multiplier)
        for reason in d.degraded_reasons:
            metrics.PRICING_DEGRADED.labels(reason).inc()

    async def explain(self, request_id: str) -> PriceDecision | None:
        d = await self.decisions.fetch(request_id)
        if d is None and self.archive is not None:
            try:
                d = await self.archive.fetch(request_id)
            except Exception as exc:  # noqa: BLE001
                raise ExplainUnavailable(f"decision archive unavailable: {exc}") from exc
        if d is not None and not d.explanation:
            d.explanation = explain_text(d)
        return d

    async def confirm_quote(self, quote_id: str, subject_hash: str | None = None) -> QuoteCheck:
        """FR-8. Valid quote -> its price. Expired (still known) -> re-quote: honoured at
        min(original, new) when the new price is within +5%, otherwise the rider must reconfirm."""
        now = self.clock()
        q = await self.quotes.fetch(quote_id)
        if q is None:
            return QuoteCheck("unknown", None, None)
        if not q.expired(now):
            return QuoteCheck("valid", q.price, q)
        fresh = await self.compute(PriceRequest(q.region_id, q.product_type, subject_hash))
        if fresh.price <= q.price * (1 + QUOTE_TOLERANCE):
            return QuoteCheck("honoured", min(q.price, fresh.price), q, fresh)
        return QuoteCheck("reconfirm", fresh.price, q, fresh)

    # ------------------------------------------------------------------------------ compute
    def _forecast_tiers(
        self, region_id: str, product_type: str, h: int, now: float, local: datetime
    ):
        guard = self.guards["forecast_store"]
        store = self.forecasts

        async def fresh():
            if store is None:
                return None
            rec = await guard.call(lambda: store.get(region_id, product_type, h))
            if rec is None or rec.age_seconds(now) > FORECAST_TTL_S:
                return None
            return ForecastView.of(rec, "fresh_forecast")

        async def last_known_good():
            if store is None:
                return None
            recs = await guard.call(lambda: store.last_known_good(region_id, product_type))
            rec = next((r for r in recs if r.horizon_minutes == h), None)
            if rec is None or rec.age_seconds(now) > LKG_MAX_AGE_S:
                return None
            return ForecastView.of(rec, "last_known_good", LKG_CONFIDENCE_FACTOR)

        async def historical_average():
            if store is None:
                return None
            offset = local.utcoffset().total_seconds() / 3600 if local.utcoffset() else 0.0
            how = hour_of_week(now, offset)
            v = await guard.call(lambda: store.historical(region_id, product_type, how))
            if v is None:
                return None
            # by definition this IS normal demand for the hour: demand score 1, demand factor 0
            return ForecastView("historical_average", v, 1.0, HISTORICAL_CONFIDENCE)

        async def static_base_price():
            return ForecastView("static_base_price", None, None, 0.0)

        return [
            Tier("fresh_forecast", fresh, degraded=False),
            Tier("last_known_good", last_known_good),
            Tier("historical_average", historical_average),
            Tier("static_base_price", static_base_price),
        ]

    async def _supply(self, region_id: str, product_type: str) -> tuple[SupplyView, str | None]:
        if self.features is None:
            return SupplyView(), "supply_unavailable"
        try:
            view = await self.guards["feature_store"].call(
                lambda: self.features.read(region_id, product_type)
            )
        except Exception as exc:  # noqa: BLE001 -- policy: supply factor neutral, degraded
            log.debug("supply_read_failed", region=region_id, error=str(exc)[:120])
            return SupplyView(), "supply_unavailable"
        if view.stale:
            return view, "supply_stale"
        if view.available is None:
            return view, "supply_unavailable"
        return view, None

    async def _neighbor_max(self, region_id: str, product_type: str, arm: str) -> float | None:
        if self.neighbors is None or arm != CONTROL_ARM:
            return None
        try:
            return await self.neighbors.neighbor_max(region_id, product_type)
        except Exception:  # noqa: BLE001 -- parity is best effort
            return None

    async def _shap(self, region_id: str, product_type: str) -> list[dict]:
        if self.forecasts is None:
            return []
        try:
            summary = await self.guards["forecast_store"].call(
                lambda: self.forecasts.explain(region_id, product_type)
            )
        except Exception:  # noqa: BLE001 -- explanations are optional
            return []
        return shap_top(summary)

    async def _decide(
        self,
        region_id: str,
        product_type: str,
        h: int,
        now: float,
        local: datetime,
        resolved: ResolvedRules,
        assignment,
        arm: str,
    ) -> PriceDecision:
        rule = resolved.rule
        p = rule.params.merged(assignment.params) if assignment is not None else rule.params
        # An arm without parameter changes (the control arm) IS standard pricing: it shares the
        # standard damping state and feeds neighbour parity, so control users see exactly the
        # price everyone else sees. Only treatment arms keep their own damping trajectory.
        state_arm = arm if assignment is not None and assignment.params else CONTROL_ARM

        fc_result, (supply, supply_issue), neighbor_max, shap = await asyncio.gather(
            run_chain("forecast", self._forecast_tiers(region_id, product_type, h, now, local)),
            self._supply(region_id, product_type),
            self._neighbor_max(region_id, product_type, state_arm),
            self._shap(region_id, product_type),
        )
        fc: ForecastView = fc_result.value
        applied: list[str] = []
        reasons: list[str] = []
        if fc_result.degraded:
            reasons.append(f"forecast_{fc.tier}")
        if resolved.degraded:
            reasons.append("rules_fallback")

        if fc.tier == "static_base_price":
            f = dict.fromkeys(("demand", "supply", "time", "event", "weather"), 0.0)
            raw, contributions = 1.0, dict.fromkeys(f, 0.0)
            applied.append("static_base_price")
        else:
            inputs = alg.SurgeInputs(
                demand_score=fc.demand_score,
                forecast_demand=fc.demand,
                available_drivers=supply.available,
                local_hour=local.hour,
                event_score=supply.event_score,
                weather_temp=supply.weather_temp,
            )
            f, supply_known = alg.factors(inputs, p)
            if not supply_known and supply_issue:
                reasons.append(supply_issue)
            raw, contributions = alg.composite(f, p.weights)

        state = await self.surge_state.load(region_id, product_type, state_arm)
        damped, new_state, damp_applied = alg.damp(raw, state, now, p)
        applied += damp_applied
        constrained = alg.constrain(damped, rule, p, neighbor_max)
        applied += constrained.applied
        multiplier = constrained.multiplier
        if resolved.override is not None:
            ov = alg.apply_override(multiplier, rule, resolved.override)
            multiplier = ov.multiplier
            applied += ov.applied
        multiplier = round(multiplier, 4)
        # the next interval is damped from what was actually SERVED (incl. overrides): lifting a
        # freeze during a surge ramps up at +0.3x/min instead of jumping
        await self.surge_state.save(
            region_id,
            product_type,
            state_arm,
            alg.SurgeState(new_state.interval_start, multiplier, new_state.previous),
        )
        if self.neighbors is not None and state_arm == CONTROL_ARM:
            await self.neighbors.publish(region_id, product_type, multiplier)

        price, price_applied = alg.final_price(resolved.base_price, multiplier, rule)
        applied += price_applied
        for c in applied:
            metrics.PRICING_CONSTRAINTS.labels(c).inc()

        now_ms = int(now * 1000)
        return PriceDecision(
            request_id="",
            quote_id="",
            region_id=region_id,
            product_type=product_type,
            price=price,
            base_price=resolved.base_price,
            surge_multiplier=multiplier,
            raw_multiplier=round(raw, 4),
            demand_score=round(fc.demand_score, 4) if fc.demand_score is not None else None,
            confidence=fc.confidence,
            factors={k: round(v, 4) for k, v in f.items()},
            contributions={k: round(v, 4) for k, v in contributions.items()},
            constraints_applied=applied,
            currency=rule.currency,
            decided_at_ms=now_ms,
            valid_until_ms=now_ms + self.quote_ttl * 1000,
            horizon_minutes=h,
            forecast_tier=fc.tier,
            degraded=bool(reasons),
            model_version=fc.model_version,
            rule_id=rule.id,
            rule_version=rule.version if rule.id is not None else None,
            experiment_id=assignment.experiment_id if assignment is not None else None,
            variant=assignment.variant if assignment is not None else None,
            override_id=resolved.override.id if resolved.override is not None else None,
            feature_snapshot_ref=fc.snapshot_ref,
            forecast_demand=round(fc.demand, 4) if fc.demand is not None else None,
            supply_available=supply.available,
            shap=shap,
            degraded_reasons=reasons,
        )

    # ------------------------------------------------------------------------------ lifecycle
    async def start(self, stop: asyncio.Event | None = None) -> list[asyncio.Task]:
        await self.rules.ensure_loaded()
        tasks = []
        if stop is not None:
            tasks.append(asyncio.create_task(self.rules.run_forever(stop), name="rule-cache"))
        if self.audit is not None:
            self.audit.start()
        return tasks

    async def close(self) -> None:
        if self.audit is not None:
            await self.audit.close()


__all__ = [
    "AllTiersFailed",
    "ExplainUnavailable",
    "ForecastView",
    "InvalidRequest",
    "OnlineFeatureReader",
    "PriceCache",
    "PriceRequest",
    "PricingEngine",
    "QuoteCheck",
    "SupplyView",
]
