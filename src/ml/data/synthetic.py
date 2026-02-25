"""Synthetic minute-level demand for local development, tests and CI.

Real history does not exist on day one, so the training pipeline needs a generator with
realistic structure (otherwise the pipeline is untestable). It produces everything the
feature store would hold for a region-minute: demand counters, supply, and external signals.

Structure: commute peaks + weekday/weekend + slow growth + rain episodes (+25%) + local events
(+60%) with Poisson noise. The *signal-to-noise* is deliberately realistic, so the MAPE a model
reaches here is indicative of the pipeline's correctness, NOT a forecast of production accuracy.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd


def demand_multiplier(local_hour):
    """Two commute peaks over a flat daytime base, quiet at night (vectorised)."""
    h = np.asarray(local_hour, dtype="float64")
    morning = np.exp(-((h - 8.0) ** 2) / 2.5)
    evening = np.exp(-((h - 18.0) ** 2) / 3.5)
    return 0.35 + 0.9 * morning + 1.1 * evening + 0.25 * np.exp(-((h - 13.0) ** 2) / 8)


def _episodes(rng, n: int, per_day: float, min_len: int, max_len: int) -> np.ndarray:
    """Boolean mask with random episodes (e.g. rain) of min..max minutes."""
    mask = np.zeros(n, dtype=bool)
    for _ in range(rng.poisson(per_day * n / 1440)):
        start = int(rng.integers(0, n))
        mask[start : start + int(rng.integers(min_len, max_len))] = True
    return mask


def generate_demand(
    regions: list[dict], start: datetime | None = None, days: int = 14, seed: int = 7
) -> pd.DataFrame:
    start = start or datetime(2026, 1, 5, tzinfo=UTC)  # a Monday
    rng = np.random.default_rng(seed)
    n = days * 1440
    ts = pd.date_range(start, periods=n, freq="1min", tz="UTC")
    frames = []
    for r in regions:
        tz = ZoneInfo(r["timezone"])
        local = ts.tz_convert(tz)
        hour = local.hour + local.minute / 60.0
        weekend = np.asarray(local.day_of_week >= 5)
        base = float(r["base_demand"])

        rain = _episodes(rng, n, per_day=0.8, min_len=60, max_len=180)
        event = _episodes(rng, n, per_day=0.5, min_len=120, max_len=240)
        mult = (
            demand_multiplier(hour)
            * np.where(weekend, 0.82, 1.0)
            * (1 + 0.003 * np.arange(n) / 1440)
        )
        lam = base * mult * np.where(rain, 1.25, 1.0) * np.where(event, 1.6, 1.0)

        demand = rng.poisson(lam)
        search = rng.poisson(lam * 4.5)
        cancel = rng.binomial(demand, 0.08)
        weather_temp = (
            29 - 3.5 * rain + rng.normal(0, 0.7, n) + 2.0 * np.sin(2 * math.pi * (hour - 14) / 24)
        )
        traffic = np.clip(
            0.25 + 0.45 * demand_multiplier(hour) / 1.7 + rng.normal(0, 0.05, n), 0, 1
        )
        event_score = np.where(event, np.clip(rng.normal(0.8, 0.1, n), 0, 1), 0.0)

        fleet = max(10, int(base / 8))
        norm = np.clip(lam / (base * 1.7), 0, 1.2)
        busy = np.clip(
            fleet * (0.2 + 0.55 * norm) + rng.normal(0, fleet * 0.03, n), 0, fleet
        ).round()
        avail = np.clip(fleet - busy - rng.integers(0, max(2, fleet // 10), n), 0, fleet).round()
        util = busy / np.maximum(busy + avail, 1)

        frames.append(
            pd.DataFrame(
                {
                    "ts": ts,
                    "region_id": r["region_id"],
                    "product_type": "standard_ride",
                    "demand": demand.astype("float64"),
                    "booking_count_1min": demand.astype("float64"),
                    "search_count_1min": search.astype("float64"),
                    "cancel_count_1min": cancel.astype("float64"),
                    "available_drivers": avail,
                    "busy_drivers": busy,
                    "utilization_ratio": util,
                    "weather_temp": weather_temp,
                    "traffic_index": traffic,
                    "event_score": event_score,
                }
            )
        )
    df = pd.concat(frames, ignore_index=True)
    g = df.groupby("region_id", sort=False)
    # windowed aggregates exactly as the Flink job defines them (trailing windows)
    df["booking_count_5min"] = g["booking_count_1min"].transform(
        lambda s: s.rolling(5, min_periods=1).sum()
    )
    df["search_volume_5min"] = g["search_count_1min"].transform(
        lambda s: s.rolling(5, min_periods=1).sum()
    )
    df["booking_count_15min"] = g["booking_count_1min"].transform(
        lambda s: s.rolling(15, min_periods=1).sum()
    )
    cancels15 = g["cancel_count_1min"].transform(lambda s: s.rolling(15, min_periods=1).sum())
    df["cancel_rate_15min"] = (cancels15 / df["booking_count_15min"].clip(lower=1)).clip(upper=1.0)
    return df


def inject_dirt(
    df: pd.DataFrame,
    seed: int = 0,
    gap_minutes: int = 30,
    n_gaps: int = 3,
    n_dupes: int = 50,
    n_outliers: int = 20,
) -> pd.DataFrame:
    """Make the data look like the real pipeline's output: gaps, duplicates, sensor spikes, bad rows."""
    rng = np.random.default_rng(seed)
    out = df.copy()
    for _ in range(n_gaps):  # outage: rows missing entirely
        i = int(rng.integers(1000, len(out) - 1000 - gap_minutes))
        out = out.drop(out.index[i : i + gap_minutes])
    out = pd.concat([out, out.sample(n_dupes, random_state=seed)])  # at-least-once => duplicates
    idx = rng.choice(out.index.to_numpy(), n_outliers, replace=False)
    out.loc[out.index.isin(idx), "demand"] = out["demand"].max() * 50  # spike
    bad = rng.choice(out.index.to_numpy(), 5, replace=False)
    out.loc[out.index.isin(bad), "available_drivers"] = np.nan
    out.loc[out.index[:2], "demand"] = -5  # impossible value
    return out.sample(frac=1.0, random_state=seed)  # shuffled: ETL must not rely on input order
