"""Experiment configuration (issue #15). Stored in PostgreSQL ``ab_test_configs``.

An experiment tests ALGORITHM PARAMETERS (curve, steepness, weights, damping, elasticity...)
on a segment of traffic. It never touches the safety bounds on the pricing rule -- min/max
multiplier, regulatory cap, min/max price -- so every arm is held to the same limits.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field, replace

from src.pricing.models import AlgorithmParams

STATUSES = ("draft", "running", "paused", "completed")
TRANSITIONS = {
    "draft": {"running"},
    "running": {"paused", "completed"},
    "paused": {"running", "completed"},
    "completed": set(),
}
METRICS = ("conversion_rate", "click_through_rate", "revenue_per_exposure")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{2,63}$")
CONTROL = "control"


@dataclass(frozen=True)
class Variant:
    name: str
    weight: float  # percent of enrolled traffic; all variants sum to 100
    params: dict = field(default_factory=dict)  # AlgorithmParams overrides ({} for control)
    description: str = ""


@dataclass(frozen=True)
class MetricsConfig:
    primary: str = "conversion_rate"
    guardrails: tuple[str, ...] = ("revenue_per_exposure",)
    alpha: float = 0.05
    power: float = 0.8
    mde: float = 0.02  # minimum detectable effect on the primary metric (absolute)
    min_samples_per_variant: int = 1000  # exposures; below it the report says "insufficient data"

    def __post_init__(self) -> None:
        if self.primary not in METRICS or any(g not in METRICS for g in self.guardrails):
            raise ValueError(f"metrics must be among {METRICS}")
        if not 0 < self.alpha < 0.5 or not 0.5 <= self.power < 1 or self.mde <= 0:
            raise ValueError("need 0 < alpha < 0.5, 0.5 <= power < 1, mde > 0")
        if self.min_samples_per_variant < 1:
            raise ValueError("min_samples_per_variant must be >= 1")

    @classmethod
    def from_dict(cls, d: dict | None) -> MetricsConfig:
        d = dict(d or {})
        if "guardrails" in d:
            d["guardrails"] = tuple(d["guardrails"])
        return cls(**d)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["guardrails"] = list(self.guardrails)
        return d


@dataclass(frozen=True)
class Experiment:
    experiment_id: str
    name: str
    variants: tuple[Variant, ...]
    created_by: str
    status: str = "draft"
    region_ids: tuple[str, ...] | None = None  # None = every region
    product_types: tuple[str, ...] | None = None
    traffic_pct: float = 100.0  # share of eligible subjects enrolled (rest see control pricing)
    salt: str = ""
    hypothesis: str = ""
    metrics: MetricsConfig = field(default_factory=MetricsConfig)
    start_at: float | None = None  # epoch seconds
    end_at: float | None = None

    def __post_init__(self) -> None:
        if not ID_RE.match(self.experiment_id):
            raise ValueError("experiment_id: 3-64 chars of a-z, 0-9, '_' or '-'")
        if self.status not in STATUSES:
            raise ValueError(f"status must be one of {STATUSES}")
        names = [v.name for v in self.variants]
        if len(names) < 2 or len(set(names)) != len(names):
            raise ValueError("need at least two uniquely named variants")
        if CONTROL not in names:
            raise ValueError("one variant must be named 'control'")
        if (
            any(v.weight < 0 for v in self.variants)
            or abs(sum(v.weight for v in self.variants) - 100) > 1e-6
        ):
            raise ValueError("variant weights must be >= 0 and sum to 100")
        for v in self.variants:
            if v.name == CONTROL and v.params:
                raise ValueError("the control variant runs the rule's own parameters: no params")
            try:
                AlgorithmParams().merged(v.params)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"variant {v.name}: {exc}") from exc
        if not 0 < self.traffic_pct <= 100:
            raise ValueError("traffic_pct must be in (0, 100]")
        if self.start_at is not None and self.end_at is not None and self.end_at <= self.start_at:
            raise ValueError("end_at must be after start_at")

    def variant(self, name: str) -> Variant:
        return next(v for v in self.variants if v.name == name)

    def targets(self, region_id: str, product_type: str) -> bool:
        return (self.region_ids is None or region_id in self.region_ids) and (
            self.product_types is None or product_type in self.product_types
        )

    def overlaps(self, other: Experiment) -> bool:
        def inter(a, b):
            return a is None or b is None or bool(set(a) & set(b))

        return inter(self.region_ids, other.region_ids) and inter(
            self.product_types, other.product_types
        )

    def live(self, now: float) -> bool:
        return (
            self.status == "running"
            and (self.start_at is None or now >= self.start_at)
            and (self.end_at is None or now < self.end_at)
        )

    def with_(self, **changes) -> Experiment:
        return replace(self, **changes)

    def to_dict(self) -> dict:
        return {
            "experiment_id": self.experiment_id,
            "name": self.name,
            "status": self.status,
            "variants": [asdict(v) for v in self.variants],
            "region_ids": list(self.region_ids) if self.region_ids is not None else None,
            "product_types": list(self.product_types) if self.product_types is not None else None,
            "traffic_pct": self.traffic_pct,
            "salt": self.salt,
            "hypothesis": self.hypothesis,
            "metrics": self.metrics.to_dict(),
            "start_at": self.start_at,
            "end_at": self.end_at,
            "created_by": self.created_by,
        }

    @classmethod
    def from_dict(cls, d: dict) -> Experiment:
        d = dict(d)
        d["variants"] = tuple(Variant(**v) for v in d["variants"])
        for k in ("region_ids", "product_types"):
            if d.get(k) is not None:
                d[k] = tuple(d[k])
        d["metrics"] = MetricsConfig.from_dict(d.get("metrics"))
        known = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass(frozen=True)
class Assignment:
    experiment_id: str
    variant: str
    params: dict  # AlgorithmParams overrides applied on top of the rule's parameters
