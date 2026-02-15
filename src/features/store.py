"""Online feature store on Redis Cluster.

Writes are atomic *replace* operations (a single Lua script per key).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from src.features.registry import FeatureRegistry, get_registry

META_UPDATED_AT = "_updated_at"  # writer wall-clock, epoch ms -> staleness = now - this
META_WINDOW_END = "_window_end"  # event-time end of the window the values describe
META_SOURCE = "_source"


def make_redis_client(settings):
    """Cluster-aware client. Local host-run clients get an address remap because the cluster
    announces container-network IPs that are unreachable from the host."""
    import redis
    from redis.cluster import ClusterNode, RedisCluster

    if not settings.redis_cluster_enabled:
        return redis.Redis.from_url(
            settings.redis_url, password=settings.redis_password, decode_responses=True
        )
    nodes = []
    for hp in settings.redis_cluster_nodes.split(","):
        host, port = hp.strip().rsplit(":", 1)
        nodes.append(ClusterNode(host, int(port)))
    remap = (
        (lambda addr: ("127.0.0.1", addr[1])) if settings.redis_cluster_remap_localhost else None
    )
    return RedisCluster(
        startup_nodes=nodes,
        password=settings.redis_password,
        decode_responses=True,
        address_remap=remap,
        socket_timeout=1.0,
        socket_connect_timeout=1.0,
        # reads go to masters only (the default): replicas can lag and features are freshness-critical
        require_full_coverage=False,
    )


@dataclass
class GroupSnapshot:
    group: str
    values: dict[str, float | int | None]
    updated_at_ms: int | None
    window_end_ms: int | None
    age_seconds: float | None


@dataclass
class FeatureVector:
    region_id: str
    product_type: str
    groups: dict[str, GroupSnapshot] = field(default_factory=dict)
    missing_groups: list[str] = field(default_factory=list)

    def flat(self) -> dict[str, float | int | None]:
        out: dict[str, float | int | None] = {}
        for snap in self.groups.values():
            out.update(snap.values)
        return out

    def stale_groups(self, registry: FeatureRegistry) -> list[str]:
        return [
            g
            for g, s in self.groups.items()
            if s.age_seconds is not None
            and s.age_seconds > registry.groups[g].max_staleness_seconds
        ]


# Replace-with-TTL as ONE atomic server-side step: readers see the old row or the new row, never
# an empty/half-written one; a feature dropped from the writer's output cannot linger. Single key
# => legal on Redis Cluster. Monotonic guard: ARGV[3]=1 refuses to go back in event time.
_WRITE_LUA = """
if ARGV[3] == '1' and ARGV[2] ~= '' then
  local cur = redis.call('HGET', KEYS[1], '_window_end')
  if cur and tonumber(cur) > tonumber(ARGV[2]) then return 0 end
end
redis.call('DEL', KEYS[1])
redis.call('HSET', KEYS[1], unpack(ARGV, 4))
redis.call('PEXPIRE', KEYS[1], ARGV[1])
return 1
"""


class OnlineFeatureStore:
    def __init__(self, client, registry: FeatureRegistry | None = None, clock=time.time):
        self.r = client
        self.registry = registry or get_registry()
        self._clock = clock
        self._script = client.register_script(_WRITE_LUA)

    def write(
        self,
        region_id: str,
        product_type: str,
        group: str,
        values: dict[str, float | int],
        *,
        window_end_ms: int | None = None,
        source: str = "flink",
        now_ms: int | None = None,
        only_if_newer: bool = False,
    ) -> str | None:
        """Replace the group's row. With ``only_if_newer`` a write describing an OLDER window than
        the one already stored is ignored (returns None) -- replays can never regress features."""
        spec = self.registry.groups[group]
        unknown = set(values) - set(spec.features)
        if unknown:
            raise KeyError(f"features {sorted(unknown)} do not belong to group {group}")
        key = self.registry.key(region_id, product_type, group)
        now_ms = now_ms if now_ms is not None else int(self._clock() * 1000)
        mapping = {
            k: ("" if v is None else repr(v) if isinstance(v, float) else str(v))
            for k, v in values.items()
        }
        mapping[META_UPDATED_AT] = str(now_ms)
        mapping[META_SOURCE] = source
        if window_end_ms is not None:
            mapping[META_WINDOW_END] = str(window_end_ms)
        flat: list[str] = []
        for k, v in mapping.items():
            flat += [k, v]
        applied = self._script(
            keys=[key],
            args=[
                spec.ttl_seconds * 1000,
                "" if window_end_ms is None else window_end_ms,
                int(only_if_newer),
                *flat,
            ],
        )
        return key if applied else None

    def read(
        self,
        region_id: str,
        product_type: str,
        groups: list[str] | None = None,
        now_ms: int | None = None,
    ) -> FeatureVector:
        names = groups or list(self.registry.groups)
        now_ms = now_ms if now_ms is not None else int(self._clock() * 1000)
        pipe = self.r.pipeline(transaction=False)
        for g in names:
            pipe.hgetall(self.registry.key(region_id, product_type, g))
        rows = pipe.execute()
        vec = FeatureVector(region_id, product_type)
        for g, row in zip(names, rows, strict=True):
            if not row:
                vec.missing_groups.append(g)
                continue
            spec = self.registry.groups[g]
            updated = int(row[META_UPDATED_AT]) if row.get(META_UPDATED_AT) else None
            window_end = int(row[META_WINDOW_END]) if row.get(META_WINDOW_END) else None
            vec.groups[g] = GroupSnapshot(
                group=g,
                values={n: f.parse(row.get(n)) for n, f in spec.features.items()},
                updated_at_ms=updated,
                window_end_ms=window_end,
                age_seconds=(now_ms - updated) / 1000.0 if updated else None,
            )
        return vec
