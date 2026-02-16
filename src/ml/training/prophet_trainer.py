"""Prophet: interpretable trend / daily / weekly decomposition of demand, per region.

Prophet is not asked to beat gradient boosting at minute-level horizons. It earns its place as
(1) a decomposition that explains demand to humans ("what share is the evening peak?"),
(2) optional regressors for the XGBoost models (``prophet_trend/daily/weekly``), and
(3) an interpretable baseline whose accuracy the champion must clearly beat.
It is fitted on 15-minute means (minute data is mostly Poisson noise and 20x slower to fit) and
ONLY on the training period.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

from src.ml.validation.metrics import mape

logging.getLogger("prophet").setLevel(logging.WARNING)
logging.getLogger("cmdstanpy").setLevel(logging.WARNING)
FREQ = "15min"


def _prepare(df: pd.DataFrame) -> pd.DataFrame:
    s = df.set_index("ts")["demand"].resample(FREQ).mean().dropna()
    return pd.DataFrame({"ds": s.index.tz_convert("UTC").tz_localize(None), "y": s.to_numpy()})


@dataclass
class ProphetDecomposer:
    models: dict = field(default_factory=dict)

    def fit(
        self, train: pd.DataFrame, daily_order: int = 10, weekly_order: int = 3
    ) -> ProphetDecomposer:
        from prophet import Prophet

        for rid, g in train.groupby("region_id"):
            m = Prophet(
                growth="linear",
                daily_seasonality=daily_order,
                weekly_seasonality=weekly_order,
                yearly_seasonality=False,
                seasonality_mode="multiplicative",
                changepoint_prior_scale=0.05,
            )
            m.fit(_prepare(g))
            self.models[rid] = m
        return self

    def components(self, ts: pd.Series, region_id: str) -> pd.DataFrame:
        """Prophet components for arbitrary timestamps (any resolution)."""
        m = self.models[region_id]
        ds = pd.DatetimeIndex(ts).tz_convert("UTC").tz_localize(None)
        uniq = pd.DatetimeIndex(sorted(set(ds.floor(FREQ))))
        fc = m.predict(pd.DataFrame({"ds": uniq})).set_index("ds")
        look = fc.reindex(ds.floor(FREQ))
        return pd.DataFrame(
            {
                "prophet_trend": look["trend"].to_numpy(),
                "prophet_daily": look["daily"].to_numpy(),
                "prophet_weekly": look["weekly"].to_numpy(),
                "prophet_yhat": look["yhat"].to_numpy(),
            },
        )

    def add_features(self, df: pd.DataFrame) -> pd.DataFrame:
        parts = []
        for rid, g in df.groupby("region_id", sort=False):
            comp = self.components(g["ts"], rid)
            comp.index = g.index
            parts.append(pd.concat([g, comp], axis=1))
        return pd.concat(parts).loc[df.index]

    def evaluate(self, test: pd.DataFrame) -> dict[str, float]:
        """Accuracy at 15-minute resolution (how Prophet was fitted) on the untouched test period."""
        y_all, p_all = [], []
        for rid, g in test.groupby("region_id"):
            actual = _prepare(g)
            fc = self.models[rid].predict(actual[["ds"]])
            y_all.append(actual["y"].to_numpy())
            p_all.append(fc["yhat"].to_numpy())
        y, p = np.concatenate(y_all), np.concatenate(p_all)
        return {"prophet_mape_15min": mape(y, np.maximum(p, 0)), "n": int(len(y))}

    def save(self, directory: str | Path) -> None:
        from prophet.serialize import model_to_json

        d = Path(directory)
        d.mkdir(parents=True, exist_ok=True)
        for rid, m in self.models.items():
            (d / f"prophet_{rid}.json").write_text(model_to_json(m), encoding="utf-8")
        (d / "prophet_index.json").write_text(json.dumps(sorted(self.models)), encoding="utf-8")

    @classmethod
    def load(cls, directory: str | Path) -> ProphetDecomposer:
        from prophet.serialize import model_from_json

        d = Path(directory)
        dec = cls()
        for rid in json.loads((d / "prophet_index.json").read_text(encoding="utf-8")):
            dec.models[rid] = model_from_json(
                (d / f"prophet_{rid}.json").read_text(encoding="utf-8")
            )
        return dec
