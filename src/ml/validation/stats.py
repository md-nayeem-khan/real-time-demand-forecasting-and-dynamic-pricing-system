"""Statistical tests for forecast comparison.

Forecast errors are strongly autocorrelated (adjacent minutes share the same noise and the same
mistakes), so naive t-tests/bootstrap on individual minutes wildly overstate significance. Everything
here accounts for that: HAC variance in Diebold-Mariano, moving-block bootstrap for intervals, and
daily aggregation for the paired nonparametric test.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd
from scipy import stats


@dataclass(frozen=True)
class DMResult:
    statistic: float
    p_value: float
    mean_loss_diff: float  # mean(loss_A - loss_B): negative => A is better
    better: str  # "A" | "B" | "tie"


def diebold_mariano(
    loss_a: np.ndarray, loss_b: np.ndarray, horizon: int = 1, alpha: float = 0.05
) -> DMResult:
    """H0: equal predictive accuracy. Two-sided, with Harvey-Leybourne-Newbold small-sample correction.
    ``loss_*`` are per-observation losses (e.g. absolute percentage errors) on the SAME rows."""
    a, b = np.asarray(loss_a, float), np.asarray(loss_b, float)
    ok = np.isfinite(a) & np.isfinite(b)
    d = (a - b)[ok]
    n = d.size
    if n < 30:
        raise ValueError(f"need >= 30 paired observations, got {n}")
    mean = d.mean()
    # long-run variance with a Bartlett kernel; bandwidth grows with the forecast horizon (overlap) and n^(1/3)
    lags = max(horizon - 1, int(np.floor(n ** (1 / 3))))
    dc = d - mean
    var = float(np.dot(dc, dc) / n)
    for k in range(1, lags + 1):
        w = 1 - k / (lags + 1)
        var += 2 * w * float(np.dot(dc[k:], dc[:-k]) / n)
    var = max(var, 1e-18)
    dm = mean / np.sqrt(var / n)
    hln = np.sqrt((n + 1 - 2 * horizon + horizon * (horizon - 1) / n) / n)
    stat = float(dm * hln)
    p = float(2 * stats.t.sf(abs(stat), df=n - 1))
    better = "tie" if p >= alpha else ("A" if mean < 0 else "B")
    return DMResult(stat, p, float(mean), better)


def block_bootstrap_ci(
    values: np.ndarray,
    stat=np.mean,
    n_boot: int = 500,
    block: int | None = None,
    alpha: float = 0.05,
    seed: int = 0,
) -> tuple[float, float, float]:
    """Moving-block bootstrap CI of ``stat(values)`` -> (point, low, high)."""
    v = np.asarray(values, float)
    v = v[np.isfinite(v)]
    n = v.size
    if n < 30:
        raise ValueError("need >= 30 observations")
    block = block or max(5, int(round(n ** (1 / 3))) * 6)
    block = min(block, n)
    rng = np.random.default_rng(seed)
    n_blocks = int(np.ceil(n / block))
    starts_max = n - block
    # build all resamples at once: (n_boot, n_blocks, block)
    starts = rng.integers(0, starts_max + 1, size=(n_boot, n_blocks))
    idx = (starts[:, :, None] + np.arange(block)[None, None, :]).reshape(n_boot, -1)[:, :n]
    boots = np.apply_along_axis(stat, 1, v[idx])
    lo, hi = np.quantile(boots, [alpha / 2, 1 - alpha / 2])
    return float(stat(v)), float(lo), float(hi)


def paired_daily_wilcoxon(ts: pd.Series, loss_a: np.ndarray, loss_b: np.ndarray) -> dict:
    """Aggregate to daily mean loss first (days are ~independent; minutes are not), then Wilcoxon signed-rank."""
    df = pd.DataFrame({"day": pd.DatetimeIndex(ts).floor("D"), "a": loss_a, "b": loss_b}).dropna()
    daily = df.groupby("day").mean()
    if len(daily) < 6:
        return {
            "n_days": int(len(daily)),
            "p_value": None,
            "note": "fewer than 6 days: test not meaningful",
        }
    d = daily["a"] - daily["b"]
    if np.allclose(d, 0):
        return {"n_days": int(len(daily)), "p_value": 1.0, "median_diff": 0.0}
    res = stats.wilcoxon(daily["a"], daily["b"])
    return {
        "n_days": int(len(daily)),
        "p_value": float(res.pvalue),
        "median_diff": float(d.median()),
    }


def residual_autocorrelation(residuals: np.ndarray, lags: int = 30) -> dict:
    """Ljung-Box on residuals: significant autocorrelation => the model is leaving signal on the table."""
    from statsmodels.stats.diagnostic import acorr_ljungbox

    r = np.asarray(residuals, float)
    r = r[np.isfinite(r)]
    res = acorr_ljungbox(r, lags=[lags], return_df=True)
    return {
        "lags": lags,
        "lb_stat": float(res["lb_stat"].iloc[0]),
        "p_value": float(res["lb_pvalue"].iloc[0]),
    }
