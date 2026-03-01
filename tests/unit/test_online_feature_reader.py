"""The pricing API must boot and serve while the feature store is unreachable (chaos finding, #21)."""

from __future__ import annotations

import asyncio
import threading

import fakeredis
import pytest

from src.features.registry import get_registry
from src.features.store import OnlineFeatureStore
from src.pricing.engine import FeatureStoreUnavailable, OnlineFeatureReader
from tests.unit.pricing_fixtures import make_engine


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def _store():
    return OnlineFeatureStore(fakeredis.FakeRedis(decode_responses=True), get_registry())


def test_store_is_built_on_first_read_not_at_construction():
    built = []
    reader = OnlineFeatureReader(None, get_registry(), factory=lambda: built.append(1) or _store())
    assert built == []
    view = asyncio.run(reader.read("sg-central", "standard_ride"))
    assert built == [1] and view.available is None  # empty store: unknown supply
    asyncio.run(reader.read("sg-central", "standard_ride"))
    assert built == [1]  # cached


def test_unreachable_cluster_fails_fast_then_retries_after_cooldown():
    clock = Clock()
    attempts = []
    up = {"ok": False}

    def factory():
        attempts.append(clock())
        if not up["ok"]:
            raise ConnectionError("Redis Cluster cannot be connected")
        return _store()

    reader = OnlineFeatureReader(
        None, get_registry(), factory=factory, retry_seconds=5, clock=clock
    )
    with pytest.raises(ConnectionError):
        reader._read("sg-central", "standard_ride")
    clock.t = 2.0
    with pytest.raises(FeatureStoreUnavailable):  # inside the cooldown: no new connection attempt
        reader._read("sg-central", "standard_ride")
    assert attempts == [0.0]
    up["ok"] = True
    clock.t = 6.0
    reader._read("sg-central", "standard_ride")
    assert attempts == [0.0, 6.0] and reader.store is not None


def test_only_one_thread_connects_at_a_time():
    gate = threading.Event()

    def slow_factory():
        gate.wait(2)
        return _store()

    reader = OnlineFeatureReader(None, get_registry(), factory=slow_factory)
    t = threading.Thread(target=reader._read, args=("sg-central", "standard_ride"))
    t.start()
    while not reader._lock.locked():
        pass
    with pytest.raises(FeatureStoreUnavailable, match="in progress"):
        reader._read("sg-central", "standard_ride")
    gate.set()
    t.join()


def test_requires_store_or_factory():
    with pytest.raises(ValueError):
        OnlineFeatureReader(None, get_registry())


def test_engine_prices_with_supply_neutral_while_feature_store_is_down():
    def factory():
        raise ConnectionError("cluster down")

    reader = OnlineFeatureReader(None, get_registry(), factory=factory)
    engine, _, _ = make_engine(features=reader)
    view, reason = asyncio.run(engine._supply("sg-central", "standard_ride"))
    assert view.available is None and reason == "supply_unavailable"
