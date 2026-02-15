"""Typed view over config/features/feature_groups.yaml (+ invariants)."""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import yaml

DEFAULT_REGISTRY_FILE = (
    Path(__file__).resolve().parents[2] / "config" / "features" / "feature_groups.yaml"
)


@dataclass(frozen=True)
class FeatureSpec:
    name: str
    group: str
    dtype: str  # int | float
    min: float | None = None
    max: float | None = None

    def parse(self, raw):
        if raw is None or raw == "":
            return None
        return int(float(raw)) if self.dtype == "int" else float(raw)


@dataclass(frozen=True)
class GroupSpec:
    name: str
    description: str
    source: str
    emit_interval_seconds: int
    watermark_seconds: int
    ttl_seconds: int
    max_staleness_seconds: int
    features: dict[str, FeatureSpec] = field(default_factory=dict)


class RegistryError(ValueError):
    pass


class FeatureRegistry:
    def __init__(self, groups: dict[str, GroupSpec], product_types: list[str]):
        self.groups = groups
        self.product_types = product_types
        self._by_feature = {f.name: f for g in groups.values() for f in g.features.values()}
        self._validate()

    def _validate(self) -> None:
        seen: dict[str, str] = {}
        for g in self.groups.values():
            if g.ttl_seconds < g.emit_interval_seconds + g.watermark_seconds:
                raise RegistryError(
                    f"{g.name}: ttl {g.ttl_seconds}s < emit {g.emit_interval_seconds}s + watermark "
                    f"{g.watermark_seconds}s -- features would expire between updates"
                )
            if g.max_staleness_seconds < g.emit_interval_seconds:
                raise RegistryError(
                    f"{g.name}: max_staleness below emit interval would alert constantly"
                )
            for f in g.features:
                if f in seen:
                    raise RegistryError(f"feature {f} defined in both {seen[f]} and {g.name}")
                seen[f] = g.name

    def feature(self, name: str) -> FeatureSpec:
        return self._by_feature[name]

    def all_features(self) -> list[FeatureSpec]:
        return list(self._by_feature.values())

    def group_of(self, feature: str) -> str:
        return self._by_feature[feature].group

    @staticmethod
    def key(region_id: str, product_type: str, group: str) -> str:
        # {region} is the cluster hash tag: all groups of a region share one slot
        return f"features:{{{region_id}}}:{product_type}:{group}"


def load_registry(path: Path | str = DEFAULT_REGISTRY_FILE) -> FeatureRegistry:
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    groups: dict[str, GroupSpec] = {}
    for name, g in raw["groups"].items():
        feats = {
            fname: FeatureSpec(fname, name, f["dtype"], f.get("min"), f.get("max"))
            for fname, f in g["features"].items()
        }
        groups[name] = GroupSpec(
            name=name,
            description=g.get("description", ""),
            source=g["source"],
            emit_interval_seconds=int(g["emit_interval_seconds"]),
            watermark_seconds=int(g.get("watermark_seconds", 0)),
            ttl_seconds=int(g["ttl_seconds"]),
            max_staleness_seconds=int(g["max_staleness_seconds"]),
            features=feats,
        )
    return FeatureRegistry(
        groups, raw.get("region_defaults", {}).get("product_types", ["standard_ride"])
    )


@lru_cache
def get_registry() -> FeatureRegistry:
    return load_registry()
