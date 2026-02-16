"""Forecast accuracy metrics (shared by training, validation and online monitoring)."""

from __future__ import annotations

import numpy as np

from src.ml.config import MIN_ACTUAL_FOR_MAPE


def _arr(y, p):
    y, p = np.asarray(y, dtype="float64"), np.asarray(p, dtype="float64")
    if y.shape != p.shape:
        raise ValueError(f"shape mismatch {y.shape} vs {p.shape}")
    return y, p


def ape(y, p, min_actual: float = MIN_ACTUAL_FOR_MAPE) -> np.ndarray:
    """Absolute percentage error per point; points with |actual| < min_actual are dropped
    (a minute with ~0 bookings makes a percentage meaningless and would dominate the mean)."""
    y, p = _arr(y, p)
    keep = np.abs(y) >= min_actual
    return np.abs((y[keep] - p[keep]) / y[keep])


def mape(y, p, min_actual: float = MIN_ACTUAL_FOR_MAPE) -> float:
    e = ape(y, p, min_actual)
    return float(e.mean()) if e.size else float("nan")


def smape(y, p) -> float:
    y, p = _arr(y, p)
    denom = (np.abs(y) + np.abs(p)) / 2
    keep = denom > 0
    return float(np.mean(np.abs(y[keep] - p[keep]) / denom[keep])) if keep.any() else float("nan")


def wmape(y, p) -> float:
    """Volume-weighted MAPE: robust when some regions are tiny."""
    y, p = _arr(y, p)
    s = np.abs(y).sum()
    return float(np.abs(y - p).sum() / s) if s > 0 else float("nan")


def rmse(y, p) -> float:
    y, p = _arr(y, p)
    return float(np.sqrt(np.mean((y - p) ** 2)))


def mae(y, p) -> float:
    y, p = _arr(y, p)
    return float(np.mean(np.abs(y - p)))


def bias(y, p) -> float:
    """Mean signed error as a share of mean demand (>0 = over-forecasting -> over-pricing risk)."""
    y, p = _arr(y, p)
    return float((p - y).mean() / max(y.mean(), 1e-9))


def summary(y, p) -> dict[str, float]:
    return {
        "mape": mape(y, p),
        "smape": smape(y, p),
        "wmape": wmape(y, p),
        "rmse": rmse(y, p),
        "mae": mae(y, p),
        "bias": bias(y, p),
        "n": int(np.asarray(y).size),
    }
