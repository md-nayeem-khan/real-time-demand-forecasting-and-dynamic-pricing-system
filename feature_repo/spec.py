"""Feast view specification derived from config/features/feature_groups.yaml.

Pure Python (no `feast` import) so it is unit-tested everywhere; `definitions.py` turns these
specs into Feast objects. One YAML registry -> Flink writer, online reader, quality monitor,
training pipeline *and* Feast: a feature cannot exist in one and not the others.

Division of labour (see docs/feature-store.md):
  * Flink writes the sub-minute windowed features straight to Redis (needs streaming latency,
    which Feast materialisation -- a batch job -- cannot provide).
  * Feast owns the registry and the OFFLINE store: point-in-time-correct joins for training
    (``get_historical_features``), plus batch materialisation of the slow-changing views
    (`historical`, `region_static`) to its own Redis namespace.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from src.features.registry import FeatureRegistry, get_registry

ENTITY_KEY = "region_product"  # "<region_id>:<product_type>"
TIMESTAMP_FIELD = "event_timestamp"
OFFLINE_DIR = Path("data/feast")

# Slow-changing, batch-materialised views (everything else is streaming-fed by Flink)
BATCH_MATERIALISED = {"historical", "region_static"}

# Features that are never stored: pure functions of the request time / of other features.
# They are computed on demand by src/features/engineering.py, identically at training and serving.
REQUEST_TIME_FEATURES = [
    "hour_of_day", "minute_of_hour", "day_of_week", "is_weekend", "is_peak_hour", "is_holiday",
    "hour_sin", "hour_cos", "dow_sin", "dow_cos",
]  # fmt: skip
DERIVED_FEATURES = ["supply_demand_ratio"]

REGION_STATIC_FEATURES = {
    "latitude": "float",
    "longitude": "float",
    "region_tier": "int",
    "utc_offset_hours": "float",
}
REGION_STATIC_TTL_SECONDS = 30 * 24 * 3600


@dataclass(frozen=True)
class ViewSpec:
    name: str
    ttl_seconds: int
    features: dict[str, str]  # name -> "int" | "float"
    description: str = ""
    tags: dict[str, str] = field(default_factory=dict)

    @property
    def source_path(self) -> Path:
        return OFFLINE_DIR / f"{self.name}.parquet"


def build_view_specs(registry: FeatureRegistry | None = None) -> list[ViewSpec]:
    registry = registry or get_registry()
    specs = [
        ViewSpec(
            name=g.name,
            ttl_seconds=g.ttl_seconds,
            features={f.name: f.dtype for f in g.features.values()},
            description=g.description,
            tags={
                "source": g.source,
                "online_path": "batch" if g.name in BATCH_MATERIALISED else "flink",
                "max_staleness_seconds": str(g.max_staleness_seconds),
            },
        )
        for g in registry.groups.values()
    ]
    specs.append(
        ViewSpec(
            name="region_static",
            ttl_seconds=REGION_STATIC_TTL_SECONDS,
            features=dict(REGION_STATIC_FEATURES),
            description="Region geography/tier from config/regions.yaml (PostgreSQL in prod)",
            tags={"source": "postgres", "online_path": "batch"},
        )
    )
    return specs


def covered_features(specs: list[ViewSpec]) -> set[str]:
    return (
        {f for s in specs for f in s.features} | set(REQUEST_TIME_FEATURES) | set(DERIVED_FEATURES)
    )
