"""Feature engineering shared by training (pandas, offline) and serving (dict, online).

One implementation per feature family keeps training/serving skew out of the system: the
training pipeline calls the DataFrame functions, the forecast refresher calls
``assemble_online_features`` -- both go through the same arithmetic.

Families: time-based, location-based, historical (leak-free rolling stats) and real-time
(derived from stream aggregates).
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from src.features.regions import (
    RegionMeta,
)  # re-exported: `from src.features.engineering import RegionMeta` still works

TIER_CODE = {"low": 0, "standard": 1, "hot": 2}
PEAK_HOURS = frozenset({7, 8, 9, 17, 18, 19})  # morning / evening commute (docs: time_factor +0.2)


# ------------------------------------------------------------------ time-based
def time_features_df(ts: pd.Series, tz: str = "UTC", holidays: Iterable[str] = ()) -> pd.DataFrame:
    """ts: tz-aware (or naive-UTC) timestamps. Cyclical encodings avoid the 23:00 -> 00:00 cliff."""
    t = pd.DatetimeIndex(ts)
    if t.tz is None:
        t = t.tz_localize("UTC")
    local = t.tz_convert(tz)
    hour = local.hour + local.minute / 60.0
    dow = local.day_of_week
    hol = set(holidays)
    out = pd.DataFrame(
        {
            "hour_of_day": local.hour.astype("int16"),
            "minute_of_hour": local.minute.astype("int16"),
            "day_of_week": dow.astype("int16"),
            "is_weekend": (dow >= 5).astype("int8"),
            "is_peak_hour": np.isin(local.hour, list(PEAK_HOURS)).astype("int8")
            * (dow < 5).astype("int8"),
            "is_holiday": np.array([d in hol for d in local.strftime("%Y-%m-%d")], dtype="int8"),
            "hour_sin": np.sin(2 * math.pi * hour / 24.0),
            "hour_cos": np.cos(2 * math.pi * hour / 24.0),
            "dow_sin": np.sin(2 * math.pi * dow / 7.0),
            "dow_cos": np.cos(2 * math.pi * dow / 7.0),
        }
    )
    out.index = ts.index if isinstance(ts, pd.Series) else range(len(out))
    return out


def time_features(now: datetime, tz: str = "UTC", holidays: Iterable[str] = ()) -> dict[str, float]:
    row = time_features_df(pd.Series([pd.Timestamp(now)]), tz, holidays).iloc[0]
    return {k: (int(v) if "sin" not in k and "cos" not in k else float(v)) for k, v in row.items()}


# -------------------------------------------------------------- location-based
def location_features(meta: RegionMeta, at: datetime | None = None) -> dict[str, float]:
    at = at or datetime.now(UTC)
    offset = at.astimezone(ZoneInfo(meta.timezone)).utcoffset()
    return {
        "latitude": float(meta.latitude),
        "longitude": float(meta.longitude),
        "region_tier": float(TIER_CODE.get(meta.tier, 1)),
        "utc_offset_hours": (offset.total_seconds() / 3600.0) if offset else 0.0,
    }


# ------------------------------------------------------------------ historical
def historical_features_df(
    df: pd.DataFrame, demand_col: str = "demand", ts_col: str = "ts", group_col: str = "region_id"
) -> pd.DataFrame:
    """Leak-free history per region from a regular 1-minute grid.

    Every statistic at time t uses only data strictly BEFORE t (shift(1)); a model trained on
    these can never peek at the value it is asked to predict.
    """
    df = df.sort_values([group_col, ts_col]).reset_index(drop=True)
    out = []
    week, hour = 7 * 24 * 60, 60
    for _, g in df.groupby(group_col, sort=False):
        d = g[demand_col].astype("float64")
        past = d.shift(1)
        feats = pd.DataFrame(index=g.index)
        feats["rolling_avg_7d"] = past.rolling(week, min_periods=hour).mean()
        feats["same_hour_last_week"] = d.shift(week)
        recent = past.rolling(hour, min_periods=10).mean()
        feats["demand_trend"] = recent / feats["rolling_avg_7d"].replace(0, np.nan)
        # seasonality: how busy is this hour-of-week vs the region's overall mean (expanding, past only)
        how = (g[ts_col].dt.day_of_week * 24 + g[ts_col].dt.hour).to_numpy()
        tmp = pd.DataFrame({"how": how, "past": past.to_numpy()})
        hour_mean = tmp.groupby("how")["past"].transform(
            lambda s: s.expanding(min_periods=30).mean()
        )
        overall = past.expanding(min_periods=30).mean()
        feats["seasonality_score"] = hour_mean.to_numpy() / overall.replace(0, np.nan).to_numpy()
        out.append(feats)
    return pd.concat(out).sort_index()


# ------------------------------------------------------------------- real-time
def realtime_derived(
    raw: dict, now_ms: int | None = None, last_booking_ms: int | None = None
) -> dict[str, float]:
    drivers = raw.get("available_drivers")
    bookings = raw.get("booking_count_1min")
    out: dict[str, float] = {}
    if drivers is not None and bookings is not None:
        out["supply_demand_ratio"] = float(bookings) / max(
            float(drivers), 1.0
        )  # eps floor avoids /0
    if last_booking_ms is not None and now_ms is not None:
        out["time_since_last_booking"] = max(0.0, (now_ms - last_booking_ms) / 1000.0)
    return out


def assemble_online_features(
    stored: dict, meta: RegionMeta, now: datetime, holidays: Iterable[str] = ()
) -> dict[str, float | None]:
    """Everything the model needs at serving time: stored groups + computed-on-read families."""
    feats: dict[str, float | None] = dict(stored)
    feats.update(time_features(now, meta.timezone, holidays))
    feats.update(location_features(meta, now))
    feats.update(realtime_derived(stored, int(now.timestamp() * 1000)))
    return feats


# Column order the ML models are trained on -- the contract between feature code and models.
MODEL_FEATURES: list[str] = [
    "hour_of_day",
    "minute_of_hour",
    "day_of_week",
    "is_weekend",
    "is_peak_hour",
    "is_holiday",
    "hour_sin",
    "hour_cos",
    "dow_sin",
    "dow_cos",
    "latitude",
    "longitude",
    "region_tier",
    "utc_offset_hours",
    "rolling_avg_7d",
    "same_hour_last_week",
    "demand_trend",
    "seasonality_score",
    "booking_count_1min",
    "search_count_1min",
    "cancel_count_1min",
    "search_volume_5min",
    "booking_count_5min",
    "cancel_rate_15min",
    "booking_count_15min",
    "available_drivers",
    "busy_drivers",
    "utilization_ratio",
    "supply_demand_ratio",
    "weather_temp",
    "traffic_index",
    "event_score",
]
