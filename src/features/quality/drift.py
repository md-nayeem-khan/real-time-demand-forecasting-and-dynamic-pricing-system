"""Distribution drift: PSI against a training-time reference profile."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np

EPS = 1e-4
PSI_WARN, PSI_ALERT = (
    0.10,
    0.25,
)  # industry-standard bands: <0.1 stable, 0.1-0.25 shifting, >0.25 drifted


@dataclass(frozen=True)
class FeatureReference:
    edges: list[float]  # interior bin edges (quantiles of the training data)
    proportions: list[float]  # training mass per bin (len(edges)+1)
    median: float
    mad: float  # median absolute deviation
    n: int


def build_reference(values, bins: int = 10) -> FeatureReference:
    v = np.asarray([x for x in values if x is not None and np.isfinite(x)], dtype="float64")
    if v.size < bins * 5:
        raise ValueError(f"need >= {bins * 5} observations to build a reference, got {v.size}")
    edges = np.unique(np.quantile(v, np.linspace(0, 1, bins + 1)[1:-1]))
    props = np.bincount(np.searchsorted(edges, v, side="right"), minlength=len(edges) + 1) / v.size
    med = float(np.median(v))
    return FeatureReference(
        edges.tolist(), props.tolist(), med, float(np.median(np.abs(v - med))), int(v.size)
    )


def build_reference_profile(df, features: list[str], bins: int = 10) -> dict[str, FeatureReference]:
    out = {}
    for f in features:
        if f in df:
            try:
                out[f] = build_reference(df[f].to_numpy(), bins)
            except ValueError:
                continue
    return out


def psi(ref: FeatureReference, current_values) -> float:
    v = np.asarray([x for x in current_values if x is not None and np.isfinite(x)], dtype="float64")
    if v.size == 0:
        return 0.0
    counts = np.bincount(
        np.searchsorted(np.asarray(ref.edges), v, side="right"), minlength=len(ref.proportions)
    )
    return psi_from_counts(ref, counts)


def psi_from_counts(ref: FeatureReference, counts) -> float:
    """PSI from per-bin counts already bucketed on ``ref.edges`` (rolling-window monitors keep
    counts, not raw values)."""
    counts = np.asarray(counts, dtype="float64")
    total = counts.sum()
    if total == 0:
        return 0.0
    r = np.clip(np.asarray(ref.proportions), EPS, None)
    c = np.clip(counts / total, EPS, None)
    return float(np.sum((c - r) * np.log(c / r)))


def save_profile(profile: dict[str, FeatureReference], path: Path | str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(
        json.dumps({k: vars(v) for k, v in profile.items()}, indent=2), encoding="utf-8"
    )


def load_profile(path: Path | str) -> dict[str, FeatureReference]:
    p = Path(path)
    if not p.exists():
        return {}
    return {k: FeatureReference(**v) for k, v in json.loads(p.read_text(encoding="utf-8")).items()}
