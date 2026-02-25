"""Forecast store: the contract between the forecast refresher (writer) and the pricing API (reader).

Pre-computed forecasts are the reason the pricing request path never runs a model
(docs/architecture/data-flow.md, SA-1). Keys (standalone Redis, REDIS_URL)::

    forecast:{region}:{product}:{h}        JSON ForecastRecord          EX 180  (3 missed 60s cycles)
    forecast_explain:{region}:{product}    JSON SHAP summary (h=5)      EX 180
    forecast_lkg:{region}:{product}        JSON all horizons            EX 900  (fallback tier 1, <=10 min)
    forecast_hist:{region}:{product}       HASH hour_of_week -> demand  EX 8d   (fallback tier 2)

Pure redis/json: importable by the API image, which has no ML dependencies.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field

FORECAST_TTL_S = 180
LKG_TTL_S = 900
HIST_TTL_S = 8 * 24 * 3600


def _k(kind: str, region_id: str, product_type: str, h: int | None = None) -> str:
    return f"{kind}:{region_id}:{product_type}" + (f":{h}" if h is not None else "")


@dataclass
class ForecastRecord:
    region_id: str
    product_type: str
    horizon_minutes: int
    demand: float
    lower: float
    upper: float
    confidence: float
    baseline: (
        float | None
    )  # "normal" demand for this region/time (rolling 7d avg): demand score = demand / baseline
    model_version: str
    variant: str
    computed_at_ms: int
    # End (exclusive, epoch ms) of the last complete 1-minute demand window the features describe.
    # The forecast for horizon h targets the minute starting at as_of_ms + (h - 1) * 60s: the
    # model monitor joins on that minute to measure online accuracy (issue #12).
    as_of_ms: int | None = None

    def target_minute(self) -> int | None:
        """Epoch-minute index of the minute this forecast predicts."""
        if self.as_of_ms is None:
            return None
        return self.as_of_ms // 60_000 - 1 + self.horizon_minutes

    def age_seconds(self, now: float | None = None) -> float:
        return max(0.0, (now if now is not None else time.time()) - self.computed_at_ms / 1000.0)

    @property
    def demand_score(self) -> float | None:
        if self.baseline is None or self.baseline <= 0:
            return None
        return self.demand / self.baseline

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: str | bytes) -> ForecastRecord:
        return cls(**json.loads(raw))


@dataclass
class ExplainSummary:
    horizon: int
    base_demand: float
    forecast: float
    model_version: str
    computed_at_ms: int
    contributions: list[dict] = field(
        default_factory=list
    )  # {feature, value, log_effect, relative_effect}

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: str | bytes) -> ExplainSummary:
        return cls(**json.loads(raw))


def hour_of_week(ts: float, utc_offset_hours: float = 0.0) -> int:
    t = time.gmtime(ts + utc_offset_hours * 3600)
    return t.tm_wday * 24 + t.tm_hour


class ForecastStore:
    """Async (redis.asyncio) reader/writer."""

    def __init__(self, redis):
        self.r = redis

    # ------------------------------------------------------------------ writes (refresher)
    async def write(
        self,
        records: list[ForecastRecord],
        explain: ExplainSummary | None = None,
        ttl: int = FORECAST_TTL_S,
    ) -> None:
        if not records:
            return
        region, product = records[0].region_id, records[0].product_type
        pipe = self.r.pipeline(transaction=False)
        for rec in records:
            pipe.set(_k("forecast", region, product, rec.horizon_minutes), rec.to_json(), ex=ttl)
        pipe.set(
            _k("forecast_lkg", region, product),
            json.dumps([asdict(r) for r in records], separators=(",", ":")),
            ex=LKG_TTL_S,
        )
        if explain is not None:
            pipe.set(_k("forecast_explain", region, product), explain.to_json(), ex=ttl)
        await pipe.execute()

    async def write_historical(
        self, region_id: str, product_type: str, how: int, demand: float
    ) -> None:
        key = _k("forecast_hist", region_id, product_type)
        pipe = self.r.pipeline(transaction=False)
        pipe.hset(key, str(how), repr(float(demand)))
        pipe.expire(key, HIST_TTL_S)
        await pipe.execute()

    # ------------------------------------------------------------------ reads (pricing API)
    async def get(self, region_id: str, product_type: str, horizon: int) -> ForecastRecord | None:
        raw = await self.r.get(_k("forecast", region_id, product_type, horizon))
        return ForecastRecord.from_json(raw) if raw else None

    async def get_many(
        self, region_id: str, product_type: str, horizons: list[int]
    ) -> list[ForecastRecord]:
        raws = await self.r.mget([_k("forecast", region_id, product_type, h) for h in horizons])
        return [ForecastRecord.from_json(r) for r in raws if r]

    async def last_known_good(self, region_id: str, product_type: str) -> list[ForecastRecord]:
        raw = await self.r.get(_k("forecast_lkg", region_id, product_type))
        return [ForecastRecord(**d) for d in json.loads(raw)] if raw else []

    async def historical(self, region_id: str, product_type: str, how: int) -> float | None:
        raw = await self.r.hget(_k("forecast_hist", region_id, product_type), str(how))
        return float(raw) if raw is not None else None

    async def explain(self, region_id: str, product_type: str) -> ExplainSummary | None:
        raw = await self.r.get(_k("forecast_explain", region_id, product_type))
        return ExplainSummary.from_json(raw) if raw else None
