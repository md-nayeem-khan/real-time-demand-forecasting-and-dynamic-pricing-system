"""Multi-horizon XGBoost demand forecasters (direct strategy: one model per horizon).

Why direct, not recursive: a recursive 1-minute model feeds its own errors back 60 times;
independent per-horizon models keep error growth bounded and let each horizon pick its own
hyper-parameters. Demand is a count, so the objective is ``count:poisson``: a log-link model
(multiplicative effects -- peak x rain x event -- are additive in log space) whose predictions are
already on the demand scale. No inverse transform to remember at serving time, and it converts to
ONNX with the Exp folded into the graph. (``reg:squaredlogerror`` was tried first and cannot move
off its base score at demand scale: its tiny Hessian is swamped by L2 regularisation.)
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import optuna
import pandas as pd
import xgboost as xgb

from src.features.engineering import MODEL_FEATURES
from src.ml.validation.metrics import mape

optuna.logging.set_verbosity(optuna.logging.WARNING)

BASE_PARAMS = {
    "objective": "count:poisson",
    "tree_method": "hist",
    "eval_metric": "poisson-nloglik",
}


def feature_matrix(df: pd.DataFrame, features: list[str] = MODEL_FEATURES) -> pd.DataFrame:
    return df[features].astype("float32")


@dataclass
class HorizonResult:
    horizon: int
    best_params: dict
    n_estimators: int
    val_mape: float
    tuning_trials: int


@dataclass
class MultiHorizonModel:
    features: list[str]
    models: dict[int, xgb.XGBRegressor] = field(default_factory=dict)
    results: dict[int, HorizonResult] = field(default_factory=dict)

    @property
    def horizons(self) -> list[int]:
        return sorted(self.models)

    def predict(self, df: pd.DataFrame) -> pd.DataFrame:
        X = feature_matrix(df, self.features)
        out = {f"h{h}": np.maximum(self.models[h].predict(X), 0.0) for h in self.horizons}
        return pd.DataFrame(out, index=df.index)

    def save(self, directory: str | Path) -> Path:
        d = Path(directory)
        d.mkdir(parents=True, exist_ok=True)
        for h, m in self.models.items():
            m.save_model(d / f"xgb_h{h}.ubj")
        meta = {
            "features": self.features,
            "horizons": self.horizons,
            "objective": BASE_PARAMS["objective"],
            "results": {str(h): vars(r) for h, r in self.results.items()},
        }
        (d / "metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        return d

    @classmethod
    def load(cls, directory: str | Path) -> MultiHorizonModel:
        d = Path(directory)
        meta = json.loads((d / "metadata.json").read_text(encoding="utf-8"))
        mdl = cls(features=meta["features"])
        for h in meta["horizons"]:
            m = xgb.XGBRegressor()
            m.load_model(d / f"xgb_h{h}.ubj")
            mdl.models[h] = m
        mdl.results = {int(h): HorizonResult(**r) for h, r in meta.get("results", {}).items()}
        return mdl


def _suggest(trial: optuna.Trial) -> dict:
    return {
        "max_depth": trial.suggest_int("max_depth", 3, 9),
        "learning_rate": trial.suggest_float("learning_rate", 0.03, 0.3, log=True),
        "min_child_weight": trial.suggest_float("min_child_weight", 1.0, 50.0, log=True),
        "subsample": trial.suggest_float("subsample", 0.6, 1.0),
        "colsample_bytree": trial.suggest_float("colsample_bytree", 0.5, 1.0),
        "reg_lambda": trial.suggest_float("reg_lambda", 1e-2, 20.0, log=True),
        "gamma": trial.suggest_float("gamma", 0.0, 2.0),
    }


def _fit(
    params: dict, Xtr, ytr, Xva, yva, max_estimators: int, rounds: int, n_jobs: int, seed: int
) -> xgb.XGBRegressor:
    m = xgb.XGBRegressor(
        **BASE_PARAMS,
        **params,
        n_estimators=max_estimators,
        early_stopping_rounds=rounds,
        n_jobs=n_jobs,
        random_state=seed,
        verbosity=0,
    )
    m.fit(Xtr, ytr, eval_set=[(Xva, yva)], verbose=False)
    return m


def tune_horizon(
    horizon: int,
    train: pd.DataFrame,
    val: pd.DataFrame,
    features: list[str],
    trials: int,
    stride: int,
    max_estimators: int,
    rounds: int,
    n_jobs: int,
    seed: int,
) -> tuple[dict, int]:
    """Optuna TPE search; objective = VALIDATION MAPE (the metric we are held to), never train."""
    y = f"y_h{horizon}"
    tr = train.iloc[::stride]
    va = val.iloc[:: max(1, stride // 2)]
    Xtr, Xva = feature_matrix(tr, features), feature_matrix(va, features)

    def objective(trial: optuna.Trial) -> float:
        m = _fit(_suggest(trial), Xtr, tr[y], Xva, va[y], max_estimators, rounds, n_jobs, seed)
        return mape(va[y], np.maximum(m.predict(Xva), 0.0))

    study = optuna.create_study(direction="minimize", sampler=optuna.samplers.TPESampler(seed=seed))
    # always include a sane default so a short search can never end up WORSE than untuned
    study.enqueue_trial(
        {
            "max_depth": 6,
            "learning_rate": 0.1,
            "min_child_weight": 5.0,
            "subsample": 0.9,
            "colsample_bytree": 0.8,
            "reg_lambda": 1.0,
            "gamma": 0.0,
        }
    )
    study.optimize(objective, n_trials=max(1, trials), show_progress_bar=False)
    return study.best_params, len(study.trials)


def train_multi_horizon(
    train: pd.DataFrame,
    val: pd.DataFrame,
    horizons: list[int],
    features: list[str] = MODEL_FEATURES,
    trials: int = 15,
    stride: int = 5,
    max_estimators: int = 600,
    rounds: int = 30,
    n_jobs: int = 4,
    seed: int = 7,
    refit_on_train_val: bool = True,
) -> MultiHorizonModel:
    model = MultiHorizonModel(features=list(features))
    for h in horizons:
        y = f"y_h{h}"
        params, n_trials = tune_horizon(
            h, train, val, features, trials, stride, max_estimators, rounds, n_jobs, seed
        )
        Xtr, Xva = feature_matrix(train, features), feature_matrix(val, features)
        m = _fit(params, Xtr, train[y], Xva, val[y], max_estimators, rounds, n_jobs, seed)
        best_n = int(getattr(m, "best_iteration", max_estimators - 1)) + 1
        val_mape = mape(val[y], np.maximum(m.predict(Xva), 0.0))
        if refit_on_train_val:
            # final model also learns from the most recent (validation) period -- the period most like
            # tomorrow. Tree count is fixed from early stopping, so no data is peeked at beyond val.
            full = pd.concat([train, val])
            m = xgb.XGBRegressor(
                **BASE_PARAMS,
                **params,
                n_estimators=max(10, int(best_n * 1.1)),
                n_jobs=n_jobs,
                random_state=seed,
                verbosity=0,
            )
            m.fit(feature_matrix(full, features), full[y], verbose=False)
        model.models[h] = m
        model.results[h] = HorizonResult(h, params, best_n, val_mape, n_trials)
    return model


def evaluate(model: MultiHorizonModel, df: pd.DataFrame) -> dict[int, dict[str, float]]:
    from src.ml.validation.metrics import summary

    preds = model.predict(df)
    return {h: summary(df[f"y_h{h}"].to_numpy(), preds[f"h{h}"].to_numpy()) for h in model.horizons}
