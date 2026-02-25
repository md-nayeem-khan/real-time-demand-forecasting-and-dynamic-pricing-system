"""Pricing domain types shared by the engine, rule store, API and audit trail (#13, #14).

Pure dataclasses (no pandas / ML deps): the API image imports these.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime

CURVES = ("sigmoid", "linear", "exponential")
# Signed, 0-centred adjustment per local hour (docs: peak +0.2, overnight -0.1).
DEFAULT_TIME_ADJUSTMENTS: dict[int, float] = {
    **{h: -0.1 for h in (0, 1, 2, 3, 4, 5)},
    **{h: 0.2 for h in (7, 8, 17, 18)},
    **{h: 0.1 for h in (6, 9, 16, 19)},
}
DEFAULT_WEIGHTS = {"demand": 0.8, "supply": 0.5, "time": 0.2, "event": 0.3, "weather": 0.1}


@dataclass(frozen=True)
class AlgorithmParams:
    """Tunable surge-algorithm parameters. Stored in pricing_rules.params; an experiment variant
    may override any of them (never the safety bounds, which stay on the rule)."""

    curve: str = "sigmoid"  # demand-factor curve: sigmoid | linear | exponential
    k: float = 3.0  # curve steepness
    d0: float = 1.0  # demand score at which the demand factor is 0 ("normal" demand)
    supply_target_ratio: float = 1.0  # forecast demand / available drivers considered balanced
    max_step_up: float = 0.3  # damping: max multiplier increase per interval (FR-4)
    max_step_down: float = 0.2
    hysteresis: float = 0.05  # ignore changes smaller than this
    interval_seconds: float = 60.0
    elasticity: float | None = None  # price elasticity of conversion (> 0), e.g. 0.6
    min_conversion: float | None = None  # relative conversion floor, e.g. 0.6 -> cap m^-e >= 0.6
    weights: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_WEIGHTS))
    time_adjustments: dict[int, float] = field(
        default_factory=lambda: dict(DEFAULT_TIME_ADJUSTMENTS)
    )

    def __post_init__(self) -> None:
        if self.curve not in CURVES:
            raise ValueError(f"curve must be one of {CURVES}")
        if self.k <= 0 or self.d0 <= 0 or self.supply_target_ratio <= 0:
            raise ValueError("k, d0 and supply_target_ratio must be > 0")
        if self.max_step_up < 0 or self.max_step_down < 0 or self.hysteresis < 0:
            raise ValueError("damping steps and hysteresis must be >= 0")
        if self.elasticity is not None and self.elasticity <= 0:
            raise ValueError("elasticity must be > 0")
        if self.min_conversion is not None and not 0 < self.min_conversion < 1:
            raise ValueError("min_conversion must be in (0, 1)")

    @classmethod
    def from_dict(cls, d: dict | None) -> AlgorithmParams:
        d = dict(d or {})
        if "weights" in d:
            d["weights"] = {**DEFAULT_WEIGHTS, **{k: float(v) for k, v in d["weights"].items()}}
        if "time_adjustments" in d:
            d["time_adjustments"] = {int(h): float(v) for h, v in d["time_adjustments"].items()}
        known = set(cls.__dataclass_fields__)
        unknown = set(d) - known
        if unknown:
            raise ValueError(f"unknown algorithm parameters: {sorted(unknown)}")
        return cls(**d)

    def merged(self, overrides: dict | None) -> AlgorithmParams:
        """Apply experiment-variant overrides on top (weights merge key by key)."""
        if not overrides:
            return self
        base = self.to_dict()
        for k, v in overrides.items():
            if k == "weights":
                base["weights"] = {**base["weights"], **v}
            else:
                base[k] = v
        return AlgorithmParams.from_dict(base)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["time_adjustments"] = {str(h): v for h, v in self.time_adjustments.items()}
        return d


@dataclass(frozen=True)
class PricingRule:
    region_id: str
    product_type: str
    base_price: float
    min_multiplier: float = 0.8
    max_multiplier: float = 3.0
    regulatory_cap: float | None = None  # jurisdiction cap: overrides max_multiplier when lower
    min_price: float | None = None
    max_price: float | None = None
    rounding_increment: float = 0.25
    currency: str = "USD"
    params: AlgorithmParams = field(default_factory=AlgorithmParams)
    effective_date: date = date(2025, 1, 1)
    expires_date: date | None = None
    id: int | None = None
    version: int = 1
    created_by: str = "system"
    updated_by: str | None = None

    def __post_init__(self) -> None:
        if self.base_price <= 0:
            raise ValueError("base_price must be > 0")
        if not 0 < self.min_multiplier <= self.max_multiplier <= 10:
            raise ValueError("need 0 < min_multiplier <= max_multiplier <= 10")
        if self.regulatory_cap is not None and self.regulatory_cap < 1:
            raise ValueError("regulatory_cap must be >= 1")
        both = self.min_price is not None and self.max_price is not None
        if both and not 0 < self.min_price <= self.max_price:
            raise ValueError("need 0 < min_price <= max_price")
        if self.rounding_increment <= 0:
            raise ValueError("rounding_increment must be > 0")
        if self.expires_date is not None and self.expires_date <= self.effective_date:
            raise ValueError("expires_date must be after effective_date")

    @property
    def effective_max(self) -> float:
        cap = self.max_multiplier
        if self.regulatory_cap is not None:
            cap = min(cap, self.regulatory_cap)
        return cap

    def active_on(self, day: date) -> bool:
        return self.effective_date <= day and (self.expires_date is None or day < self.expires_date)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["params"] = self.params.to_dict()
        d["effective_date"] = self.effective_date.isoformat()
        d["expires_date"] = self.expires_date.isoformat() if self.expires_date else None
        return d

    @classmethod
    def from_dict(cls, d: dict) -> PricingRule:
        d = dict(d)
        d["params"] = AlgorithmParams.from_dict(d.get("params"))
        for k in ("effective_date", "expires_date"):
            if isinstance(d.get(k), str):
                d[k] = date.fromisoformat(d[k])
        for k in ("base_price", "min_multiplier", "max_multiplier", "rounding_increment"):
            if d.get(k) is not None:
                d[k] = float(d[k])
        for k in ("regulatory_cap", "min_price", "max_price"):
            if d.get(k) is not None:
                d[k] = float(d[k])
        known = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in d.items() if k in known})

    def with_(self, **changes) -> PricingRule:
        return replace(self, **changes)


@dataclass(frozen=True)
class SeasonalAdjustment:
    name: str
    start_date: date
    end_date: date  # inclusive
    base_price_factor: float
    region_id: str | None = None  # None = every region
    product_type: str | None = None
    recurring_yearly: bool = False
    days_of_week: tuple[int, ...] | None = None  # 0 = Monday
    start_hour: int | None = None
    end_hour: int | None = None  # exclusive, may wrap midnight
    id: int | None = None
    version: int = 1
    active: bool = True

    def __post_init__(self) -> None:
        if self.end_date < self.start_date:
            raise ValueError("end_date before start_date")
        if not 0.5 <= self.base_price_factor <= 3:
            raise ValueError("base_price_factor must be within [0.5, 3]")
        if (self.start_hour is None) != (self.end_hour is None):
            raise ValueError("start_hour and end_hour go together")

    def applies(self, region_id: str, product_type: str, local: datetime) -> bool:
        if not self.active:
            return False
        if self.region_id not in (None, region_id) or self.product_type not in (None, product_type):
            return False
        d = local.date()
        if self.recurring_yearly:
            md, s, e = (
                (d.month, d.day),
                (self.start_date.month, self.start_date.day),
                (
                    self.end_date.month,
                    self.end_date.day,
                ),
            )
            in_range = s <= md <= e if s <= e else (md >= s or md <= e)  # wraps New Year
        else:
            in_range = self.start_date <= d <= self.end_date
        if not in_range:
            return False
        if self.days_of_week is not None and local.weekday() not in self.days_of_week:
            return False
        if self.start_hour is not None:
            h = local.hour
            s, e = self.start_hour, self.end_hour
            if not (s <= h < e if s < e else (h >= s or h < e)):
                return False
        return True


@dataclass(frozen=True)
class Override:
    """FR-9 manual control. Precedence: override > business rules > model output."""

    id: str
    scope: str  # global | region | region_product
    kind: str  # freeze (multiplier 1.0) | pin (fixed multiplier)
    reason: str
    requested_by: str
    expires_at: float  # epoch seconds
    region_id: str | None = None
    product_type: str | None = None
    multiplier: float | None = None
    approved_by: str | None = None
    status: str = "active"  # pending | active | revoked
    created_at: float = 0.0

    def __post_init__(self) -> None:
        if self.scope not in ("global", "region", "region_product"):
            raise ValueError("bad scope")
        if self.kind not in ("freeze", "pin"):
            raise ValueError("kind must be freeze or pin")
        if (self.kind == "pin") != (self.multiplier is not None):
            raise ValueError("a pin needs a multiplier; a freeze must not have one")
        if self.multiplier is not None and not 0.5 <= self.multiplier <= 10:
            raise ValueError("pinned multiplier must be within [0.5, 10]")
        if self.scope == "global" and (self.region_id or self.product_type):
            raise ValueError("a global override has no region / product")
        if self.scope != "global" and not self.region_id:
            raise ValueError("region_id required")
        if self.scope == "region" and self.product_type:
            raise ValueError("a region override applies to every product: no product_type")
        if self.scope == "region_product" and not self.product_type:
            raise ValueError("product_type required")

    def matches(self, region_id: str, product_type: str) -> bool:
        if self.scope == "global":
            return True
        if self.scope == "region":
            return self.region_id == region_id
        return self.region_id == region_id and self.product_type == product_type

    def live(self, now: float) -> bool:
        return self.status == "active" and now < self.expires_at

    @property
    def specificity(self) -> int:  # the most specific live override wins
        return {"global": 0, "region": 1, "region_product": 2}[self.scope]

    def effective_multiplier(self) -> float:
        return 1.0 if self.kind == "freeze" else float(self.multiplier)


@dataclass
class PriceDecision:
    request_id: str
    quote_id: str
    region_id: str
    product_type: str
    price: float
    base_price: float
    surge_multiplier: float
    raw_multiplier: float
    demand_score: float | None
    confidence: float
    factors: dict[str, float]  # signed factor values in [-1, 1]
    contributions: dict[str, float]  # weight x factor: the multiplier delta each factor caused
    constraints_applied: list[str]
    currency: str
    decided_at_ms: int
    valid_until_ms: int
    horizon_minutes: int
    forecast_tier: str  # fresh_forecast | last_known_good | historical_average | static_base_price
    degraded: bool
    model_version: str | None = None
    rule_id: int | None = None
    rule_version: int | None = None
    experiment_id: str | None = None
    variant: str | None = None
    override_id: str | None = None
    cached: bool = False
    feature_snapshot_ref: str | None = None
    forecast_demand: float | None = None
    supply_available: float | None = None
    explanation: str | None = None
    shap: list[dict] = field(default_factory=list)
    degraded_reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> PriceDecision:
        known = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in d.items() if k in known})
