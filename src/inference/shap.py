"""Exact TreeSHAP explanations from the native XGBoost boosters (issue #14).

``Booster.predict(..., pred_contribs=True)`` runs the TreeSHAP algorithm (Lundberg et al. 2018)
inside XGBoost: exact Shapley values for tree ensembles, no sampling, no extra dependency.

The models use ``count:poisson`` (log link), so SHAP values live in **log space**:

    log(forecast) = bias + sum_i phi_i         =>        forecast = exp(bias) * prod_i exp(phi_i)

Each feature therefore acts *multiplicatively*: ``exp(phi_i) - 1`` is "this feature moved the
forecast by +18%". That is the number a human can read, and it is what the explanation engine
turns into sentences. Additivity is preserved exactly in log space (tested).

ONNX Runtime serves the forecasts (fast path); SHAP needs the native trees, so explanations are
computed off the request path -- once per forecast refresh, not once per price request.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np

DEFAULT_EXPLAIN_HORIZON = 5


@dataclass(frozen=True)
class Contribution:
    feature: str
    value: float | None
    log_effect: float
    relative_effect: float  # exp(log_effect) - 1


@dataclass(frozen=True)
class Explanation:
    horizon: int
    base_demand: float  # exp(bias): the forecast with every feature at its "expected" contribution
    forecast: float
    contributions: list[Contribution]  # sorted by |log_effect| descending

    def top(self, n: int = 5) -> list[Contribution]:
        return self.contributions[:n]

    def additivity_error(self) -> float:
        """|log(forecast) - (log(base) + sum phi)|: ~0 by construction (tested)."""
        total = math.log(max(self.base_demand, 1e-12)) + sum(
            c.log_effect for c in self.contributions
        )
        return abs(math.log(max(self.forecast, 1e-12)) - total)


class TreeShapExplainer:
    def __init__(self, boosters: dict[int, object], features: list[str]):
        self.boosters = boosters
        self.features = features

    @classmethod
    def load(cls, directory: str | Path, features: list[str] | None = None) -> TreeShapExplainer:
        import xgboost as xgb

        d = Path(directory)
        meta = json.loads((d / "metadata.json").read_text("utf-8"))
        boosters = {}
        for h in meta["horizons"]:
            b = xgb.Booster()
            b.load_model(str(d / f"xgb_h{h}.ubj"))
            b.set_param({"nthread": 1})
            boosters[int(h)] = b
        return cls(boosters, features or meta["features"])

    @property
    def horizons(self) -> list[int]:
        return sorted(self.boosters)

    def explain_row(self, row: np.ndarray, horizon: int = DEFAULT_EXPLAIN_HORIZON) -> Explanation:
        import xgboost as xgb

        if horizon not in self.boosters:
            horizon = min(self.boosters, key=lambda h: abs(h - horizon))
        X = np.asarray(row, dtype=np.float32).reshape(1, -1)
        dm = xgb.DMatrix(X, feature_names=self.features, missing=np.nan)
        booster = self.boosters[horizon]
        contribs = booster.predict(dm, pred_contribs=True)[0]  # [F + 1], last = bias
        margin = float(booster.predict(dm, output_margin=True)[0])
        bias = float(contribs[-1])
        items = [
            Contribution(
                feature=f,
                value=None if not np.isfinite(X[0, i]) else float(X[0, i]),
                log_effect=float(contribs[i]),
                relative_effect=float(math.expm1(contribs[i])),
            )
            for i, f in enumerate(self.features)
        ]
        items.sort(key=lambda c: abs(c.log_effect), reverse=True)
        return Explanation(horizon, math.exp(bias), math.exp(margin), items)
