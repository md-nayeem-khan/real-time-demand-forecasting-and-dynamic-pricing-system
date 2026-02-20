import numpy as np
import pandas as pd
import pytest

from src.features.engineering import MODEL_FEATURES
from src.features.regions import load_region_rows, load_regions
from src.ml.data.etl import run_etl
from src.ml.data.synthetic import generate_demand
from src.ml.validation import cv, stats
from src.ml.validation.run import GateConfig, split_by_boundaries, validate


# ------------------------------------------------------------------ stats
def test_diebold_mariano_detects_a_real_difference_and_ignores_noise():
    rng = np.random.default_rng(0)
    base = np.abs(rng.normal(0.10, 0.03, 4000))
    better = base - 0.02  # A is uniformly 2pp better
    r = stats.diebold_mariano(better, base, horizon=5)
    assert r.better == "A" and r.p_value < 0.001 and r.mean_loss_diff == pytest.approx(-0.02)
    same = stats.diebold_mariano(base, base + rng.normal(0, 0.001, 4000), horizon=5)
    assert same.better == "tie"
    with pytest.raises(ValueError):
        stats.diebold_mariano(np.ones(10), np.zeros(10))


def test_dm_accounts_for_autocorrelation():
    """With strongly autocorrelated loss differences the HAC test must be MORE conservative than a naive t-test."""
    rng = np.random.default_rng(1)
    e = rng.normal(size=3000)
    d = np.zeros(3000)
    for i in range(1, 3000):  # AR(1), phi=0.95, true mean 0
        d[i] = 0.95 * d[i - 1] + e[i] * 0.01
    a, b = d + 0.1, np.full(3000, 0.1)
    naive_p = 2 * (
        1 - __import__("scipy.stats").stats.norm.cdf(abs(d.mean() / (d.std() / np.sqrt(3000))))
    )
    assert stats.diebold_mariano(a, b, horizon=1).p_value > naive_p


def test_block_bootstrap_ci_contains_truth_and_is_wider_under_autocorrelation():
    rng = np.random.default_rng(2)
    iid = rng.normal(0.10, 0.05, 3000)
    p, lo, hi = stats.block_bootstrap_ci(iid, n_boot=300)
    se = iid.std() / np.sqrt(3000)
    assert lo < iid.mean() < hi and p == pytest.approx(iid.mean())
    assert (
        0.6 * 2 * 1.96 * se < hi - lo < 1.6 * 2 * 1.96 * se
    )  # ~ the textbook interval for iid data
    ar = np.zeros(3000)
    for i in range(1, 3000):
        ar[i] = 0.9 * ar[i - 1] + rng.normal(0, 0.05)
    _, lo2, hi2 = stats.block_bootstrap_ci(ar + 0.1, n_boot=300)
    naive_half = 1.96 * ar.std() / np.sqrt(3000)
    assert (
        hi2 - lo2
    ) / 2 > 1.5 * naive_half  # block bootstrap does not pretend minutes are independent


def test_paired_daily_wilcoxon_needs_enough_days():
    ts = pd.Series(pd.date_range("2026-01-01", periods=2 * 1440, freq="1min", tz="UTC"))
    out = stats.paired_daily_wilcoxon(ts, np.ones(len(ts)), np.zeros(len(ts)))
    assert out["p_value"] is None
    ts = pd.Series(pd.date_range("2026-01-01", periods=10 * 1440, freq="1min", tz="UTC"))
    rng = np.random.default_rng(0)
    a = rng.normal(0.08, 0.005, len(ts))
    assert stats.paired_daily_wilcoxon(ts, a, a + 0.05)["p_value"] < 0.05


def test_ljung_box_flags_autocorrelated_residuals():
    rng = np.random.default_rng(3)
    white = rng.normal(size=2000)
    assert stats.residual_autocorrelation(white)["p_value"] > 0.01
    ar = np.cumsum(rng.normal(size=2000)) * 0.1
    assert stats.residual_autocorrelation(ar)["p_value"] < 1e-6


# ------------------------------------------------------------- cv/backtest
def test_expanding_window_folds_are_chronological_with_purge_gap():
    ts = pd.Series(pd.date_range("2026-01-01", periods=14 * 1440, freq="1min", tz="UTC"))
    folds = cv.expanding_window_folds(ts, n_splits=4, test_days=1, purge_minutes=60)
    assert len(folds) == 4
    for a, b in zip(folds, folds[1:], strict=False):
        assert (
            b.test_start >= a.test_end and b.train_end > a.train_end
        )  # expanding, non-overlapping tests
    for f in folds:
        assert f.test_start - f.train_end == pd.Timedelta(minutes=60)  # purge gap
        assert f.train_end < f.test_start < f.test_end
    with pytest.raises(ValueError):
        cv.expanding_window_folds(ts[: 3 * 1440], n_splits=4, min_train_days=5)


def test_horizon_decay_flags_a_cliff():
    ok = cv.horizon_decay({1: {"mape": 0.05}, 5: {"mape": 0.06}, 60: {"mape": 0.09}})
    assert ok["monotone_non_decreasing_within_1pp"]
    bad = cv.horizon_decay({1: {"mape": 0.12}, 5: {"mape": 0.05}})
    assert not bad["monotone_non_decreasing_within_1pp"]


# -------------------------------------------------------------------- gate
class FakeModel:
    """Duck-typed MultiHorizonModel: predictions = truth x factor (+ noise)."""

    def __init__(self, factor=1.0, noise=0.05, horizons=(1,), seed=0):
        self.horizons, self.factor, self.noise, self.features = (
            list(horizons),
            factor,
            noise,
            MODEL_FEATURES,
        )
        self.rng = np.random.default_rng(seed)

    def predict(self, df):
        return pd.DataFrame(
            {
                f"h{h}": df[f"y_h{h}"].to_numpy()
                * self.factor
                * (1 + self.rng.normal(0, self.noise, len(df)))
                for h in self.horizons
            },
            index=df.index,
        )


@pytest.fixture(scope="module")
def frame():
    regions = {r.region_id: r for r in load_regions()}
    raw = generate_demand(load_region_rows()[:2], days=18, seed=21)
    s, _ = run_etl(raw, regions, horizons=[1], train_frac=0.6, val_frac=0.15)
    return pd.concat([s.train, s.val, s.test]), s.boundaries


def test_gate_passes_a_good_model_and_fails_a_biased_one(frame):
    df, b = frame
    good = validate(FakeModel(1.0, 0.05), df, b, GateConfig(bootstrap=100), run_cv=False)
    assert good["passed"], good["failed"]
    biased = validate(
        FakeModel(1.40, 0.05), df, b, GateConfig(bootstrap=100), run_cv=False
    )  # +40% over-forecast
    assert not biased["passed"]
    assert any(n.endswith(":bias") for n in biased["failed"]) and any(
        n.endswith("mape<target") for n in biased["failed"]
    )


def test_gate_rejects_a_model_that_is_not_better_than_the_baselines(frame):
    df, b = frame
    noisy = validate(FakeModel(1.0, 0.45), df, b, GateConfig(bootstrap=100), run_cv=False)
    assert not noisy["passed"] and any("beats_" in n or "mape" in n for n in noisy["failed"])


def test_gate_blocks_regression_against_champion(frame):
    df, b = frame
    champion = FakeModel(1.0, 0.04, seed=5)
    worse = validate(
        FakeModel(1.0, 0.09, seed=6),
        df,
        b,
        GateConfig(bootstrap=100),
        champion=champion,
        run_cv=False,
    )
    assert "h1:not_worse_than_champion" in worse["failed"]
    better = validate(
        FakeModel(1.0, 0.03, seed=7),
        df,
        b,
        GateConfig(bootstrap=100),
        champion=FakeModel(1.0, 0.06, seed=8),
        run_cv=False,
    )
    assert "h1:not_worse_than_champion" not in better["failed"]


def test_split_by_boundaries_reproduces_training_splits(frame):
    df, b = frame
    tr, va, te = split_by_boundaries(df, b)
    assert tr["ts"].max() < va["ts"].min() and va["ts"].max() < te["ts"].min() and len(te) > 1000
