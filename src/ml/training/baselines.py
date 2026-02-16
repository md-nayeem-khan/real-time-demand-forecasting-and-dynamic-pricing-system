"""Baselines every candidate must beat (otherwise the model adds complexity for nothing)."""

from __future__ import annotations

import numpy as np
import pandas as pd
from sklearn.linear_model import Ridge

from src.features.engineering import MODEL_FEATURES
from src.ml.data.etl import CONTINUOUS_FOR_SCALING, Normalizer

WEEK_MIN = 7 * 24 * 60


def seasonal_naive(
    df: pd.DataFrame, horizon: int, history: pd.DataFrame | None = None
) -> pd.Series:
    """Forecast = demand exactly one week before the TARGET minute (t + h - 7d).
    ``history`` supplies the lookback (defaults to ``df`` itself); NaN where the lookback is unavailable.
    """
    hist = history if history is not None else df
    key = hist.set_index(["region_id", "ts"])["demand"]
    idx = pd.MultiIndex.from_arrays(
        [df["region_id"], df["ts"] + pd.Timedelta(minutes=horizon) - pd.Timedelta(minutes=WEEK_MIN)]
    )
    out = key.reindex(idx)
    return pd.Series(out.to_numpy(), index=df.index, name=f"seasonal_naive_h{horizon}")


class RidgeBaseline:
    """Linear model on z-scored features (uses the train-fitted Normalizer)."""

    def __init__(self, alpha: float = 10.0):
        self.alpha = alpha
        self.norm = Normalizer(CONTINUOUS_FOR_SCALING)
        self.models: dict[int, Ridge] = {}
        self._medians: pd.Series | None = None

    def _x(self, df: pd.DataFrame) -> np.ndarray:
        z = self.norm.transform(df[MODEL_FEATURES])
        return z.fillna(self._medians).fillna(0.0).to_numpy("float64")

    def fit(self, train: pd.DataFrame, horizons: list[int]) -> RidgeBaseline:
        self.norm.fit(train)
        self._medians = self.norm.transform(train[MODEL_FEATURES]).median()
        X = self._x(train)
        for h in horizons:
            self.models[h] = Ridge(alpha=self.alpha).fit(X, train[f"y_h{h}"].to_numpy())
        return self

    def predict(self, df: pd.DataFrame, horizon: int) -> np.ndarray:
        return np.maximum(self.models[horizon].predict(self._x(df)), 0.0)
