"""Exercises the real training stack end-to-end on small synthetic data (marked slow)."""

import numpy as np
import pandas as pd
import pytest

from src.features.regions import load_region_rows, load_regions
from src.ml.config import TrainConfig
from src.ml.data.etl import run_etl
from src.ml.data.synthetic import generate_demand
from src.ml.pipeline import run_training
from src.ml.training.baselines import RidgeBaseline, seasonal_naive
from src.ml.training.xgb_trainer import MultiHorizonModel, evaluate, train_multi_horizon
from src.ml.validation.metrics import mape, summary, wmape

REGIONS = {r.region_id: r for r in load_regions()}


def test_metrics_basics_and_zero_handling():
    y = np.array([100.0, 200.0, 0.0, 50.0])
    p = np.array([110.0, 180.0, 5.0, 50.0])
    assert mape(y, p) == pytest.approx(
        np.mean([0.10, 0.10, 0.0])
    )  # the zero actual is excluded, not inf
    assert wmape(y, p) == pytest.approx((10 + 20 + 5) / 350)
    s = summary(y, p)
    assert s["rmse"] > 0 and s["mae"] == pytest.approx((10 + 20 + 5 + 0) / 4)
    with pytest.raises(ValueError):
        mape([1, 2], [1])


@pytest.fixture(scope="module")
def small_splits():
    raw = generate_demand(load_region_rows()[:2], days=16, seed=11)
    splits, _ = run_etl(raw, REGIONS, horizons=[1, 15], train_frac=0.7, val_frac=0.15)
    return splits


@pytest.mark.slow
def test_xgboost_beats_baselines_and_is_reproducible(small_splits, tmp_path):
    s = small_splits
    kw = dict(trials=3, stride=6, max_estimators=150, rounds=15, n_jobs=2, seed=1)
    model = train_multi_horizon(s.train, s.val, [1, 15], **kw)
    m = evaluate(model, s.test)
    for h in (1, 15):
        assert m[h]["mape"] < 0.20, m[h]
        naive = seasonal_naive(s.test, h, history=pd.concat([s.train, s.val, s.test]))
        ok = naive.notna().to_numpy()
        assert (
            mape(s.test[f"y_h{h}"].to_numpy()[ok], naive.to_numpy()[ok]) > m[h]["mape"]
        )  # ML beats seasonal naive
    ridge = RidgeBaseline().fit(s.train, [15])
    assert mape(s.test["y_h15"], ridge.predict(s.test, 15)) >= m[15]["mape"] * 0.9

    # save / load roundtrip preserves predictions exactly
    model.save(tmp_path / "m")
    again = MultiHorizonModel.load(tmp_path / "m")
    pd.testing.assert_frame_equal(model.predict(s.test.head(200)), again.predict(s.test.head(200)))
    # same seed => same model
    model2 = train_multi_horizon(s.train, s.val, [1], **kw)
    pd.testing.assert_series_equal(
        model.predict(s.test.head(100))["h1"],
        model2.predict(s.test.head(100))["h1"],
        check_exact=False,
        rtol=1e-4,
    )


@pytest.mark.slow
def test_full_pipeline_logs_to_mlflow_and_registers_candidate(tmp_path):
    import mlflow
    from mlflow import MlflowClient

    cfg = TrainConfig(
        days=12,
        tune_trials=2,
        tune_stride=8,
        max_estimators=80,
        horizons=[1, 15],
        n_jobs=2,
        mlflow_uri=f"sqlite:///{(tmp_path / 'mlflow.db').as_posix()}",
        artifact_dir=str(tmp_path / "art"),
    )
    raw = generate_demand(load_region_rows()[:2], days=cfg.days, seed=cfg.seed)
    rep = run_training(cfg, raw)
    assert rep["model_version"] == "1" and rep["mlflow_run_id"]
    client = MlflowClient()
    run = client.get_run(rep["mlflow_run_id"])
    assert "h1_test_mape" in run.data.metrics and run.data.params["horizons"] == "1,15"
    assert str(client.get_model_version_by_alias("demand-forecaster", "candidate").version) == "1"
    assert (tmp_path / "art" / "feature_reference.json").exists() and (
        tmp_path / "art" / "scaler.json"
    ).exists()
    assert (tmp_path / "art" / "prophet" / "prophet_index.json").exists()
    # Prophet cannot see rain/events (no regressors), so the feature-rich XGBoost must beat it clearly.
    assert np.isfinite(rep["prophet"]["prophet_mape_15min"])
    assert rep["test_metrics"]["15"]["mape"] < rep["prophet"]["prophet_mape_15min"]
    loaded = mlflow.pyfunc.load_model("models:/demand-forecaster@candidate")
    from src.features.engineering import MODEL_FEATURES

    assert list(
        loaded.predict(
            pd.DataFrame(np.zeros((2, len(MODEL_FEATURES))), columns=MODEL_FEATURES)
        ).columns
    ) == ["h1", "h15"]
