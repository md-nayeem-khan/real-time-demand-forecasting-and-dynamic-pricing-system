from feature_repo.spec import (
    DERIVED_FEATURES,
    REQUEST_TIME_FEATURES,
    build_view_specs,
    covered_features,
)
from src.features.engineering import MODEL_FEATURES
from src.features.registry import get_registry


def test_every_model_feature_has_exactly_one_home():
    specs = build_view_specs()
    stored = [f for s in specs for f in s.features]
    assert len(stored) == len(set(stored)), "a feature is defined in two Feast views"
    assert set(MODEL_FEATURES) == covered_features(specs), set(MODEL_FEATURES) ^ covered_features(
        specs
    )
    assert not set(stored) & (set(REQUEST_TIME_FEATURES) | set(DERIVED_FEATURES))


def test_view_ttls_come_from_the_registry():
    reg = get_registry()
    for spec in build_view_specs(reg):
        if spec.name in reg.groups:
            assert spec.ttl_seconds == reg.groups[spec.name].ttl_seconds


def test_online_path_tags_split_streaming_from_batch():
    paths = {s.name: s.tags["online_path"] for s in build_view_specs()}
    assert paths["supply_realtime"] == paths["demand_1m"] == "flink"
    assert paths["historical"] == paths["region_static"] == "batch"
