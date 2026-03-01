"""Wiring: everything the pricing API needs, built once per process from Settings.

Tests build a Container by hand from in-memory parts; ``build_container`` is production/local
wiring. Every external dependency is optional at boot: the API starts (degraded) with PostgreSQL,
ClickHouse, Kafka or the feature store down, because each has a documented fallback
(config/resilience.yaml). Only Redis (standalone) is assumed for cross-pod state, and even that
falls back to pod-local state.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field

from src.common.config import Settings
from src.common.logging import get_logger
from src.experiments.assignment import ExperimentAssigner
from src.experiments.events import EventCollector
from src.forecast.store import ForecastStore
from src.ingestion.ratelimit import InMemoryTokenBucket
from src.pricing.engine import PricingEngine
from src.pricing.rules import RuleCache
from src.resilience import Guards
from src.security.auth import ClientRegistry, TokenService

log = get_logger(__name__)


@dataclass
class Container:
    settings: Settings
    engine: PricingEngine
    rules: RuleCache
    rule_repo: object
    experiment_repo: object
    assigner: ExperimentAssigner
    events: EventCollector
    tokens: TokenService
    clients: ClientRegistry
    guards: Guards
    forecasts: ForecastStore | None = None
    limiter: object = None  # RateLimiter (Redis token bucket)
    local_limiter: InMemoryTokenBucket = field(default_factory=InMemoryTokenBucket)
    redis: object = None
    privacy: object = None  # src.compliance.privacy.PrivacyService
    _tasks: list[asyncio.Task] = field(default_factory=list)
    _stop: asyncio.Event = field(default_factory=asyncio.Event)

    async def start(self) -> None:
        self._tasks += await self.engine.start(self._stop)
        self.events.start()
        self._tasks.append(
            asyncio.create_task(self._experiments_loop(), name="experiments-refresh")
        )

    async def _experiments_loop(self) -> None:
        while not self._stop.is_set():
            await asyncio.to_thread(self.assigner.maybe_refresh)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), self.assigner.refresh_seconds)

    async def close(self) -> None:
        self._stop.set()
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        await self.events.close()
        await self.engine.close()
        if self.redis is not None:
            with contextlib.suppress(Exception):
                await self.redis.aclose()


def build_container(s: Settings) -> Container:  # pragma: no cover -- exercised by integration runs
    import redis.asyncio as aioredis
    import sqlalchemy as sa

    from src.experiments.store import SqlExperimentRepository
    from src.features.regions import load_region_rows
    from src.features.registry import get_registry
    from src.features.store import OnlineFeatureStore, make_redis_client
    from src.ingestion.ratelimit import RedisTokenBucket
    from src.pricing.audit import AuditPublisher, ClickHouseDecisionArchive, KafkaAuditSink
    from src.pricing.engine import OnlineFeatureReader, PriceCache
    from src.pricing.rules import SqlRuleRepository
    from src.pricing.state import (
        DecisionCache,
        NeighborIndex,
        QuoteStore,
        SurgeStateStore,
        neighbors_from_rows,
    )
    from src.security.auth import Keyring, RefreshStore
    from src.security.secrets import load_secrets

    s = load_secrets(s)  # Vault (SECRETS_BACKEND=vault) overrides env-provided secrets
    guards = Guards()
    redis = aioredis.from_url(s.redis_url, password=s.redis_password, decode_responses=True)
    db = sa.create_engine(s.database_url, pool_pre_ping=True, pool_size=5, max_overflow=5)
    rule_repo = SqlRuleRepository(db)
    rules = RuleCache(
        rule_repo,
        guard=guards["database"],
        redis=redis,
        refresh_seconds=s.pricing_rules_refresh_seconds,
    )
    rows = load_region_rows()
    registry = get_registry()
    forecasts = ForecastStore(redis)

    audit = None
    if s.pricing_audit_enabled:
        try:
            from src.streaming.avro_codec import AvroCodec, SchemaRegistryClient
            from src.streaming.producer import ReliableProducer, security_config

            producer = ReliableProducer(
                s.kafka_bootstrap_servers, "pricing-api", security=security_config(s)
            )
            codec = AvroCodec.from_file(
                "pricing-decisions",
                "pricing_decision.avsc",
                SchemaRegistryClient(s.schema_registry_url),
            )
            audit = AuditPublisher(
                KafkaAuditSink(producer, codec),
                max_buffer=s.pricing_audit_buffer,
                guard=guards["audit_log"],
            )
        except Exception as exc:  # noqa: BLE001 -- audit is async/best-effort; never block boot
            log.error("audit_disabled", error=str(exc)[:200])

    def ch_client():
        import clickhouse_connect

        return clickhouse_connect.get_client(
            host=s.clickhouse_host, port=s.clickhouse_port, username=s.clickhouse_user,
            password=s.clickhouse_password, database=s.clickhouse_database,
        )  # fmt: skip

    exp_repo = SqlExperimentRepository(db)
    assigner = ExperimentAssigner(exp_repo)
    events = EventCollector(redis)
    engine = PricingEngine(
        rules,
        forecasts=forecasts,
        # built lazily: a RedisCluster client connects in its constructor (feature store down at
        # boot must mean "supply neutral", not "API does not start")
        features=OnlineFeatureReader(
            None, registry, factory=lambda: OnlineFeatureStore(make_redis_client(s), registry)
        ),
        guards=guards,
        surge_state=SurgeStateStore(redis, guards["cache"]),
        neighbors=(
            NeighborIndex(neighbors_from_rows(rows), redis, guards["cache"])
            if s.pricing_neighbor_parity
            else None
        ),
        quotes=QuoteStore(redis, guards["cache"]),
        decisions=DecisionCache(redis, guards["cache"], s.pricing_decision_cache_seconds),
        cache=PriceCache(
            l1_entries=s.pricing_l1_max_entries, l1_ttl=s.pricing_l1_ttl_seconds,
            l2_ttl=s.pricing_l2_ttl_seconds, redis=redis, guard=guards["cache"],
        ),  # fmt: skip
        audit=audit,
        archive=ClickHouseDecisionArchive(ch_client, guards["clickhouse"]),
        experiments=assigner,
        exposures=events,
        timezones={r["region_id"]: r["timezone"] for r in rows},
        products=set(registry.product_types),
        default_horizon=s.pricing_default_horizon,
        quote_ttl_seconds=s.pricing_quote_ttl_seconds,
    )
    tokens = TokenService(
        Keyring.from_json(s.jwt_keys), issuer=s.jwt_issuer, audience=s.jwt_audience, algorithm=s.jwt_algorithm,
        access_ttl=s.jwt_access_ttl_seconds, refresh_ttl=s.jwt_refresh_ttl_seconds, store=RefreshStore(redis),
    )  # fmt: skip
    privacy = None
    try:
        from src.compliance.privacy import build_privacy_service

        privacy = build_privacy_service(s, db, redis)
    except Exception as exc:  # noqa: BLE001
        log.warning("privacy_service_disabled", error=str(exc)[:200])
    return Container(
        settings=s, engine=engine, rules=rules, rule_repo=rule_repo, experiment_repo=exp_repo,
        assigner=assigner, events=events, tokens=tokens, clients=ClientRegistry.from_file(s.auth_clients_file),
        guards=guards, forecasts=forecasts, limiter=RedisTokenBucket(redis), redis=redis, privacy=privacy,
    )  # fmt: skip
