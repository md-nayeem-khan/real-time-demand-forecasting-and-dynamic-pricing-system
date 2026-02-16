"""Validation gate for a candidate model (issue #10).

    python -m src.ml.validation.run --artifact-dir artifacts/training [--promote]

A candidate is promoted to `champion` ONLY if every check passes:
  accuracy      test MAPE < target at every horizon, and the bootstrap upper bound is not far above it
  vs baselines  significantly better than seasonal-naive and ridge (Diebold-Mariano, p < 0.05)
  vs champion   not significantly worse than the current champion
  calibration   |bias| small -- a model that systematically over-forecasts over-prices (revenue/trust risk)
  robustness    worst day is not much worse than the average; CV folds are stable
  residuals     reported (Ljung-Box) -- informational, not a gate
Everything is written to validation_report.json and logged to the candidate's MLflow run.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from src.ml.config import MODEL_NAME, TARGET_MAPE
from src.ml.training.baselines import RidgeBaseline, seasonal_naive
from src.ml.training.xgb_trainer import BASE_PARAMS, MultiHorizonModel, evaluate, feature_matrix
from src.ml.validation import cv, stats


@dataclass
class GateConfig:
    target_mape: float = TARGET_MAPE
    ci_tolerance: float = 0.03
    max_abs_bias: float = 0.05
    max_worst_window_factor: float = 1.6
    max_cv_std: float = 0.04
    alpha: float = 0.05
    cv_splits: int = 3
    cv_test_days: float = 1.0
    bootstrap: int = 300
    champion_tolerance: float = (
        0.02  # candidate may be at most 2% (relative) worse before we call it a regression
    )


def load_dataset(artifact_dir: Path) -> tuple[pd.DataFrame, dict]:
    df = pd.read_parquet(artifact_dir / "dataset.parquet")
    df["ts"] = pd.to_datetime(df["ts"], utc=True)
    rep = json.loads((artifact_dir / "training_report.json").read_text(encoding="utf-8"))
    return df, rep["split_boundaries"]


def split_by_boundaries(
    df: pd.DataFrame, b: dict
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    ts = lambda k: pd.Timestamp(b[k])  # noqa: E731
    return (
        df[df["ts"] < ts("train_end")],
        df[(df["ts"] >= ts("val_start")) & (df["ts"] < ts("val_end"))],
        df[df["ts"] >= ts("test_start")],
    )


def _check(name: str, passed: bool, detail: str, **data) -> dict:
    return {"name": name, "passed": bool(passed), "detail": detail, **data}


def _refit_fn(model: MultiHorizonModel):
    """CV refit: same hyper-parameters and tree count as the candidate, fresh fit on the fold's past."""
    import xgboost as xgb

    def fit_predict(train: pd.DataFrame, test: pd.DataFrame, h: int) -> np.ndarray:
        res = model.results[h]
        m = xgb.XGBRegressor(
            **BASE_PARAMS,
            **res.best_params,
            n_estimators=max(10, int(res.n_estimators)),
            n_jobs=2,
            verbosity=0,
            random_state=7,
        )
        m.fit(feature_matrix(train, model.features), train[f"y_h{h}"])
        return np.maximum(m.predict(feature_matrix(test, model.features)), 0.0)

    return fit_predict


def validate(
    model: MultiHorizonModel,
    df: pd.DataFrame,
    boundaries: dict,
    cfg: GateConfig = GateConfig(),
    champion: MultiHorizonModel | None = None,
    run_cv: bool = True,
) -> dict:
    train, val, test = split_by_boundaries(df, boundaries)
    horizons = model.horizons
    preds = model.predict(test)
    metrics = evaluate(model, test)
    checks: list[dict] = []
    detail: dict = {"horizons": {}}

    history = df  # seasonal-naive looks back a week: needs the full frame
    ridge = RidgeBaseline().fit(train, horizons)
    champ_preds = champion.predict(test) if champion is not None else None

    for h in horizons:
        y = test[f"y_h{h}"].to_numpy()
        p = preds[f"h{h}"].to_numpy()
        m = metrics[h]
        loss_model = _aligned_ape(y, p)
        hd: dict = {"metrics": m}

        point, lo, hi = stats.block_bootstrap_ci(
            loss_model[np.isfinite(loss_model)], n_boot=cfg.bootstrap, alpha=cfg.alpha
        )
        hd["mape_ci95"] = [lo, hi]
        checks.append(
            _check(
                f"h{h}:mape<target",
                m["mape"] < cfg.target_mape,
                f"MAPE {m['mape']:.3%} vs target {cfg.target_mape:.0%}",
                horizon=h,
            )
        )
        checks.append(
            _check(
                f"h{h}:ci_upper",
                hi < cfg.target_mape + cfg.ci_tolerance,
                f"95% upper bound {hi:.3%} (limit {cfg.target_mape + cfg.ci_tolerance:.1%})",
                horizon=h,
            )
        )
        checks.append(
            _check(
                f"h{h}:bias",
                abs(m["bias"]) <= cfg.max_abs_bias,
                f"bias {m['bias']:+.2%} (limit ±{cfg.max_abs_bias:.0%})",
                horizon=h,
            )
        )

        # --- baselines -----------------------------------------------------------------
        naive = seasonal_naive(test, h, history=history).to_numpy()
        ok = np.isfinite(naive)
        if ok.sum() >= 30:
            dm = stats.diebold_mariano(
                loss_model[ok], _aligned_ape(y[ok], naive[ok]), horizon=h, alpha=cfg.alpha
            )
            hd["vs_seasonal_naive"] = {
                "dm_p": dm.p_value,
                "better": dm.better,
                "baseline_mape": float(np.nanmean(_aligned_ape(y[ok], naive[ok]))),
            }
            checks.append(
                _check(
                    f"h{h}:beats_seasonal_naive",
                    dm.better == "A",
                    f"DM p={dm.p_value:.3g}, better={dm.better}",
                    horizon=h,
                )
            )
        rp = ridge.predict(test, h)
        dmr = stats.diebold_mariano(loss_model, _aligned_ape(y, rp), horizon=h, alpha=cfg.alpha)
        hd["vs_ridge"] = {
            "dm_p": dmr.p_value,
            "better": dmr.better,
            "baseline_mape": float(np.nanmean(_aligned_ape(y, rp))),
        }
        checks.append(
            _check(
                f"h{h}:beats_ridge",
                dmr.better == "A",
                f"DM p={dmr.p_value:.3g}, better={dmr.better}",
                horizon=h,
            )
        )

        # --- champion --------------------------------------------------------------------
        if champ_preds is not None:
            cp = champ_preds[f"h{h}"].to_numpy()
            dmc = stats.diebold_mariano(loss_model, _aligned_ape(y, cp), horizon=h, alpha=cfg.alpha)
            champ_mape = float(np.nanmean(_aligned_ape(y, cp)))
            not_worse = dmc.better != "B" and m["mape"] <= champ_mape * (1 + cfg.champion_tolerance)
            hd["vs_champion"] = {
                "dm_p": dmc.p_value,
                "better": dmc.better,
                "champion_mape": champ_mape,
            }
            checks.append(
                _check(
                    f"h{h}:not_worse_than_champion",
                    not_worse,
                    f"cand {m['mape']:.3%} vs champ {champ_mape:.3%}, DM better={dmc.better}",
                    horizon=h,
                )
            )

        res = y - p
        hd["residual_autocorrelation"] = stats.residual_autocorrelation(res[: min(len(res), 20000)])
        detail["horizons"][h] = hd

    bt = cv.rolling_backtest(test, preds, horizons)
    detail["backtest"] = bt
    for h in horizons:
        worst, avg = bt["worst_window_mape"][h], metrics[h]["mape"]
        checks.append(
            _check(
                f"h{h}:worst_day",
                worst <= avg * cfg.max_worst_window_factor,
                f"worst day {worst:.3%} vs avg {avg:.3%} (limit x{cfg.max_worst_window_factor})",
                horizon=h,
            )
        )
    detail["horizon_decay"] = cv.horizon_decay(metrics)

    if run_cv:
        cvr = cv.cross_validate(
            df, horizons, _refit_fn(model), n_splits=cfg.cv_splits, test_days=cfg.cv_test_days
        )
        detail["cross_validation"] = cvr
        for h in horizons:
            s = cvr["by_horizon"][h]
            checks.append(
                _check(
                    f"h{h}:cv_stable",
                    s["std"] <= cfg.max_cv_std and s["mean"] < cfg.target_mape + cfg.ci_tolerance,
                    f"CV MAPE {s['mean']:.3%} ± {s['std']:.3%}",
                    horizon=h,
                )
            )

    failed = [c for c in checks if not c["passed"]]
    return {
        "passed": not failed,
        "n_checks": len(checks),
        "failed": [c["name"] for c in failed],
        "checks": checks,
        "detail": detail,
    }


def _aligned_ape(y: np.ndarray, p: np.ndarray) -> np.ndarray:
    """Per-row APE with NaN where the actual is ~0 (keeps arrays row-aligned across models)."""
    out = np.full(len(y), np.nan)
    keep = np.abs(y) >= 1.0
    out[keep] = np.abs((y[keep] - p[keep]) / y[keep])
    return out


def load_registered(alias: str, name: str = MODEL_NAME) -> MultiHorizonModel | None:
    import mlflow.pyfunc

    try:
        return mlflow.pyfunc.load_model(f"models:/{name}@{alias}").unwrap_python_model().model
    except Exception:  # noqa: BLE001  no such alias yet (first ever model)
        return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--artifact-dir", default="artifacts/training")
    ap.add_argument("--mlflow-uri", default="sqlite:///mlruns/mlflow.db")
    ap.add_argument(
        "--promote", action="store_true", help="set the `champion` alias if the gate passes"
    )
    ap.add_argument("--no-cv", action="store_true")
    ap.add_argument("--target", type=float, default=TARGET_MAPE)
    a = ap.parse_args(argv)

    import mlflow

    from src.ml.tracking import registry as tracking

    art = Path(a.artifact_dir)
    tracking.configure(a.mlflow_uri, "demand-forecasting")
    df, boundaries = load_dataset(art)
    model = MultiHorizonModel.load(art / "models")
    champion = load_registered("champion")
    report = validate(
        model, df, boundaries, GateConfig(target_mape=a.target), champion, run_cv=not a.no_cv
    )
    (art / "validation_report.json").write_text(
        json.dumps(report, indent=2, default=str), encoding="utf-8"
    )

    train_rep = json.loads((art / "training_report.json").read_text(encoding="utf-8"))
    if train_rep.get("mlflow_run_id"):
        with mlflow.start_run(run_id=train_rep["mlflow_run_id"]):
            mlflow.log_metric("validation_passed", float(report["passed"]))
            mlflow.log_artifact(str(art / "validation_report.json"))
    if report["passed"] and a.promote and train_rep.get("model_version"):
        tracking.promote(str(train_rep["model_version"]))
        print(f"PROMOTED version {train_rep['model_version']} -> champion")
    print(
        json.dumps(
            {"passed": report["passed"], "failed": report["failed"], "checks": report["n_checks"]},
            indent=2,
        )
    )
    return 0 if report["passed"] else 4


if __name__ == "__main__":
    raise SystemExit(main())
