"""Shared in-memory wiring for the pricing / API tests: the real engine, caches and repositories,
with fakeredis instead of Redis and in-memory repositories instead of PostgreSQL."""

from __future__ import annotations

import time
from datetime import date

import fakeredis.aioredis

from src.api.container import Container
from src.common.config import Settings
from src.experiments.assignment import ExperimentAssigner
from src.experiments.events import EventCollector
from src.experiments.store import InMemoryExperimentRepository
from src.forecast.store import ForecastRecord, ForecastStore
from src.ingestion.ratelimit import RedisTokenBucket
from src.pricing.audit import AuditPublisher, MemoryAuditSink
from src.pricing.engine import PriceCache, PricingEngine, SupplyView
from src.pricing.models import AlgorithmParams, PricingRule
from src.pricing.rules import InMemoryRuleRepository, RuleCache
from src.pricing.state import DecisionCache, QuoteStore, SurgeStateStore
from src.resilience import Guards
from src.security.auth import ClientRegistry, Keyring, RefreshStore, TokenService

REGIONS = {"sg-central": "Asia/Singapore", "sg-east": "Asia/Singapore", "dhk-gulshan": "Asia/Dhaka"}
PRODUCT = "standard_ride"


def rule(region="sg-central", **kw) -> PricingRule:
    base = dict(
        region_id=region,
        product_type=PRODUCT,
        base_price=8.0,
        min_multiplier=1.0,
        max_multiplier=3.0,
        currency="SGD",
        params=AlgorithmParams(supply_target_ratio=8.0),
        effective_date=date(2025, 1, 1),
    )
    base.update(kw)
    return PricingRule(**base)


def record(
    region="sg-central", h=5, demand=300.0, baseline=150.0, age_s=0.0, now=None, version="v1"
) -> ForecastRecord:
    now = now or time.time()
    return ForecastRecord(
        region,
        PRODUCT,
        h,
        demand,
        demand * 0.8,
        demand * 1.2,
        0.8,
        baseline,
        version,
        "champion",
        int((now - age_s) * 1000),
    )


class StaticFeatures:
    def __init__(self, view: SupplyView | None = None, fail: bool = False):
        self.view = view or SupplyView(available=30.0)
        self.fail = fail
        self.calls = 0

    async def read(self, region_id, product_type):
        self.calls += 1
        if self.fail:
            raise ConnectionError("feature store down")
        return self.view


class FailingRedis:
    """Every command raises: simulates a Redis outage for the fallback paths."""

    def __getattr__(self, name):
        async def boom(*a, **k):
            raise ConnectionError("redis down")

        if name == "pipeline":
            raise ConnectionError("redis down")
        return boom


def make_engine(
    redis=None,
    rules=None,
    features=None,
    audit=None,
    experiments=None,
    exposures=None,
    clock=time.time,
    neighbors=None,
):
    redis = redis if redis is not None else fakeredis.aioredis.FakeRedis(decode_responses=True)
    guards = Guards()
    repo = InMemoryRuleRepository(rules if rules is not None else [rule(r) for r in REGIONS])
    cache = RuleCache(repo, redis=redis)
    engine = PricingEngine(
        cache,
        forecasts=ForecastStore(redis),
        features=features if features is not None else StaticFeatures(),
        guards=guards,
        surge_state=SurgeStateStore(redis, guards["cache"]),
        neighbors=neighbors,
        quotes=QuoteStore(redis, guards["cache"]),
        decisions=DecisionCache(redis, guards["cache"]),
        cache=PriceCache(redis=redis, guard=guards["cache"]),
        audit=audit,
        experiments=experiments,
        exposures=exposures,
        timezones=REGIONS,
        products={PRODUCT},
        clock=clock,
    )
    return engine, repo, redis


def make_container(**engine_kw) -> Container:
    settings = Settings(_env_file=None)
    sink = MemoryAuditSink()
    exp_repo = InMemoryExperimentRepository()
    assigner = ExperimentAssigner(exp_repo, refresh_seconds=0.0)
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    events = EventCollector(redis)
    engine, repo, _ = make_engine(
        redis=redis, audit=AuditPublisher(sink), experiments=assigner, exposures=events, **engine_kw
    )
    keyring = Keyring.from_json(settings.jwt_keys)
    tokens = TokenService(
        keyring,
        issuer=settings.jwt_issuer,
        audience=settings.jwt_audience,
        store=RefreshStore(redis),
    )
    c = Container(
        settings=settings,
        engine=engine,
        rules=engine.rules,
        rule_repo=repo,
        experiment_repo=exp_repo,
        assigner=assigner,
        events=events,
        tokens=tokens,
        clients=ClientRegistry.from_file("config/security/dev_clients.yaml"),
        guards=engine.guards,
        forecasts=engine.forecasts,
        limiter=RedisTokenBucket(redis),
        redis=redis,
    )
    c.audit_sink = sink  # test handle
    return c
