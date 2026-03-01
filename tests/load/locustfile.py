"""Locust load test for the pricing system (issue #23).

Scenarios (request names in the Locust report):
  price_compute      POST /api/v1/pricing/compute         (rider app asking for a price)
  forecast_fetch     GET  /api/v1/forecast/demand          (pre-computed forecast read)
  feature_retrieval  online feature store read (Redis)     (what the engine does per cache miss)

Profiles (``LOAD_PROFILE``): ``sustained`` 10K req/s for 1 h, ``burst`` 20K req/s for 5 min
(between two 10K stages), ``smoke``. ``LOAD_SCALE`` scales every rate (0.005 = laptop).

    # local, scaled down (docs/performance.md)
    LOAD_PROFILE=burst LOAD_SCALE=0.005 locust -f tests/load/locustfile.py --headless \
        --host http://127.0.0.1:8000 --processes 2
    # full size: distributed, one master + N workers (each worker process ~1.5K req/s)
    locust -f tests/load/locustfile.py --master --headless --expect-workers 16 ...

Other settings: LOAD_SEED=1 writes forecasts + features for every region first, LOAD_FEATURES=0
skips the feature-store user, LOAD_REPORT_DIR (default reports/load), LOAD_ENFORCE=all makes the
run exit 1 when an SLO budget is missed, LOAD_ENFORCE=failures only on request errors (CI smoke).
"""

from __future__ import annotations

import json
import os
import random
import time
from datetime import UTC, datetime
from pathlib import Path

from locust import LoadTestShape, User, constant_throughput, events, task
from locust.contrib.fasthttp import FastHttpUser

from tests.load.profiles import judge, profile_from_env, users_for

REGIONS = ["sg-central", "sg-east", "kl-central", "jkt-south", "bkk-central", "dhk-gulshan"]
PRODUCT = "standard_ride"
CLIENT_ID = os.environ.get("LOAD_CLIENT_ID", "rider-app-backend")
CLIENT_SECRET = os.environ.get("LOAD_CLIENT_SECRET", f"{CLIENT_ID}-dev-secret")
PROFILE, PER_USER_RPS = profile_from_env()
FEATURES_ENABLED = os.environ.get("LOAD_FEATURES", "1") == "1"


# ----------------------------------------------------------------------------- seeding
def seed(redis_url: str) -> None:
    """Fresh forecasts (and historical averages) for every region, plus online features, so the
    test measures the normal path and not the fallback ladder."""
    import asyncio

    import redis
    import redis.asyncio as aioredis

    from src.features.store import OnlineFeatureStore
    from src.forecast.store import ForecastRecord, ForecastStore, hour_of_week

    async def forecasts():
        r = aioredis.from_url(redis_url, decode_responses=True)
        store = ForecastStore(r)
        now_ms = int(time.time() * 1000)
        for region in REGIONS:
            recs = [
                ForecastRecord(region, PRODUCT, h, 300.0, 240.0, 360.0, 0.8, 180.0, "load", "champion", now_ms)
                for h in (1, 5, 15, 30, 60)
            ]  # fmt: skip
            await store.write(recs, ttl=7200)
            await store.write_historical(region, PRODUCT, hour_of_week(time.time()), 200.0)
        await r.aclose()

    asyncio.run(forecasts())
    if FEATURES_ENABLED:
        fs = OnlineFeatureStore(redis.Redis.from_url(redis_url, decode_responses=True))
        for region in REGIONS:
            for group, spec in fs.registry.groups.items():
                fs.write(region, PRODUCT, group, {n: 1.0 for n in spec.features}, source="load")


@events.init.add_listener
def _on_init(environment, **_):
    if os.environ.get("LOAD_SEED") == "1" and not getattr(environment, "worker_index", 0):
        seed(os.environ.get("LOAD_REDIS_URL", "redis://127.0.0.1:6379/0"))


# ----------------------------------------------------------------------------- users
class PricingUser(FastHttpUser):
    """Rider-app backend: mostly prices, some forecast reads."""

    weight = 4
    wait_time = constant_throughput(PER_USER_RPS)

    def on_start(self) -> None:
        self._token()

    def _token(self) -> None:
        with self.client.post(
            "/api/v1/auth/token",
            data={"grant_type": "client_credentials", "client_id": CLIENT_ID,
                  "client_secret": CLIENT_SECRET},
            name="auth_token", catch_response=True,
        ) as r:  # fmt: skip
            if r.status_code != 200:
                r.failure(f"token: {r.status_code}")
                self.headers = {}
                return
            self.headers = {"Authorization": f"Bearer {r.json()['access_token']}"}

    def _check(self, r) -> None:
        if r.status_code == 401:
            self._token()
            r.failure("401 (token refreshed)")
        elif r.status_code == 429:
            r.failure("429 rate limited: raise API_RATE_LIMIT_* for load tests")
        elif r.status_code >= 400:
            r.failure(f"{r.status_code}")
        else:
            r.success()

    @task(7)
    def price_compute(self) -> None:
        body = {"region_id": random.choice(REGIONS), "product_type": PRODUCT}  # nosec B311
        with self.client.post(
            "/api/v1/pricing/compute", json=body, headers=self.headers, name="price_compute",
            catch_response=True,
        ) as r:  # fmt: skip
            self._check(r)

    @task(3)
    def forecast_fetch(self) -> None:
        region = random.choice(REGIONS)  # nosec B311
        with self.client.get(
            f"/api/v1/forecast/demand?region_id={region}&horizon_minutes=5",
            headers=self.headers, name="forecast_fetch", catch_response=True,
        ) as r:  # fmt: skip
            self._check(r)


class FeatureUser(User):
    """Reads one region's feature vector from the online store, as the engine does per miss."""

    weight = 1
    wait_time = constant_throughput(PER_USER_RPS)
    abstract = not FEATURES_ENABLED

    def on_start(self) -> None:
        import redis

        from src.features.store import OnlineFeatureStore

        url = os.environ.get("LOAD_REDIS_URL", "redis://127.0.0.1:6379/0")
        self.store = OnlineFeatureStore(redis.Redis.from_url(url, decode_responses=True))

    @task
    def feature_retrieval(self) -> None:
        region = random.choice(REGIONS)  # nosec B311
        t0 = time.perf_counter()
        exc = None
        try:
            vec = self.store.read(region, PRODUCT)
            if vec.missing_groups:
                raise LookupError(f"missing groups {vec.missing_groups}")
        except Exception as e:  # noqa: BLE001 -- reported to Locust as a failure
            exc = e
        self.environment.events.request.fire(
            request_type="redis", name="feature_retrieval",
            response_time=(time.perf_counter() - t0) * 1000.0, response_length=0,
            exception=exc, context={},
        )  # fmt: skip


class ProfileShape(LoadTestShape):
    """Turns the profile's request rate into a user count."""

    use_common_options = True

    def tick(self):
        rps = PROFILE.rps_at(self.get_run_time())
        if rps is None:
            return None
        users = users_for(rps, PER_USER_RPS)
        return users, max(1, min(users, 200))


# ----------------------------------------------------------------------------- SLO report
@events.quitting.add_listener
def _report(environment, **_):
    if getattr(environment, "runner", None) is None or environment.stats.total.num_requests == 0:
        return
    rows = []
    for (name, _method), e in sorted(environment.stats.entries.items()):
        if name == "auth_token":
            continue
        rows.append(judge(
            name,
            e.get_response_time_percentile(0.50), e.get_response_time_percentile(0.95),
            e.get_response_time_percentile(0.99), e.num_failures, e.num_requests,
        ) | {"rps": round(e.total_rps, 1)})  # fmt: skip
    out = Path(os.environ.get("LOAD_REPORT_DIR", "reports/load"))
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    payload = {"profile": PROFILE.name, "scale": os.environ.get("LOAD_SCALE", "1.0"),
               "generated_at": stamp, "results": rows}  # fmt: skip
    (out / f"load-{PROFILE.name}-{stamp}.json").write_text(json.dumps(payload, indent=2), "utf-8")
    lines = [f"# Load test {PROFILE.name} (scale {payload['scale']}) {stamp}", "",
             "| Request | req | req/s | fail % | P50 | P95 | P99 | P99 budget | verdict |",
             "|---|---|---|---|---|---|---|---|---|"]  # fmt: skip
    for r in rows:
        b = r.get("budget_ms", {}).get("p99", "-")
        lines.append(
            f"| {r['name']} | {r['requests']} | {r['rps']} | {r['failure_ratio'] * 100:.2f} "
            f"| {r['p50_ms']} | {r['p95_ms']} | {r['p99_ms']} | {b} | {'PASS' if r['passed'] else 'FAIL'} |"
        )
    (out / f"load-{PROFILE.name}-{stamp}.md").write_text("\n".join(lines) + "\n", "utf-8")
    enforce = os.environ.get("LOAD_ENFORCE", "")
    if (
        enforce in ("1", "all")
        and not all(r["passed"] for r in rows)
        or enforce == "failures"
        and not all(r["checks"]["failures"] for r in rows)
    ):
        environment.process_exit_code = 1
