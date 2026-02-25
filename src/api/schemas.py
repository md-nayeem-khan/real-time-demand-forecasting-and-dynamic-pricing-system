"""Request / response models of the public pricing API (issue #16). They ARE the OpenAPI spec:
FastAPI renders them at /docs (Swagger UI), /redoc and /openapi.json."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.pricing.models import PriceDecision

SLUG = r"^[a-z0-9][a-z0-9_-]{1,39}$"
Horizon = Literal[1, 5, 15, 30, 60]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")  # typos in a request are errors, not ignored fields


class ErrorBody(BaseModel):
    code: str = Field(examples=["PRICING_UNAVAILABLE"])
    message: str
    request_id: str | None = None
    details: list | dict | None = None


class ErrorResponse(BaseModel):
    error: ErrorBody


ERRORS = {
    400: {"model": ErrorResponse, "description": "Invalid request"},
    401: {"model": ErrorResponse, "description": "Missing / invalid / expired token"},
    403: {"model": ErrorResponse, "description": "Token lacks the required scope"},
    422: {"model": ErrorResponse, "description": "Request body failed validation"},
    429: {"model": ErrorResponse, "description": "Rate limited (see Retry-After)"},
}


# ------------------------------------------------------------------------------------ pricing
class PriceRequestIn(_In):
    region_id: str = Field(pattern=SLUG, examples=["sg-central"])
    product_type: str = Field(pattern=SLUG, examples=["standard_ride"])
    user_id: str | None = Field(
        default=None,
        max_length=128,
        description="Optional. Used ONLY for experiment assignment, after keyed hashing; never a"
        " price input and never stored in clear.",
    )
    horizon_minutes: Horizon | None = Field(
        default=None, description="Forecast horizon to price on (default 5)"
    )
    explain: bool = Field(default=False, description="Include the human-readable justification")


class PriceOut(BaseModel):
    request_id: str
    quote_id: str
    region_id: str
    product_type: str
    price: float
    currency: str
    base_price: float
    surge_multiplier: float
    demand_score: float | None
    confidence: float
    factors: dict[str, float] = Field(description="Signed factor values in [-1, 1]")
    constraints_applied: list[str]
    valid_until: datetime
    degraded: bool = Field(
        description="True when a fallback produced this price (still a valid price)"
    )
    degraded_reasons: list[str]
    fallback_tier: str
    model_version: str | None
    rule_version: int | None
    experiment_id: str | None = None
    variant: str | None = None
    cached: bool
    explanation: str | None = None

    @classmethod
    def of(cls, d: PriceDecision) -> PriceOut:
        return cls(
            request_id=d.request_id,
            quote_id=d.quote_id,
            region_id=d.region_id,
            product_type=d.product_type,
            price=d.price,
            currency=d.currency,
            base_price=d.base_price,
            surge_multiplier=d.surge_multiplier,
            demand_score=d.demand_score,
            confidence=d.confidence,
            factors=d.factors,
            constraints_applied=d.constraints_applied,
            valid_until=datetime.fromtimestamp(d.valid_until_ms / 1000, UTC),
            degraded=d.degraded,
            degraded_reasons=d.degraded_reasons,
            fallback_tier=d.forecast_tier,
            model_version=d.model_version,
            rule_version=d.rule_version,
            experiment_id=d.experiment_id,
            variant=d.variant,
            cached=d.cached,
            explanation=d.explanation,
        )


class BatchIn(_In):
    requests: list[PriceRequestIn] = Field(min_length=1)


class BatchItem(BaseModel):
    index: int
    ok: bool
    result: PriceOut | None = None
    error: ErrorBody | None = None


class BatchOut(BaseModel):
    results: list[BatchItem]


class ShapItem(BaseModel):
    feature: str
    value: float | int | str | None = None
    effect: float = Field(description="Relative effect on the forecast (+0.12 = +12%)")


class ExplainOut(BaseModel):
    request_id: str
    quote_id: str
    region_id: str
    product_type: str
    decided_at: datetime
    price: float
    currency: str
    base_price: float
    surge_multiplier: float
    raw_multiplier: float
    demand_score: float | None
    confidence: float
    factors: dict[str, float]
    contributions: dict[str, float] = Field(
        description="weight x factor: multiplier delta per factor"
    )
    constraints_applied: list[str]
    fallback_tier: str
    degraded: bool
    degraded_reasons: list[str]
    model_version: str | None
    rule_id: int | None
    rule_version: int | None
    experiment_id: str | None
    variant: str | None
    override_id: str | None
    explanation: str
    shap: list[ShapItem]

    @classmethod
    def of(cls, d: PriceDecision) -> ExplainOut:
        return cls(
            request_id=d.request_id, quote_id=d.quote_id, region_id=d.region_id, product_type=d.product_type,
            decided_at=datetime.fromtimestamp(d.decided_at_ms / 1000, UTC), price=d.price, currency=d.currency,
            base_price=d.base_price, surge_multiplier=d.surge_multiplier, raw_multiplier=d.raw_multiplier,
            demand_score=d.demand_score, confidence=d.confidence, factors=d.factors, contributions=d.contributions,
            constraints_applied=d.constraints_applied, fallback_tier=d.forecast_tier, degraded=d.degraded,
            degraded_reasons=d.degraded_reasons, model_version=d.model_version, rule_id=d.rule_id,
            rule_version=d.rule_version, experiment_id=d.experiment_id, variant=d.variant,
            override_id=d.override_id, explanation=d.explanation or "", shap=[ShapItem(**s) for s in d.shap],
        )  # fmt: skip


class QuoteConfirmOut(BaseModel):
    status: Literal["valid", "honoured", "reconfirm", "unknown"] = Field(
        description="valid: quote still valid; honoured: expired but re-price within +5%, quoted price"
        " kept; reconfirm: price moved > 5%, show the new price; unknown: no such quote"
    )
    quote_id: str
    price: float | None
    new_quote: PriceOut | None = None


class ExperimentEventIn(_In):
    quote_id: str = Field(min_length=8, max_length=64)
    event: Literal["impression", "click", "conversion"]
    revenue: float | None = Field(default=None, ge=0, description="Booking value (conversion only)")


class ExperimentEventOut(BaseModel):
    recorded: bool
    duplicate: bool = False


# ------------------------------------------------------------------------------------ forecast
class ForecastOut(BaseModel):
    region_id: str
    product_type: str
    horizon_minutes: int
    demand: float
    lower: float
    upper: float
    confidence: float
    demand_score: float | None
    model_version: str
    computed_at: datetime
    age_seconds: float
    source: Literal["fresh", "last_known_good"]


class MultiHorizonOut(BaseModel):
    region_id: str
    product_type: str
    forecasts: list[ForecastOut]
    missing_horizons: list[int]


# ------------------------------------------------------------------------------------ admin
class RuleIn(_In):
    region_id: str = Field(pattern=SLUG)
    product_type: str = Field(pattern=SLUG)
    base_price: float = Field(gt=0)
    min_multiplier: float = Field(default=0.8, gt=0, le=10)
    max_multiplier: float = Field(default=3.0, gt=0, le=10)
    regulatory_cap: float | None = Field(default=None, ge=1, le=10)
    min_price: float | None = Field(default=None, gt=0)
    max_price: float | None = Field(default=None, gt=0)
    rounding_increment: float = Field(default=0.25, gt=0)
    currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")
    params: dict = Field(
        default_factory=dict, description="Algorithm parameters (curve, k, d0, weights...)"
    )
    effective_date: date
    expires_date: date | None = None
    reason: str | None = Field(default=None, max_length=500)


class RulePatch(_In):
    expected_version: int = Field(
        ge=1, description="Optimistic concurrency: the version you edited"
    )
    base_price: float | None = Field(default=None, gt=0)
    min_multiplier: float | None = Field(default=None, gt=0, le=10)
    max_multiplier: float | None = Field(default=None, gt=0, le=10)
    regulatory_cap: float | None = Field(default=None, ge=1, le=10)
    min_price: float | None = Field(default=None, gt=0)
    max_price: float | None = Field(default=None, gt=0)
    rounding_increment: float | None = Field(default=None, gt=0)
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    params: dict | None = None
    effective_date: date | None = None
    expires_date: date | None = None
    reason: str | None = Field(default=None, max_length=500)


class RuleOut(BaseModel):
    id: int
    version: int
    region_id: str
    product_type: str
    base_price: float
    min_multiplier: float
    max_multiplier: float
    regulatory_cap: float | None
    min_price: float | None
    max_price: float | None
    rounding_increment: float
    currency: str
    params: dict
    effective_date: date
    expires_date: date | None
    created_by: str
    updated_by: str | None


class SeasonalIn(_In):
    name: str = Field(min_length=2, max_length=100)
    start_date: date
    end_date: date
    base_price_factor: float = Field(ge=0.5, le=3)
    region_id: str | None = Field(default=None, pattern=SLUG)
    product_type: str | None = Field(default=None, pattern=SLUG)
    recurring_yearly: bool = False
    days_of_week: list[int] | None = Field(default=None, description="0 = Monday")
    start_hour: int | None = Field(default=None, ge=0, le=23)
    end_hour: int | None = Field(default=None, ge=0, le=24)


class OverrideIn(_In):
    scope: Literal["global", "region", "region_product"]
    kind: Literal["freeze", "pin"] = Field(
        description="freeze = multiplier 1.0 (kill switch); pin = fixed multiplier"
    )
    region_id: str | None = Field(default=None, pattern=SLUG)
    product_type: str | None = Field(default=None, pattern=SLUG)
    multiplier: float | None = Field(default=None, ge=0.5, le=10)
    reason: str = Field(min_length=5, max_length=500)
    ttl_minutes: int = Field(default=24 * 60, ge=1, le=7 * 24 * 60)


class OverrideOut(BaseModel):
    id: str
    scope: str
    kind: str
    region_id: str | None
    product_type: str | None
    multiplier: float | None
    reason: str
    requested_by: str
    approved_by: str | None
    status: str
    created_at: datetime
    expires_at: datetime


class RevokeIn(_In):
    reason: str = Field(min_length=5, max_length=500)


class VariantIn(_In):
    name: str = Field(pattern=SLUG)
    weight: float = Field(ge=0, le=100)
    params: dict = Field(default_factory=dict)
    description: str = ""


class ExperimentIn(_In):
    experiment_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{2,63}$")
    name: str = Field(min_length=3, max_length=200)
    variants: list[VariantIn] = Field(min_length=2, max_length=5)
    region_ids: list[str] | None = None
    product_types: list[str] | None = None
    traffic_pct: float = Field(default=100.0, gt=0, le=100)
    hypothesis: str = Field(default="", max_length=2000)
    metrics: dict = Field(default_factory=dict)
    start_at: datetime | None = None
    end_at: datetime | None = None


class ExperimentPatch(_In):
    name: str | None = None
    variants: list[VariantIn] | None = None
    region_ids: list[str] | None = None
    product_types: list[str] | None = None
    traffic_pct: float | None = Field(default=None, gt=0, le=100)
    hypothesis: str | None = None
    metrics: dict | None = None
    start_at: datetime | None = None
    end_at: datetime | None = None


class TransitionIn(_In):
    reason: str | None = Field(default=None, max_length=500)


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "Bearer"
    expires_in: int
    refresh_token: str
    scope: str
