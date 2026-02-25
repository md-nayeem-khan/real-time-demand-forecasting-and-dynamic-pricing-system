"""Significance tests for experiment reports (issue #15). Stdlib only: the API image has no scipy.

* rates (conversion, click-through): two-proportion z-test (pooled SE for the test, unpooled for
  the confidence interval of the difference)
* revenue per exposure: Welch's t-test from sufficient statistics (n, sum, sum of squares) --
  unequal variances, which is the norm for revenue
* sample size: per-arm n needed to detect an absolute lift ``mde`` on a base rate
* several treatment arms: Bonferroni-corrected alpha (conservative, simple to explain)
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from statistics import NormalDist

_N = NormalDist()


@dataclass(frozen=True)
class TestResult:
    control: float
    treatment: float
    diff: float  # treatment - control (absolute)
    lift: float | None  # relative: diff / control
    ci_low: float  # confidence interval of diff
    ci_high: float
    statistic: float
    p_value: float
    significant: bool
    test: str

    def to_dict(self) -> dict:
        return {k: (round(v, 6) if isinstance(v, float) else v) for k, v in self.__dict__.items()}


def two_proportion(x_c: int, n_c: int, x_t: int, n_t: int, alpha: float = 0.05) -> TestResult:
    if n_c <= 0 or n_t <= 0:
        raise ValueError("both arms need n > 0")
    p_c, p_t = x_c / n_c, x_t / n_t
    pooled = (x_c + x_t) / (n_c + n_t)
    se0 = math.sqrt(pooled * (1 - pooled) * (1 / n_c + 1 / n_t))
    z = (p_t - p_c) / se0 if se0 > 0 else 0.0
    p = 2 * (1 - _N.cdf(abs(z)))
    se = math.sqrt(p_c * (1 - p_c) / n_c + p_t * (1 - p_t) / n_t)
    zc = _N.inv_cdf(1 - alpha / 2)
    diff = p_t - p_c
    return TestResult(
        p_c,
        p_t,
        diff,
        diff / p_c if p_c > 0 else None,
        diff - zc * se,
        diff + zc * se,
        z,
        p,
        p < alpha,
        "two_proportion_z",
    )


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction for the incomplete beta function (modified Lentz)."""
    tiny, eps = 1e-300, 3e-16
    qab, qap, qam = a + b, a + 1, a - 1
    c, d = 1.0, 1 - qab * x / qap
    d = 1 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 300):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1 + aa * d
        d = 1 / (d if abs(d) > tiny else tiny)
        c = 1 + aa / c
        c = c if abs(c) > tiny else tiny
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1 + aa * d
        d = 1 / (d if abs(d) > tiny else tiny)
        c = 1 + aa / c
        c = c if abs(c) > tiny else tiny
        delta = d * c
        h *= delta
        if abs(delta - 1) < eps:
            break
    return h


def betainc(a: float, b: float, x: float) -> float:
    """Regularised incomplete beta I_x(a, b)."""
    if x <= 0:
        return 0.0
    if x >= 1:
        return 1.0
    ln_front = (
        math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log1p(-x)
    )
    front = math.exp(ln_front)
    if x < (a + 1) / (a + b + 2):
        return front * _betacf(a, b, x) / a
    return 1 - front * _betacf(b, a, 1 - x) / b


def t_sf2(t: float, df: float) -> float:
    """Two-sided p-value P(|T| >= |t|) for Student's t with df degrees of freedom."""
    if df <= 0:
        return 1.0
    return betainc(df / 2, 0.5, df / (df + t * t))


def t_ppf(q: float, df: float) -> float:
    """Inverse CDF of Student's t (bisection on t_sf2; used for confidence intervals only)."""
    target = 2 * (1 - q)
    lo, hi = 0.0, 1e3
    for _ in range(200):
        mid = (lo + hi) / 2
        if t_sf2(mid, df) > target:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def mean_var(n: int, total: float, total_sq: float) -> tuple[float, float]:
    """Mean and sample variance from sufficient statistics (zeros included via n)."""
    if n <= 0:
        return 0.0, 0.0
    mean = total / n
    var = max(0.0, (total_sq - n * mean * mean) / (n - 1)) if n > 1 else 0.0
    return mean, var


def welch(
    n_c: int, sum_c: float, sq_c: float, n_t: int, sum_t: float, sq_t: float, alpha: float = 0.05
) -> TestResult:
    if n_c < 2 or n_t < 2:
        raise ValueError("both arms need n >= 2")
    m_c, v_c = mean_var(n_c, sum_c, sq_c)
    m_t, v_t = mean_var(n_t, sum_t, sq_t)
    a, b = v_c / n_c, v_t / n_t
    se = math.sqrt(a + b)
    diff = m_t - m_c
    if se == 0:
        return TestResult(
            m_c,
            m_t,
            diff,
            diff / m_c if m_c else None,
            diff,
            diff,
            0.0,
            1.0 if diff == 0 else 0.0,
            diff != 0,
            "welch_t",
        )
    t = diff / se
    df = (a + b) ** 2 / (
        (a * a / (n_c - 1) if n_c > 1 else 0) + (b * b / (n_t - 1) if n_t > 1 else 0)
    )
    p = t_sf2(t, df)
    tc = t_ppf(1 - alpha / 2, df)
    return TestResult(
        m_c,
        m_t,
        diff,
        diff / m_c if m_c else None,
        diff - tc * se,
        diff + tc * se,
        t,
        p,
        p < alpha,
        "welch_t",
    )


def sample_size_proportion(
    base_rate: float, mde: float, alpha: float = 0.05, power: float = 0.8
) -> int:
    """Per-arm n to detect an ABSOLUTE change ``mde`` from ``base_rate`` (two-sided)."""
    p1 = min(max(base_rate, 1e-6), 1 - 1e-6)
    p2 = min(max(p1 + mde, 1e-6), 1 - 1e-6)
    za, zb = _N.inv_cdf(1 - alpha / 2), _N.inv_cdf(power)
    pbar = (p1 + p2) / 2
    num = za * math.sqrt(2 * pbar * (1 - pbar)) + zb * math.sqrt(p1 * (1 - p1) + p2 * (1 - p2))
    return math.ceil(num * num / (p2 - p1) ** 2)
