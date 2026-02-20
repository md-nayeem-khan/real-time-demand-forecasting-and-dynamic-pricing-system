import numpy as np
import pandas as pd
import pytest

from src.features.engineering import MODEL_FEATURES, RegionMeta
from src.features.regions import load_region_rows, load_regions
from src.ml.data.etl import (
    EtlReport,
    Normalizer,
    clean,
    impute,
    regularise,
    run_etl,
    temporal_split,
)
from src.ml.data.synthetic import generate_demand, inject_dirt

REGIONS = {r.region_id: r for r in load_regions()}


@pytest.fixture(scope="module")
def raw():
    return generate_demand(load_region_rows()[:2], days=10, seed=3)


def test_synthetic_data_has_realistic_structure(raw):
    r = raw[raw.region_id == "sg-central"].copy()
    r["hour"] = r["ts"].dt.tz_convert("Asia/Singapore").dt.hour
    by_hour = r.groupby("hour")["demand"].mean()
    assert by_hour.loc[18] > 2 * by_hour.loc[3]  # evening peak vs night
    assert raw["demand"].min() >= 0 and raw["utilization_ratio"].between(0, 1).all()
    assert raw.groupby("region_id").size().nunique() == 1


def test_clean_removes_duplicates_negatives_and_spikes():
    base = generate_demand(load_region_rows()[:1], days=3, seed=1)
    dirty = inject_dirt(base, seed=1, n_gaps=0)
    rep = EtlReport()
    out = clean(dirty, rep)
    assert rep.duplicates_dropped == 50 and rep.outliers_clipped >= 20 and rep.invalid_dropped >= 2
    assert out.duplicated(["region_id", "ts"]).sum() == 0
    assert out["demand"].max() < base["demand"].max() * 3  # the 50x spike is gone


def test_regularise_creates_explicit_gaps_and_impute_fills_short_ones_only():
    base = generate_demand(load_region_rows()[:1], days=2, seed=1)
    holey = base.drop(base.index[500:503]).drop(base.index[1000:1200])  # 3-min gap + 200-min outage
    rep = EtlReport()
    reg = regularise(holey, rep)
    assert rep.gap_rows_created == 203 and reg["demand"].isna().sum() == 203
    out = impute(reg, rep)
    assert out["demand"].isna().sum() == 0
    assert len(out) == len(reg) - rep.unrecoverable_dropped
    ts = out["ts"]
    assert not (
        (ts >= base["ts"].iloc[1080]) & (ts <= base["ts"].iloc[1150])
    ).any()  # deep in the outage: NOT invented
    assert (
        (ts >= base["ts"].iloc[500]) & (ts <= base["ts"].iloc[502])
    ).sum() == 3  # short gap: interpolated


def test_full_etl_on_dirty_data_yields_clean_ordered_leak_free_splits():
    base = generate_demand(load_region_rows()[:2], days=12, seed=5)
    dirty = inject_dirt(base, seed=5)
    splits, rep = run_etl(dirty, REGIONS, horizons=[1, 15, 60])
    assert rep.rows_in > rep.rows_out > 0 and rep.duplicates_dropped >= 50
    tr, va, te = splits.train, splits.val, splits.test
    assert len(tr) and len(va) and len(te)
    # strictly chronological, with the purge gap (largest horizon = 60 min) honoured
    assert tr["ts"].max() + pd.Timedelta(minutes=60) <= va["ts"].min()
    assert va["ts"].max() + pd.Timedelta(minutes=60) <= te["ts"].min()
    # no label of a train row can fall inside validation
    assert (tr["ts"] + pd.Timedelta(minutes=60)).max() < va["ts"].min()
    for c in MODEL_FEATURES:
        assert c in tr
    for h in (1, 15, 60):
        assert tr[f"y_h{h}"].notna().all() and va[f"y_h{h}"].notna().all()


def test_target_alignment_exact():
    base = generate_demand(load_region_rows()[:1], days=4, seed=2)
    splits, _ = run_etl(base, REGIONS, horizons=[5])
    g = splits.train.sort_values("ts")
    lhs = g["y_h5"].iloc[:-5].to_numpy()
    rhs = g["demand"].iloc[5:].to_numpy()
    assert np.allclose(lhs, rhs)


def test_normalizer_is_fit_on_train_only():
    tr = pd.DataFrame({"a": [1.0, 2.0, 3.0], "b": [10.0, 10.0, 10.0]})
    te = pd.DataFrame({"a": [100.0], "b": [10.0]})
    n = Normalizer(["a", "b"]).fit(tr)
    assert n.mean["a"] == 2.0
    z = n.transform(te)
    assert z["a"].iloc[0] > 50  # test outliers are NOT absorbed into the scaler
    assert z["b"].iloc[0] == 0.0  # zero-variance column does not divide by zero


def test_temporal_split_rejects_overlap_by_construction():
    ts = pd.date_range("2026-01-01", periods=1000, freq="1min", tz="UTC")
    df = pd.DataFrame({"ts": ts, "x": range(1000)})
    s = temporal_split(df, 0.6, 0.2, purge_minutes=30)
    assert s.train["ts"].max() < s.val["ts"].min() < s.val["ts"].max() < s.test["ts"].min()
    assert len(s.train) + len(s.val) + len(s.test) <= 1000


def test_unknown_region_gets_neutral_metadata():
    base = generate_demand(load_region_rows()[:1], days=3, seed=2)
    splits, _ = run_etl(base, {}, horizons=[1])
    assert len(splits.train) > 0 and RegionMeta("x", 0, 0).tier == "standard"
