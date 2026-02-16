"""MLflow experiment tracking + model registry integration."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import mlflow
import mlflow.pyfunc
import pandas as pd
from mlflow import MlflowClient

from src.ml.config import MODEL_NAME


def configure(tracking_uri: str, experiment: str) -> None:
    mlflow.set_tracking_uri(tracking_uri)
    mlflow.set_experiment(experiment)
    if tracking_uri.startswith("http") and not os.getenv("MLFLOW_S3_ENDPOINT_URL"):
        pass  # artifacts proxied through the tracking server (--serve-artifacts): no S3 creds on clients


def git_sha() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], stderr=subprocess.DEVNULL, text=True
        ).strip()
    except Exception:  # noqa: BLE001
        return "unknown"


class ForecastBundle(mlflow.pyfunc.PythonModel):
    """All horizons as ONE registered model version: promote/rollback is atomic across horizons."""

    def load_context(self, context):
        from src.ml.training.xgb_trainer import MultiHorizonModel

        self.model = MultiHorizonModel.load(context.artifacts["models"])

    def predict(self, context, model_input: pd.DataFrame, params=None) -> pd.DataFrame:
        return self.model.predict(model_input)


def log_training_run(
    cfg,
    model,
    test_metrics: dict,
    etl_report: dict,
    extra_metrics: dict,
    artifact_dir: Path,
    splits_info: dict,
    data_fingerprint: str,
) -> tuple[str, str | None]:
    """Returns (run_id, registered model version or None)."""
    model_dir = model.save(artifact_dir / "models")
    with mlflow.start_run(run_name=f"train-{git_sha()}") as run:
        mlflow.set_tags(
            {
                "git_sha": git_sha(),
                "data_source": cfg.source,
                "data_fingerprint": data_fingerprint,
                "objective": "count:poisson",
                "stage": "candidate",
            }
        )
        mlflow.log_params(
            {
                "horizons": ",".join(map(str, cfg.horizons)),
                "tune_trials": cfg.tune_trials,
                "train_frac": cfg.train_frac,
                "val_frac": cfg.val_frac,
                "use_prophet_features": cfg.use_prophet_features,
                "seed": cfg.seed,
                "n_features": len(model.features),
                **{f"split_{k}": v for k, v in splits_info.items()},
            }
        )
        for h, res in model.results.items():
            mlflow.log_params({f"h{h}_{k}": v for k, v in res.best_params.items()})
            mlflow.log_metrics(
                {f"h{h}_val_mape": res.val_mape, f"h{h}_n_estimators": res.n_estimators}
            )
        for h, m in test_metrics.items():
            mlflow.log_metrics({f"h{h}_test_{k}": v for k, v in m.items() if k != "n"})
        mlflow.log_metrics({f"etl_{k}": v for k, v in etl_report.items()})
        mlflow.log_metrics(extra_metrics)
        imp = {
            f: float(v)
            for f, v in zip(
                model.features, model.models[model.horizons[0]].feature_importances_, strict=True
            )
        }
        (artifact_dir / "feature_importance.json").write_text(
            json.dumps(dict(sorted(imp.items(), key=lambda kv: -kv[1])), indent=2)
        )
        mlflow.log_artifact(str(artifact_dir / "feature_importance.json"))
        for extra in ("scaler.json", "prophet", "training_report.json"):
            p = artifact_dir / extra
            if p.exists():
                (mlflow.log_artifacts if p.is_dir() else mlflow.log_artifact)(
                    str(p), *([extra] if p.is_dir() else [])
                )
        version = None
        info = mlflow.pyfunc.log_model(
            name="model",
            python_model=ForecastBundle(),
            artifacts={"models": str(model_dir)},
            registered_model_name=MODEL_NAME if cfg.register else None,
            pip_requirements=["xgboost", "pandas", "numpy", "mlflow"],
            code_paths=["src"],
        )
        if cfg.register:
            version = (
                str(info.registered_model_version)
                if getattr(info, "registered_model_version", None)
                else None
            )
            if version is None:
                vs = MlflowClient().search_model_versions(f"name='{MODEL_NAME}'")
                version = str(max(int(v.version) for v in vs))
            MlflowClient().set_registered_model_alias(MODEL_NAME, "candidate", version)
        return run.info.run_id, version


def promote(version: str, alias: str = "champion", name: str = MODEL_NAME) -> None:
    """Point `alias` at a version. Previous champion is remembered as `previous` for instant rollback."""
    c = MlflowClient()
    try:
        prev = c.get_model_version_by_alias(name, alias).version
        c.set_registered_model_alias(name, "previous", prev)
    except Exception:  # noqa: BLE001  no champion yet
        pass
    c.set_registered_model_alias(name, alias, version)
