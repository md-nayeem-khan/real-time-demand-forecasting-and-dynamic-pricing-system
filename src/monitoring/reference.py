"""Drift references shipped inside every model version directory.

    python -m src.monitoring.reference --version v1      # backfill a version published before #12

Two files sit next to ``model.onnx`` (they are not covered by the manifest sha256, which pins the
executable model only):

* ``feature_reference.json``    -- per-feature quantile bins of the TRAINING inputs
                                   (copied from artifacts/training, written by src/ml/pipeline.py)
* ``prediction_reference.json`` -- per-region quantile bins of the model's own 5-minute forecasts
                                   on the held-out tail of the training dataset, plus ``_all``

The monitor compares live inputs/outputs against these with PSI. Keeping them per version
matters: a retrained model has a new reference, and comparing v2's predictions with v1's would
report drift that is just the model change.
"""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

import numpy as np

from src.features.quality.drift import FeatureReference, build_reference, load_profile

PREDICTION_REFERENCE = "prediction_reference.json"
FEATURE_REFERENCE = "feature_reference.json"
REFERENCE_HORIZON = 5  # the horizon pricing reads by default (PRICING_DEFAULT_HORIZON)
ALL_REGIONS = "_all"


def build_prediction_reference(
    df, predict, features: list[str], horizons: list[int], tail_frac: float = 0.3, bins: int = 10
) -> dict[str, FeatureReference]:
    """``predict(X float32) -> (n, len(horizons))`` in demand units (LoadedModel.predict)."""
    h_idx = horizons.index(REFERENCE_HORIZON) if REFERENCE_HORIZON in horizons else 0
    df = df.sort_values(["region_id", "ts"])
    pos = df.groupby("region_id").cumcount()
    size = df.groupby("region_id")["ts"].transform("size")
    tail = df[pos >= (size * (1 - tail_frac)).astype(int)]  # the most recent rows of each region
    X = tail[features].to_numpy(np.float32)
    preds = np.concatenate([predict(X[i : i + 4096])[:, h_idx] for i in range(0, len(X), 4096)])
    out = {ALL_REGIONS: build_reference(preds, bins)}
    for region, idx in tail.groupby("region_id").indices.items():
        try:
            out[str(region)] = build_reference(preds[idx], bins)
        except ValueError:  # too few rows for this region: it falls back to _all
            continue
    return out


def save(profile: dict[str, FeatureReference], path: Path) -> None:
    path.write_text(json.dumps({k: vars(v) for k, v in profile.items()}, indent=2), "utf-8")


def write_references(version_dir: Path, training_dir: Path, model=None) -> dict[str, int]:
    """Write both references into ``version_dir``. ``model`` defaults to loading the version."""
    import pandas as pd

    from src.inference.model_store import load_version

    feat_src = training_dir / FEATURE_REFERENCE
    if feat_src.exists():
        shutil.copy2(feat_src, version_dir / FEATURE_REFERENCE)
    model = model or load_version(version_dir)
    df = pd.read_parquet(training_dir / "dataset.parquet")
    pred = build_prediction_reference(df, model.predict, model.features, model.horizons)
    save(pred, version_dir / PREDICTION_REFERENCE)
    return {
        "prediction_regions": len(pred),
        "features": len(load_profile(version_dir / FEATURE_REFERENCE)),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--version", required=True)
    ap.add_argument("--registry", default="artifacts/models", help="local registry directory")
    ap.add_argument("--training-dir", default="artifacts/training")
    a = ap.parse_args(argv)
    d = Path(a.registry) / a.version
    if not (d / "manifest.json").exists():
        raise SystemExit(f"{d} is not a published model version")
    print(json.dumps({"version": a.version, **write_references(d, Path(a.training_dir))}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
