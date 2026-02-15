"""Build Feast offline sources, register the repo and materialise the batch views to Redis.

    python scripts/feast_materialize.py --artifacts artifacts/model        # from a training run's dataset.parquet
    python scripts/feast_materialize.py --synthetic                         # quick local demo data

Requires `pip install -r requirements-feast.txt` (Python 3.11 image; not part of the base venv).
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from feature_repo.spec import (  # noqa: E402
    ENTITY_KEY,
    OFFLINE_DIR,
    TIMESTAMP_FIELD,
    ViewSpec,
    build_view_specs,
)


def offline_frames(
    dataset: pd.DataFrame, specs: list[ViewSpec], product: str
) -> dict[str, pd.DataFrame]:
    """Slice the training dataset (columns = MODEL_FEATURES) into one parquet per Feast view."""
    base = pd.DataFrame(
        {
            ENTITY_KEY: dataset["region_id"].astype(str) + ":" + product,
            TIMESTAMP_FIELD: pd.to_datetime(dataset["ts"], utc=True),
        }
    )
    out = {}
    for spec in specs:
        cols = [c for c in spec.features if c in dataset.columns]
        if cols:
            out[spec.name] = pd.concat([base, dataset[cols].reset_index(drop=True)], axis=1)
    return out


def load_dataset(args: argparse.Namespace) -> pd.DataFrame:
    if args.synthetic:
        from src.features.regions import load_region_rows, load_regions
        from src.ml.config import TrainConfig
        from src.ml.data.etl import run_etl
        from src.ml.data.synthetic import generate_demand

        cfg = TrainConfig()
        raw = generate_demand(load_region_rows(), days=14, seed=cfg.seed)
        splits, _ = run_etl(raw, load_regions(), cfg.horizons)
        return pd.concat([splits.train, splits.val, splits.test])
    return pd.read_parquet(Path(args.artifacts) / "dataset.parquet")


def main() -> int:
    ap = argparse.ArgumentParser()
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--artifacts", help="training artifact dir containing dataset.parquet")
    src.add_argument("--synthetic", action="store_true")
    ap.add_argument("--product", default="standard_ride")
    ap.add_argument("--no-materialize", action="store_true", help="only write sources + apply")
    args = ap.parse_args()

    from feast import FeatureStore  # imported late: only needed with requirements-feast.txt

    specs = build_view_specs()
    frames = offline_frames(load_dataset(args), specs, args.product)
    (ROOT / OFFLINE_DIR).mkdir(parents=True, exist_ok=True)
    for name, frame in frames.items():
        frame.to_parquet(ROOT / OFFLINE_DIR / f"{name}.parquet", index=False)
        print(f"offline source {name}: {len(frame):,} rows")

    from feature_repo import definitions as d

    store = FeatureStore(repo_path=str(ROOT / "feature_repo"))
    store.apply([d.region_product, *d.feature_views, d.demand_forecast_v1])
    if not args.no_materialize:
        batch = [v for v in d.feature_views if v.tags.get("online_path") == "batch"]
        store.materialize_incremental(
            end_date=datetime.now(UTC), feature_views=[v.name for v in batch]
        )
        print("materialised:", ", ".join(v.name for v in batch))
    return 0


if __name__ == "__main__":
    sys.exit(main())
