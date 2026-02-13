"""Python scalar UDF: idempotent, monotonic feature writes from Flink into Redis.

* idempotent  -- replays after a checkpoint restore rewrite identical values (effectively-once).
* monotonic   -- a write for an OLDER window never overwrites a newer one already in Redis
                 (a replay catching up must not briefly regress the served features).
"""

from __future__ import annotations

import os

from pyflink.table import DataTypes
from pyflink.table.udf import ScalarFunction, udf

from src.features.registry import get_registry
from src.features.store import OnlineFeatureStore, make_redis_client


class FeatureWriter(ScalarFunction):
    def open(self, function_context):
        from src.common.config import Settings

        settings = Settings(
            redis_cluster_nodes=os.environ["REDIS_CLUSTER_NODES"],
            redis_cluster_enabled=True,
            redis_cluster_remap_localhost=False,
        )
        self.registry = get_registry()
        self.store = OnlineFeatureStore(make_redis_client(settings), self.registry)

    def eval(self, group, region_id, product_type, window_end_ms, *values):
        names = list(self.registry.groups[group].features)
        row = {n: (None if v is None else v) for n, v in zip(names, values, strict=True)}
        self.store.write(
            region_id,
            product_type,
            group,
            row,
            window_end_ms=window_end_ms,
            source="flink",
            only_if_newer=True,
        )
        return 1


write_features = udf(
    FeatureWriter(), result_type=DataTypes.INT(), func_type="general", deterministic=False
)
