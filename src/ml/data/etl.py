"""ETL: raw minute aggregates -> clean, regular, feature-complete, leak-free training frames.

Stages (each returns the frame plus a small report so the run is auditable in MLflow):
  clean        drop invalid rows, de-duplicate, winsorise sensor spikes (per region, robust)
  regularise   force a gap-free 1-minute grid per region (so lags/shifts mean what they say)
  impute       short gaps interpolated, longer ones carried forward with a cap; leftovers dropped
  featurise    time / location / historical / real-time features (shared with serving)
  targets      y_h = demand[t + h] per horizon
  split        TEMPORAL train/val/test with a purge gap of max(horizon) -- no target leakage
  normalise    scaler fitted on TRAIN ONLY
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from src.features.engineering import (
    MODEL_FEATURES,
    RegionMeta,
    historical_features_df,
    location_features,
    time_features_df,
)

COUNT_COLS = [
    "demand",
    "booking_count_1min",
    "search_count_1min",
    "cancel_count_1min",
    "booking_count_5min",
    "search_volume_5min",
    "booking_count_15min",
    "available_drivers",
    "busy_drivers",
]
FILL_COLS = COUNT_COLS + [
    "utilization_ratio",
    "cancel_rate_15min",
    "weather_temp",
    "traffic_index",
    "event_score",
]
MAX_INTERPOLATE_MIN = 5
MAX_FFILL_MIN = 60


@dataclass
class EtlReport:
    rows_in: int = 0
    rows_out: int = 0
    invalid_dropped: int = 0
    duplicates_dropped: int = 0
    outliers_clipped: int = 0
    gap_rows_created: int = 0
    imputed_cells: int = 0
    unrecoverable_dropped: int = 0

    def as_dict(self) -> dict[str, int]:
        return dict(vars(self))


def clean(df: pd.DataFrame, rep: EtlReport, outlier_mad: float = 12.0) -> pd.DataFrame:
    rep.rows_in = len(df)
    df = df.copy()
    df["ts"] = pd.to_datetime(df["ts"], utc=True, errors="coerce")
    n0 = len(df)
    df = df.dropna(subset=["ts", "region_id"])
    invalid = n0 - len(df)
    for c in (c for c in COUNT_COLS if c in df):
        neg = df[c] < 0
        invalid += int(neg.sum())
        df.loc[neg, c] = (
            np.nan
        )  # a negative count is a pipeline bug, not data: blank it, impute later
    rep.invalid_dropped = invalid
    n1 = len(df)
    # at-least-once delivery => duplicates; keep the LAST observation per (region, minute)
    df = df.sort_values(["region_id", "ts"]).drop_duplicates(["region_id", "ts"], keep="last")
    rep.duplicates_dropped = n1 - len(df)
    # winsorise spikes per region with a robust (median/MAD) bound -- NOT mean/std, which the spike itself skews
    clipped = 0
    for c in (c for c in COUNT_COLS if c in df):
        g = df.groupby("region_id")[c]
        med = g.transform("median")
        mad = g.transform(lambda s: (s - s.median()).abs().median()).clip(lower=1.0)
        hi = med + outlier_mad * 1.4826 * mad
        mask = df[c] > hi
        clipped += int(mask.sum())
        df.loc[mask, c] = hi[mask]
    rep.outliers_clipped = clipped
    return df


def regularise(df: pd.DataFrame, rep: EtlReport) -> pd.DataFrame:
    """Reindex every region onto an unbroken 1-minute grid (gaps become explicit NaN rows)."""
    frames = []
    before = len(df)
    for rid, g in df.groupby("region_id", sort=False):
        grid = pd.date_range(g["ts"].min(), g["ts"].max(), freq="1min", tz="UTC")
        g = g.set_index("ts").reindex(grid)
        g["region_id"] = rid
        g["product_type"] = (
            g["product_type"].ffill().bfill() if "product_type" in g else "standard_ride"
        )
        g.index.name = "ts"
        frames.append(g.reset_index())
    out = pd.concat(frames, ignore_index=True)
    rep.gap_rows_created = len(out) - before
    return out


def impute(df: pd.DataFrame, rep: EtlReport) -> pd.DataFrame:
    df = df.copy()
    cols = [c for c in FILL_COLS if c in df]
    before = int(df[cols].isna().sum().sum())
    out = []
    for _, g in df.groupby("region_id", sort=False):
        g = g.sort_values("ts").copy()
        g[cols] = g[cols].interpolate(
            method="linear", limit=MAX_INTERPOLATE_MIN, limit_area="inside"
        )
        g[cols] = g[cols].ffill(limit=MAX_FFILL_MIN)
        out.append(g)
    df = pd.concat(out, ignore_index=True)
    rep.imputed_cells = before - int(df[cols].isna().sum().sum())
    n = len(df)
    df = df.dropna(subset=["demand"]).reset_index(
        drop=True
    )  # a long outage is NOT invented -- it's dropped
    rep.unrecoverable_dropped = n - len(df)
    return df


def featurise(
    df: pd.DataFrame, regions: dict[str, RegionMeta], holidays: list[str] | None = None
) -> pd.DataFrame:
    parts = []
    for rid, g in df.groupby("region_id", sort=False):
        meta = regions.get(rid, RegionMeta(rid, 0.0, 0.0))
        g = g.sort_values("ts").reset_index(drop=True)
        tf = time_features_df(g["ts"], meta.timezone, holidays or [])
        lf = location_features(meta, g["ts"].iloc[0].to_pydatetime())
        for k, v in lf.items():
            g[k] = v
        hist = historical_features_df(g)
        g = pd.concat([g, tf.reset_index(drop=True), hist.reset_index(drop=True)], axis=1)
        g["supply_demand_ratio"] = g["booking_count_1min"] / g["available_drivers"].clip(lower=1)
        parts.append(g)
    return pd.concat(parts, ignore_index=True)


def add_targets(df: pd.DataFrame, horizons: list[int]) -> pd.DataFrame:
    df = df.sort_values(["region_id", "ts"]).reset_index(drop=True)
    for h in horizons:
        df[f"y_h{h}"] = df.groupby("region_id")["demand"].shift(-h)
    return df


@dataclass
class Splits:
    train: pd.DataFrame
    val: pd.DataFrame
    test: pd.DataFrame
    boundaries: dict[str, str]


def temporal_split(
    df: pd.DataFrame, train_frac: float, val_frac: float, purge_minutes: int
) -> Splits:
    """Chronological split by TIME (not row count, which would let one region's rows leak into another's future).
    ``purge_minutes`` (>= largest horizon) is removed on each side of a boundary: a training row at t has
    its label at t+h, which must not fall inside validation/test."""
    lo, hi = df["ts"].min(), df["ts"].max()
    span = hi - lo
    t_val = lo + span * train_frac
    t_test = lo + span * (train_frac + val_frac)
    gap = pd.Timedelta(minutes=purge_minutes)
    train = df[df["ts"] < t_val - gap]
    val = df[(df["ts"] >= t_val) & (df["ts"] < t_test - gap)]
    test = df[df["ts"] >= t_test]
    return Splits(
        train,
        val,
        test,
        {
            "train_end": str(t_val - gap),
            "val_start": str(t_val),
            "val_end": str(t_test - gap),
            "test_start": str(t_test),
        },
    )


class Normalizer:
    """z-score scaler. fit() sees TRAIN ONLY; transform() reuses those moments everywhere else."""

    def __init__(self, columns: list[str]):
        self.columns = columns
        self.mean: dict[str, float] = {}
        self.std: dict[str, float] = {}

    def fit(self, df: pd.DataFrame) -> Normalizer:
        for c in self.columns:
            s = df[c].astype("float64")
            self.mean[c] = float(s.mean())
            self.std[c] = float(s.std(ddof=0)) or 1.0
        return self

    def transform(self, df: pd.DataFrame) -> pd.DataFrame:
        out = df.copy()
        for c in self.columns:
            out[c] = (out[c].astype("float64") - self.mean[c]) / self.std[c]
        return out

    def save(self, path: str | Path) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(
            json.dumps({"columns": self.columns, "mean": self.mean, "std": self.std}, indent=2),
            encoding="utf-8",
        )

    @classmethod
    def load(cls, path: str | Path) -> Normalizer:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        n = cls(d["columns"])
        n.mean, n.std = d["mean"], d["std"]
        return n


CONTINUOUS_FOR_SCALING = [
    "rolling_avg_7d",
    "same_hour_last_week",
    "booking_count_1min",
    "search_count_1min",
    "cancel_count_1min",
    "search_volume_5min",
    "booking_count_5min",
    "booking_count_15min",
    "available_drivers",
    "busy_drivers",
    "weather_temp",
    "supply_demand_ratio",
]


def run_etl(
    raw: pd.DataFrame,
    regions: dict[str, RegionMeta],
    horizons: list[int],
    train_frac: float = 0.7,
    val_frac: float = 0.15,
    holidays: list[str] | None = None,
    min_history_minutes: int = 60,
) -> tuple[Splits, EtlReport]:
    rep = EtlReport()
    df = clean(raw, rep)
    df = regularise(df, rep)
    df = impute(df, rep)
    df = featurise(df, regions, holidays)
    df = add_targets(df, horizons)
    first_ok = df.groupby("region_id")["ts"].transform("min") + pd.Timedelta(
        minutes=min_history_minutes
    )
    df = df[df["ts"] >= first_ok]  # warm-up rows have no history features
    needed = MODEL_FEATURES + [f"y_h{h}" for h in horizons]
    n = len(df)
    # Targets are only missing at the very end of each region's history (t + h beyond the data).
    # Feature NaNs (e.g. 7-day history not yet available) are LEFT AS NaN: XGBoost handles them natively
    # and dropping would discard the whole first week of data.
    df = df.dropna(subset=[f"y_h{h}" for h in horizons])
    rep.unrecoverable_dropped += n - len(df)
    rep.rows_out = len(df)
    splits = temporal_split(df, train_frac, val_frac, purge_minutes=max(horizons))
    assert all(c in df for c in needed), set(needed) - set(df)
    return splits, rep
