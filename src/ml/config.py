"""Shared ML settings."""

from __future__ import annotations

from dataclasses import dataclass, field

HORIZONS_MIN: list[int] = [1, 5, 15, 30, 60]  # forecast horizons (minutes ahead)
TARGET_MAPE = 0.15  # issue #9: MAPE < 15%
MIN_ACTUAL_FOR_MAPE = 1.0  # a minute with 0 bookings has undefined relative error -> excluded
MODEL_NAME = "demand-forecaster"


@dataclass
class TrainConfig:
    source: str = "synthetic"  # synthetic | parquet | clickhouse
    path: str | None = None  # parquet path (local or s3://)
    days: int = 21  # synthetic history length
    seed: int = 7
    horizons: list[int] = field(default_factory=lambda: list(HORIZONS_MIN))
    train_frac: float = 0.70
    val_frac: float = 0.15  # remainder is the untouched test period
    tune_trials: int = 15
    tune_stride: int = 5  # tune on every 5th minute (adjacent minutes are near-duplicates)
    max_estimators: int = 600
    early_stopping_rounds: int = 30
    use_prophet_features: bool = False
    normalize: bool = True
    target_mape: float = TARGET_MAPE
    mlflow_uri: str = "sqlite:///mlruns/mlflow.db"
    experiment: str = "demand-forecasting"
    artifact_dir: str = "artifacts/training"
    register: bool = True
    n_jobs: int = 4
