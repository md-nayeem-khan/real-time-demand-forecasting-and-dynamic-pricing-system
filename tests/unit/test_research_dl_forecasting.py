"""Issue #29: the long-horizon windows are leak-free and every model runs end to end."""

from __future__ import annotations

import numpy as np
import pytest

from research.dl_forecasting.data import FUT_FEATURES, HIST_FEATURES, build_dataset, hourly_frame
from research.dl_forecasting.models import DirectXGBoost, SeasonalNaive, xgb_features

REGIONS = [
    {"region_id": "a", "timezone": "Asia/Singapore", "base_demand": 300},
    {"region_id": "b", "timezone": "Asia/Dhaka", "base_demand": 100},
]


@pytest.fixture(scope="module")
def ds():
    frame = hourly_frame(days=21, seed=1, regions=REGIONS)
    return build_dataset(frame, lookback=168, horizon=24)


def test_hourly_frame_has_calendar_in_local_time():
    f = hourly_frame(days=8, seed=1, regions=REGIONS)
    assert len(f) == 2 * 8 * 24
    assert f["demand"].min() >= 0
    assert set(FUT_FEATURES) <= set(f.columns)


def test_splits_are_temporal_with_a_purge_gap(ds):
    h = ds.horizon
    # no training TARGET hour reaches the validation period's first origin
    assert ds.train.origin.max() + np.timedelta64(h, "h") <= ds.val.origin.min()
    assert ds.val.origin.max() + np.timedelta64(h, "h") <= ds.test.origin.min()
    assert ds.train.hist.shape[1:] == (168, len(HIST_FEATURES))
    assert ds.train.fut.shape[1:] == (24, len(FUT_FEATURES))


def test_windows_are_level_normalised_and_invertible(ds):
    w = ds.test
    # trailing-week mean of the normalised history is 1 by construction
    assert np.allclose(w.hist[:, -168:, 0].mean(1), 1.0, atol=1e-3)
    assert np.allclose(w.demand(w.y) / w.level[:, None], w.y)


def test_seasonal_naive_reads_the_same_hour_last_week(ds):
    w = ds.test
    p = SeasonalNaive().predict(w)
    assert p.shape == w.y.shape
    assert np.array_equal(p[:, 0], w.hist[:, 168 - 168, 0])


def test_direct_xgboost_fits_requested_horizons_only(ds):
    xg = DirectXGBoost([1, 24], n_estimators=20).fit(ds.train, ds.val)
    p = xg.predict(ds.test)
    assert np.isfinite(p[:, 0]).all() and np.isfinite(p[:, 23]).all()
    assert np.isnan(p[:, 5]).all()
    assert xgb_features(ds.test, 24).shape[0] == len(ds.test)
    assert xg.n_params() > 0


def test_networks_train_and_predict():
    torch = pytest.importorskip("torch")
    from research.dl_forecasting.models import (
        LSTMForecaster,
        TransformerForecaster,
        n_params,
        predict_network,
        train_network,
    )

    frame = hourly_frame(days=14, seed=2, regions=REGIONS)
    d = build_dataset(frame, lookback=168, horizon=6, stride=3)
    torch.manual_seed(0)
    for net in (
        LSTMForecaster(len(HIST_FEATURES), len(FUT_FEATURES), 6, 2, hidden=16),
        TransformerForecaster(len(HIST_FEATURES), len(FUT_FEATURES), 6, 2, 168, d_model=16),
    ):
        res = train_network(net, d.train, d.val, epochs=2, batch_size=64)
        p = predict_network(net, d.test)
        assert p.shape == d.test.y.shape and (p >= 0).all()
        assert res.epochs >= 1 and n_params(net) > 0
    with pytest.raises(ValueError):
        TransformerForecaster(len(HIST_FEATURES), len(FUT_FEATURES), 6, 2, 100, patch=12)
