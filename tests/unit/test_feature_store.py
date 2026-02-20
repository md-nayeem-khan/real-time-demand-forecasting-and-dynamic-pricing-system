from datetime import UTC, datetime

import fakeredis
import numpy as np
import pandas as pd
import pytest

from src.features.engineering import (
    MODEL_FEATURES,
    RegionMeta,
    assemble_online_features,
    historical_features_df,
    realtime_derived,
    time_features,
    time_features_df,
)
from src.features.registry import (
    FeatureRegistry,
    GroupSpec,
    RegistryError,
    get_registry,
    load_registry,
)
from src.features.store import OnlineFeatureStore


@pytest.fixture
def store():
    clock = {"t": 1_000_000.0}
    s = OnlineFeatureStore(fakeredis.FakeRedis(decode_responses=True), clock=lambda: clock["t"])
    s.clock = clock
    return s


# --------------------------------------------------------------- registry
def test_registry_ttl_never_shorter_than_update_cadence():
    for g in get_registry().groups.values():
        assert g.ttl_seconds >= g.emit_interval_seconds + g.watermark_seconds, g.name
        assert g.max_staleness_seconds >= g.emit_interval_seconds, g.name


def test_realtime_supply_group_meets_issue_targets():
    g = get_registry().groups["supply_realtime"]
    assert 30 <= g.ttl_seconds <= 60 and g.max_staleness_seconds <= 60


def test_registry_rejects_gappy_ttl():
    bad = GroupSpec(
        "g",
        "",
        "flink",
        emit_interval_seconds=60,
        watermark_seconds=30,
        ttl_seconds=60,
        max_staleness_seconds=120,
    )
    with pytest.raises(RegistryError, match="expire between updates"):
        FeatureRegistry({"g": bad}, ["p"])


def test_feature_names_unique_and_cover_model_inputs_from_store():
    reg = get_registry()
    stored = {f.name for f in reg.all_features()}
    computed_on_read = {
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
        "supply_demand_ratio",
    }
    assert set(MODEL_FEATURES) <= stored | computed_on_read
    assert load_registry().all_features()


def test_key_uses_region_hash_tag_so_groups_share_a_cluster_slot():
    reg = get_registry()
    k1, k2 = reg.key("sg-central", "standard_ride", "supply_realtime"), reg.key(
        "sg-central", "standard_ride", "demand_1m"
    )
    assert k1.startswith("features:{sg-central}:") and k2.startswith("features:{sg-central}:")


# ------------------------------------------------------------------ store
def test_write_then_read_roundtrip_with_types_and_age(store):
    store.write(
        "sg-central",
        "standard_ride",
        "supply_realtime",
        {"available_drivers": 45, "busy_drivers": 20, "utilization_ratio": 0.31},
    )
    store.clock["t"] += 12
    v = store.read("sg-central", "standard_ride", ["supply_realtime"])
    snap = v.groups["supply_realtime"]
    assert snap.values == {"available_drivers": 45, "busy_drivers": 20, "utilization_ratio": 0.31}
    assert isinstance(snap.values["available_drivers"], int)
    assert snap.age_seconds == pytest.approx(12.0)
    assert not v.missing_groups


def test_group_ttl_is_applied_per_group(store):
    store.write("r1", "standard_ride", "supply_realtime", {"available_drivers": 1})
    store.write("r1", "standard_ride", "external", {"weather_temp": 20.0})
    reg = get_registry()
    ttl_supply = store.r.pttl(reg.key("r1", "standard_ride", "supply_realtime"))
    ttl_ext = store.r.pttl(reg.key("r1", "standard_ride", "external"))
    assert 0 < ttl_supply <= 60_000 and ttl_ext > 600_000


def test_write_replaces_previous_row_atomically_no_leftover_fields(store):
    store.write(
        "r1", "standard_ride", "demand_1m", {"booking_count_1min": 5, "search_count_1min": 9}
    )
    store.write("r1", "standard_ride", "demand_1m", {"booking_count_1min": 7})
    v = store.read("r1", "standard_ride", ["demand_1m"]).groups["demand_1m"]
    assert v.values["booking_count_1min"] == 7 and v.values["search_count_1min"] is None


def test_older_window_never_overwrites_newer_when_monotonic(store):
    store.write(
        "r1",
        "standard_ride",
        "demand_1m",
        {"booking_count_1min": 10},
        window_end_ms=2000,
        only_if_newer=True,
    )
    assert (
        store.write(
            "r1",
            "standard_ride",
            "demand_1m",
            {"booking_count_1min": 99},
            window_end_ms=1000,
            only_if_newer=True,
        )
        is None
    )  # replay of an older window: ignored
    assert (
        store.read("r1", "standard_ride", ["demand_1m"])
        .groups["demand_1m"]
        .values["booking_count_1min"]
        == 10
    )
    assert store.write(
        "r1",
        "standard_ride",
        "demand_1m",
        {"booking_count_1min": 11},
        window_end_ms=2000,
        only_if_newer=True,
    )  # same window re-applied: idempotent
    assert store.write(
        "r1",
        "standard_ride",
        "demand_1m",
        {"booking_count_1min": 12},
        window_end_ms=3000,
        only_if_newer=True,
    )
    assert (
        store.read("r1", "standard_ride", ["demand_1m"])
        .groups["demand_1m"]
        .values["booking_count_1min"]
        == 12
    )


def test_missing_group_reported_and_unknown_feature_rejected(store):
    v = store.read("nowhere", "standard_ride", ["supply_realtime"])
    assert v.missing_groups == ["supply_realtime"] and v.flat() == {}
    with pytest.raises(KeyError):
        store.write("r1", "standard_ride", "supply_realtime", {"bogus": 1})


def test_stale_groups_detected_by_age(store):
    store.write("r1", "standard_ride", "supply_realtime", {"available_drivers": 3})
    store.clock["t"] += 61
    v = store.read("r1", "standard_ride", ["supply_realtime"])
    assert v.stale_groups(get_registry()) == ["supply_realtime"]


# ------------------------------------------------------------ engineering
def test_time_features_cyclical_and_flags():
    f = time_features(datetime(2026, 1, 12, 8, 30, tzinfo=UTC))  # Monday 08:30 -> peak
    assert (
        f["hour_of_day"] == 8
        and f["day_of_week"] == 0
        and f["is_peak_hour"] == 1
        and f["is_weekend"] == 0
    )
    sat = time_features(datetime(2026, 1, 10, 8, 30, tzinfo=UTC))
    assert sat["is_weekend"] == 1 and sat["is_peak_hour"] == 0
    a = time_features(datetime(2026, 1, 12, 23, 59, tzinfo=UTC))
    b = time_features(datetime(2026, 1, 13, 0, 0, tzinfo=UTC))
    assert abs(a["hour_sin"] - b["hour_sin"]) < 0.02  # 23:59 and 00:00 are close in feature space


def test_time_features_respect_region_timezone_and_holidays():
    ts = pd.Series(pd.to_datetime(["2026-01-01 16:30:00"], utc=True))
    f = time_features_df(ts, tz="Asia/Singapore", holidays=["2026-01-02"])
    assert f["hour_of_day"].iloc[0] == 0 and f["is_holiday"].iloc[0] == 1  # 00:30 SGT on Jan 2


def test_historical_features_never_see_the_current_or_future_value():
    n = 60 * 24 * 9
    ts = pd.date_range("2026-01-01", periods=n, freq="1min", tz="UTC")
    demand = np.full(n, 100.0)
    df = pd.DataFrame({"ts": ts, "region_id": "r1", "demand": demand})
    base = historical_features_df(df)
    spiked = df.copy()
    spiked.loc[n - 1, "demand"] = 1e9  # change only the LAST value
    changed = historical_features_df(spiked)
    pd.testing.assert_frame_equal(base.iloc[:-1], changed.iloc[:-1])  # nothing earlier moved
    # ... and the last row's own features also ignore its own value (strictly past-only)
    pd.testing.assert_frame_equal(base.iloc[[-1]], changed.iloc[[-1]])
    assert base["rolling_avg_7d"].iloc[-1] == pytest.approx(100.0)
    assert base["demand_trend"].iloc[-1] == pytest.approx(1.0)


def test_realtime_derived_handles_zero_supply():
    assert (
        realtime_derived({"available_drivers": 0, "booking_count_1min": 10})["supply_demand_ratio"]
        == 10.0
    )
    assert realtime_derived({"available_drivers": 5}) == {}
    assert realtime_derived({}, now_ms=2000, last_booking_ms=500)["time_since_last_booking"] == 1.5


def test_assemble_online_features_contains_every_family():
    meta = RegionMeta("sg-central", 1.35, 103.82, "Asia/Singapore", "hot")
    f = assemble_online_features(
        {"available_drivers": 40, "booking_count_1min": 80},
        meta,
        datetime(2026, 1, 12, 8, 0, tzinfo=UTC),
    )
    assert (
        f["supply_demand_ratio"] == 2.0 and f["utc_offset_hours"] == 8.0 and f["region_tier"] == 2.0
    )
    assert "hour_sin" in f and f["available_drivers"] == 40
