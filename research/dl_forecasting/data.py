"""Hourly windows for long-horizon forecasting, built from the project's synthetic generator.

The production forecaster (src/ml) predicts 1-60 minutes ahead from minute features. Issue #29
asks about *multi-hour and next-day* demand, so the unit here is the region-hour and the target
is the next ``horizon`` hours (24 = next day). Every model sees the same windows:

* history  -- the last ``lookback`` hours ending at t0 (the forecast origin): demand, event score,
              temperature, calendar. Only what is known at t0.
* future   -- calendar covariates for t0+1..t0+H. Events and weather are NOT known in advance,
              so they are deliberately left out (a real deployment would add weather *forecasts*).
* target   -- demand at t0+1..t0+H.

Level normalisation ("RevIN"): every window is divided by its own trailing-week mean demand and
predictions are multiplied back. The generator has ~0.3 %/day growth, so after a few months test
demand sits above anything seen in training; trees cannot extrapolate a level, networks do it
badly, and dividing by the recent level removes the problem for every model equally.

Splits are temporal on the forecast origin with a purge gap of ``horizon`` hours, so no target
hour of the training set falls inside the validation or test period.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import yaml

from src.ml.data.synthetic import generate_demand

REGIONS_FILE = Path(__file__).resolve().parents[2] / "config" / "regions.yaml"

# history features, in channel order
HIST_FEATURES = ["y", "event", "temp", "hour_sin", "hour_cos", "dow_sin", "dow_cos", "weekend"]
# known-future (calendar) features
FUT_FEATURES = ["hour_sin", "hour_cos", "dow_sin", "dow_cos", "weekend"]


def load_region_dicts() -> list[dict]:
    return yaml.safe_load(REGIONS_FILE.read_text(encoding="utf-8"))["regions"]


def hourly_frame(days: int, seed: int = 7, regions: list[dict] | None = None) -> pd.DataFrame:
    """Region-hour demand with calendar features in each region's local time."""
    regions = regions or load_region_dicts()
    minute = generate_demand(regions, days=days, seed=seed)
    minute["hour"] = minute["ts"].dt.floor("h")
    hourly = (
        minute.groupby(["region_id", "hour"], sort=True)
        .agg(
            demand=("demand", "sum"),
            event=("event_score", "mean"),
            temp=("weather_temp", "mean"),
        )
        .reset_index()
        .rename(columns={"hour": "ts"})
    )
    tz = {r["region_id"]: ZoneInfo(r["timezone"]) for r in regions}
    parts = []
    for rid, g in hourly.groupby("region_id", sort=True):
        g = g.sort_values("ts").copy()
        local = g["ts"].dt.tz_convert(tz[rid])
        h = local.dt.hour.to_numpy()
        d = local.dt.day_of_week.to_numpy()
        g["hour_sin"], g["hour_cos"] = np.sin(2 * np.pi * h / 24), np.cos(2 * np.pi * h / 24)
        g["dow_sin"], g["dow_cos"] = np.sin(2 * np.pi * d / 7), np.cos(2 * np.pi * d / 7)
        g["weekend"] = (d >= 5).astype("float64")
        g["temp"] = (g["temp"] - 27.0) / 3.0  # rough standardisation; constant across splits
        parts.append(g)
    return pd.concat(parts, ignore_index=True)


@dataclass
class Windows:
    """Arrays for one split. Shapes: hist [N, L, Fh], fut [N, H, Ff], y [N, H], level [N]."""

    hist: np.ndarray
    fut: np.ndarray
    y: np.ndarray  # level-normalised targets
    level: np.ndarray  # trailing-week mean demand: multiply predictions by it
    region: np.ndarray  # int code
    origin: np.ndarray  # forecast-origin timestamps (for inspection)

    def __len__(self) -> int:
        return len(self.y)

    def demand(self, normalised: np.ndarray) -> np.ndarray:
        return normalised * self.level[:, None]


@dataclass
class Dataset:
    train: Windows
    val: Windows
    test: Windows
    regions: list[str]
    lookback: int
    horizon: int


def _region_windows(g: pd.DataFrame, lookback: int, horizon: int, stride: int):
    dem = g["demand"].to_numpy("float64")
    hist_raw = g[HIST_FEATURES[1:]].to_numpy("float64")
    fut_raw = g[FUT_FEATURES].to_numpy("float64")
    origins = np.arange(lookback - 1, len(g) - horizon, stride)
    hist, fut, ys, levels = [], [], [], []
    for t0 in origins:
        past = slice(t0 - lookback + 1, t0 + 1)
        level = max(dem[t0 - min(lookback, 168) + 1 : t0 + 1].mean(), 1.0)
        hist.append(np.column_stack([dem[past] / level, hist_raw[past]]))
        fut.append(fut_raw[t0 + 1 : t0 + 1 + horizon])
        ys.append(dem[t0 + 1 : t0 + 1 + horizon] / level)
        levels.append(level)
    return (
        np.asarray(hist, "float32"),
        np.asarray(fut, "float32"),
        np.asarray(ys, "float32"),
        np.asarray(levels, "float64"),
        g["ts"].to_numpy()[origins],
    )


def build_dataset(
    frame: pd.DataFrame,
    lookback: int = 168,
    horizon: int = 24,
    train_frac: float = 0.70,
    val_frac: float = 0.15,
    stride: int = 1,
) -> Dataset:
    regions = sorted(frame["region_id"].unique())
    ts = np.sort(frame["ts"].unique())
    n = len(ts)
    # boundaries on the forecast origin; purge = horizon so targets never cross a boundary
    t_train_end = ts[int(n * train_frac) - horizon]
    t_val_start = ts[int(n * train_frac)]
    t_val_end = ts[int(n * (train_frac + val_frac)) - horizon]
    t_test_start = ts[int(n * (train_frac + val_frac))]

    buckets: dict[str, list] = {"train": [], "val": [], "test": []}
    for code, rid in enumerate(regions):
        g = frame[frame["region_id"] == rid].sort_values("ts").reset_index(drop=True)
        hist, fut, y, level, origin = _region_windows(g, lookback, horizon, stride)
        reg = np.full(len(y), code, dtype="int64")
        masks = {
            "train": origin <= t_train_end,
            "val": (origin >= t_val_start) & (origin <= t_val_end),
            "test": origin >= t_test_start,
        }
        for name, m in masks.items():
            buckets[name].append((hist[m], fut[m], y[m], level[m], reg[m], origin[m]))

    def stack(parts) -> Windows:
        cols = list(zip(*parts, strict=True))
        return Windows(*(np.concatenate(c) for c in cols))

    return Dataset(
        stack(buckets["train"]),
        stack(buckets["val"]),
        stack(buckets["test"]),
        regions,
        lookback,
        horizon,
    )
