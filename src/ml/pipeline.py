"""End-to-end training pipeline.

    python -m src.ml.pipeline --source synthetic --days 21 --trials 15
    python -m src.ml.pipeline --source parquet --path s3://features/offline/minute.parquet
    python -m src.ml.pipeline --mlflow-uri http://localhost:5000

load -> ETL -> split -> Prophet decomposition -> tuned multi-horizon XGBoost -> test evaluation
-> MLflow run + registry (`candidate` alias).  Promotion to `champion` is the job of the
validation gate (issue #10: `python -m src.ml.validation.run`), never of training itself.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import time
from pathlib import Path

import pandas as pd

from src.features.engineering import MODEL_FEATURES
from src.features.quality.drift import build_reference_profile, save_profile
from src.features.regions import load_regions
from src.ml.config import TrainConfig
from src.ml.data.etl import CONTINUOUS_FOR_SCALING, Normalizer, run_etl
from src.ml.data.sources import load_raw
from src.ml.tracking import registry as tracking
from src.ml.training.prophet_trainer import ProphetDecomposer
from src.ml.training.xgb_trainer import evaluate, train_multi_horizon

PROPHET_FEATURES = ["prophet_trend", "prophet_daily", "prophet_weekly", "prophet_yhat"]


def fingerprint(df: pd.DataFrame) -> str:
    h = hashlib.sha256()
    h.update(f"{len(df)}|{df['ts'].min()}|{df['ts'].max()}|{df['region_id'].nunique()}".encode())
    h.update(pd.util.hash_pandas_object(df.head(1000), index=False).to_numpy().tobytes())
    return h.hexdigest()[:16]


def run_training(cfg: TrainConfig, raw: pd.DataFrame | None = None) -> dict:
    t0 = time.time()
    out = Path(cfg.artifact_dir)
    out.mkdir(parents=True, exist_ok=True)
    raw = raw if raw is not None else load_raw(cfg)
    regions = {r.region_id: r for r in load_regions()}

    splits, etl = run_etl(raw, regions, cfg.horizons, cfg.train_frac, cfg.val_frac)
    features = list(MODEL_FEATURES)

    # --- Prophet: fitted on TRAIN only; decomposition + interpretable baseline
    decomposer = ProphetDecomposer().fit(splits.train)
    prophet_metrics = decomposer.evaluate(splits.test)
    decomposer.save(out / "prophet")
    train, val, test = splits.train, splits.val, splits.test
    if cfg.use_prophet_features:
        train, val, test = (decomposer.add_features(d) for d in (train, val, test))
        features += PROPHET_FEATURES

    # --- normalisation (fit on train only) -- used by linear baselines; trees are scale-invariant
    if cfg.normalize:
        Normalizer(CONTINUOUS_FOR_SCALING).fit(train).save(out / "scaler.json")

    # --- reference distribution for the feature drift monitor (issue #7)
    save_profile(build_reference_profile(train, features), out / "feature_reference.json")

    model = train_multi_horizon(
        train,
        val,
        cfg.horizons,
        features,
        trials=cfg.tune_trials,
        stride=cfg.tune_stride,
        max_estimators=cfg.max_estimators,
        rounds=cfg.early_stopping_rounds,
        n_jobs=cfg.n_jobs,
        seed=cfg.seed,
    )
    pd.concat([train, val, test]).to_parquet(
        out / "dataset.parquet", index=False
    )  # input of validation / benchmarks
    test_metrics = evaluate(model, test)
    gate = {h: m["mape"] < cfg.target_mape for h, m in test_metrics.items()}

    report = {
        "horizons": cfg.horizons,
        "target_mape": cfg.target_mape,
        "test_metrics": {str(h): m for h, m in test_metrics.items()},
        "meets_target": {str(h): bool(v) for h, v in gate.items()},
        "all_horizons_meet_target": bool(all(gate.values())),
        "prophet": prophet_metrics,
        "etl": etl.as_dict(),
        "split_boundaries": splits.boundaries,
        "rows": {"train": len(train), "val": len(val), "test": len(test)},
        "duration_seconds": round(time.time() - t0, 1),
    }
    (out / "training_report.json").write_text(
        json.dumps(report, indent=2, default=str), encoding="utf-8"
    )

    tracking.configure(cfg.mlflow_uri, cfg.experiment)
    run_id, version = tracking.log_training_run(
        cfg,
        model,
        test_metrics,
        etl.as_dict(),
        prophet_metrics,
        out,
        splits.boundaries,
        fingerprint(raw),
    )
    report.update(mlflow_run_id=run_id, model_version=version)
    (out / "training_report.json").write_text(
        json.dumps(report, indent=2, default=str), encoding="utf-8"
    )
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--source", choices=["synthetic", "parquet", "clickhouse"], default="synthetic")
    ap.add_argument("--path")
    ap.add_argument("--days", type=int, default=21)
    ap.add_argument("--trials", type=int, default=15)
    ap.add_argument("--horizons", default="1,5,15,30,60")
    ap.add_argument("--mlflow-uri", default="sqlite:///mlruns/mlflow.db")
    ap.add_argument("--artifact-dir", default="artifacts/training")
    ap.add_argument("--prophet-features", action="store_true")
    ap.add_argument("--no-register", action="store_true")
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args(argv)
    cfg = TrainConfig(
        source=a.source,
        path=a.path,
        days=a.days,
        tune_trials=a.trials,
        horizons=[int(x) for x in a.horizons.split(",")],
        mlflow_uri=a.mlflow_uri,
        artifact_dir=a.artifact_dir,
        use_prophet_features=a.prophet_features,
        register=not a.no_register,
        seed=a.seed,
    )
    rep = run_training(cfg)
    print(
        json.dumps(
            {
                k: rep[k]
                for k in (
                    "test_metrics",
                    "meets_target",
                    "prophet",
                    "model_version",
                    "mlflow_run_id",
                )
            },
            indent=2,
            default=str,
        )
    )
    return 0 if rep["all_horizons_meet_target"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
