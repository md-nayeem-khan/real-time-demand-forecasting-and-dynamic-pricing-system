"""Time-series cross-validation (expanding window) and rolling backtests.

Ordinary k-fold shuffles time and lets the model train on the future: useless for forecasting.
Here every fold trains strictly on the past and tests on the next block, with a purge gap of
the largest horizon so no training label overlaps the test block.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass

import numpy as np
import pandas as pd

from src.ml.validation.metrics import ape, mape, summary


@dataclass(frozen=True)
class Fold:
    index: int
    train_end: pd.Timestamp
    test_start: pd.Timestamp
    test_end: pd.Timestamp


def expanding_window_folds(
    ts: pd.Series,
    n_splits: int = 4,
    test_days: float = 1.0,
    purge_minutes: int = 60,
    min_train_days: float = 5.0,
) -> list[Fold]:
    lo, hi = ts.min(), ts.max()
    test_len = pd.Timedelta(days=test_days)
    folds = []
    for i in range(n_splits):
        test_end = hi - test_len * (n_splits - 1 - i)
        test_start = test_end - test_len
        train_end = test_start - pd.Timedelta(minutes=purge_minutes)
        if train_end - lo < pd.Timedelta(days=min_train_days):
            continue
        folds.append(Fold(len(folds), train_end, test_start, test_end))
    if not folds:
        raise ValueError("not enough history for the requested folds")
    return folds


def iter_fold_data(
    df: pd.DataFrame, folds: list[Fold]
) -> Iterator[tuple[Fold, pd.DataFrame, pd.DataFrame]]:
    for f in folds:
        yield f, df[df["ts"] <= f.train_end], df[
            (df["ts"] >= f.test_start) & (df["ts"] < f.test_end)
        ]


def cross_validate(
    df: pd.DataFrame,
    horizons: list[int],
    fit_predict: Callable[[pd.DataFrame, pd.DataFrame, int], np.ndarray],
    n_splits: int = 4,
    test_days: float = 1.0,
) -> dict:
    """``fit_predict(train, test, horizon) -> predictions for test``. Returns per-fold and aggregate MAPE."""
    folds = expanding_window_folds(df["ts"], n_splits, test_days, purge_minutes=max(horizons))
    out = {"folds": [], "by_horizon": {}}
    for f, tr, te in iter_fold_data(df, folds):
        row = {
            "fold": f.index,
            "train_rows": len(tr),
            "test_rows": len(te),
            "test_start": str(f.test_start),
        }
        for h in horizons:
            row[f"mape_h{h}"] = mape(te[f"y_h{h}"].to_numpy(), fit_predict(tr, te, h))
        out["folds"].append(row)
    for h in horizons:
        v = np.array([r[f"mape_h{h}"] for r in out["folds"]])
        out["by_horizon"][h] = {
            "mean": float(v.mean()),
            "std": float(v.std(ddof=1)) if len(v) > 1 else 0.0,
            "max": float(v.max()),
        }
    return out


def rolling_backtest(
    df: pd.DataFrame, preds: pd.DataFrame, horizons: list[int], window_days: float = 1.0
) -> dict:
    """Day-by-day (or N-day) accuracy of a FROZEN model over the held-out period, plus the segments
    where it is worst -- the average hides the failures that actually page someone."""
    out: dict = {"windows": {}, "by_region": {}, "by_hour": {}, "worst_window_mape": {}}
    win = (df["ts"] - df["ts"].min()).dt.total_seconds() // (window_days * 86400)
    hour = df["ts"].dt.hour
    for h in horizons:
        y = df[f"y_h{h}"].to_numpy()
        p = preds[f"h{h}"].to_numpy()
        e = pd.Series(
            np.where(np.abs(y) >= 1.0, np.abs(y - p) / np.maximum(np.abs(y), 1.0), np.nan),
            index=df.index,
        )
        wk = e.groupby(win).mean()
        out["windows"][h] = {int(k): float(v) for k, v in wk.items()}
        out["worst_window_mape"][h] = float(wk.max())
        out["by_region"][h] = {
            str(k): float(v) for k, v in e.groupby(df["region_id"]).mean().items()
        }
        out["by_hour"][h] = {int(k): float(v) for k, v in e.groupby(hour).mean().items()}
    return out


def horizon_decay(metrics_by_h: dict[int, dict[str, float]]) -> dict:
    """Error should grow gracefully with horizon; a cliff means the long-horizon models are broken."""
    hs = sorted(metrics_by_h)
    vals = [metrics_by_h[h]["mape"] for h in hs]
    return {
        "mape_by_horizon": dict(zip(hs, vals, strict=True)),
        "monotone_non_decreasing_within_1pp": all(
            b >= a - 0.01 for a, b in zip(vals, vals[1:], strict=False)
        ),
    }


__all__ = [
    "Fold",
    "ape",
    "cross_validate",
    "expanding_window_folds",
    "horizon_decay",
    "iter_fold_data",
    "rolling_backtest",
    "summary",
]
