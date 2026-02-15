"""Feast objects (run `feast apply` from this directory, or `python scripts/feast_materialize.py`)."""

from __future__ import annotations

from datetime import timedelta

from feast import Entity, FeatureService, FeatureView, Field, FileSource
from feast.types import Float32, Int64

from feature_repo.spec import ENTITY_KEY, TIMESTAMP_FIELD, build_view_specs

_DTYPES = {"int": Int64, "float": Float32}

region_product = Entity(
    name=ENTITY_KEY,
    join_keys=[ENTITY_KEY],
    description="A pricing cell: '<region_id>:<product_type>'",
)

feature_views: list[FeatureView] = []
for spec in build_view_specs():
    source = FileSource(
        name=f"{spec.name}_source",
        path=str(spec.source_path),
        timestamp_field=TIMESTAMP_FIELD,
    )
    feature_views.append(
        FeatureView(
            name=spec.name,
            entities=[region_product],
            ttl=timedelta(seconds=spec.ttl_seconds),
            schema=[Field(name=n, dtype=_DTYPES[t]) for n, t in spec.features.items()],
            source=source,
            description=spec.description,
            tags=spec.tags,
        )
    )

# The exact feature set the demand model is trained on (request-time features are computed
# by src.features.engineering at both training and serving).
demand_forecast_v1 = FeatureService(name="demand_forecast_v1", features=feature_views)
