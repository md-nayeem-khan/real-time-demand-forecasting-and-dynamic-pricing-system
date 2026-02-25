"""Pricing REST API (issues #16, #17) on in-memory wiring."""

from __future__ import annotations

import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from tests.unit.pricing_fixtures import PRODUCT, make_container, record

SECRET = "{}-dev-secret"


@pytest.fixture
def ctx():
    c = make_container()
    asyncio.run(c.forecasts.write([record(demand=300.0, baseline=150.0, now=time.time())]))
    with TestClient(create_app(c)) as client:
        yield client, c


def token(client, client_id="rider-app-backend") -> str:
    r = client.post(
        "/api/v1/auth/token",
        data={
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": SECRET.format(client_id),
        },
    )
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


def auth(client, client_id="rider-app-backend") -> dict:
    return {"Authorization": f"Bearer {token(client, client_id)}"}


# ------------------------------------------------------------------------------------ pricing
def test_compute_price_contract(ctx):
    client, c = ctx
    r = client.post(
        "/api/v1/pricing/compute",
        json={
            "region_id": "sg-central",
            "product_type": PRODUCT,
            "user_id": "rider-42",
            "explain": True,
        },
        headers=auth(client),
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert (
        body["price"] > 0
        and body["currency"] == "SGD"
        and body["fallback_tier"] == "fresh_forecast"
    )
    assert body["explanation"].startswith("Price SGD")
    assert set(body["factors"]) == {"demand", "supply", "time", "event", "weather"}
    assert r.headers["X-API-Version"] == "v1" and r.headers["Cache-Control"] == "no-store"
    assert r.headers["X-Request-ID"]
    asyncio.run(c.engine.audit.flush_once())
    rec = c.audit_sink.records[-1]
    assert rec["request_id"] == body["request_id"] and "rider-42" not in str(rec)  # no raw user id


def test_degraded_price_is_200_not_an_error(ctx):
    client, c = ctx
    r = client.post(
        "/api/v1/pricing/compute",
        json={"region_id": "sg-east", "product_type": PRODUCT},
        headers=auth(client),
    )
    assert r.status_code == 200
    assert r.json()["degraded"] is True and r.json()["fallback_tier"] == "static_base_price"


def test_error_model_validation_and_unknown_region(ctx):
    client, _ = ctx
    h = auth(client)
    r = client.post(
        "/api/v1/pricing/compute",
        json={"region_id": "sg-central", "product_type": PRODUCT, "surprise": 1},
        headers=h,
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_ERROR"
    assert r.json()["error"]["request_id"]
    r = client.post(
        "/api/v1/pricing/compute",
        json={"region_id": "atlantis", "product_type": PRODUCT},
        headers=h,
    )
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_REQUEST"
    r = client.post(
        "/api/v1/pricing/compute",
        json={"region_id": "sg-central", "product_type": PRODUCT, "horizon_minutes": 7},
        headers=h,
    )
    assert r.status_code == 422


def test_batch_partial_success_and_limit(ctx):
    client, c = ctx
    h = auth(client)
    reqs = [{"region_id": "sg-central", "product_type": PRODUCT}] * 3 + [
        {"region_id": "atlantis", "product_type": PRODUCT}
    ]
    r = client.post("/api/v1/pricing/batch", json={"requests": reqs}, headers=h)
    res = r.json()["results"]
    assert [x["ok"] for x in res] == [True, True, True, False] and res[3]["error"][
        "code"
    ] == "INVALID_REQUEST"
    c.settings.api_batch_max = 2
    r = client.post("/api/v1/pricing/batch", json={"requests": reqs}, headers=h)
    assert r.status_code == 413


def test_explain_and_quote_confirm(ctx):
    client, _ = ctx
    h = auth(client)
    p = client.post(
        "/api/v1/pricing/compute",
        json={"region_id": "sg-central", "product_type": PRODUCT},
        headers=h,
    ).json()
    e = client.get("/api/v1/pricing/explain", params={"request_id": p["request_id"]}, headers=h)
    assert e.status_code == 200 and e.json()["price"] == p["price"] and e.json()["explanation"]
    assert (
        client.get(
            "/api/v1/pricing/explain", params={"request_id": "unknown-123"}, headers=h
        ).status_code
        == 404
    )
    q = client.post(f"/api/v1/pricing/quotes/{p['quote_id']}/confirm", headers=h)
    assert q.json()["status"] == "valid" and q.json()["price"] == p["price"]


def test_forecast_endpoints(ctx):
    client, c = ctx
    h = auth(client)
    r = client.get("/api/v1/forecast/demand", params={"region_id": "sg-central"}, headers=h)
    assert r.status_code == 200 and r.json()["demand"] == 300.0 and r.json()["source"] == "fresh"
    m = client.get(
        "/api/v1/forecast/multi-horizon", params={"region_id": "sg-central"}, headers=h
    ).json()
    assert [f["horizon_minutes"] for f in m["forecasts"]] == [5] and m["missing_horizons"] == [
        1,
        15,
        30,
        60,
    ]
    assert (
        client.get(
            "/api/v1/forecast/demand", params={"region_id": "sg-east"}, headers=h
        ).status_code
        == 404
    )


# ------------------------------------------------------------------------------------ auth
def test_auth_required_and_rbac(ctx):
    client, _ = ctx
    r = client.post(
        "/api/v1/pricing/compute", json={"region_id": "sg-central", "product_type": PRODUCT}
    )
    assert r.status_code == 401 and r.headers["WWW-Authenticate"].startswith("Bearer")
    r = client.post(
        "/api/v1/pricing/compute",
        json={"region_id": "sg-central", "product_type": PRODUCT},
        headers={"Authorization": "Bearer not-a-jwt"},
    )
    assert r.status_code == 401
    r = client.get("/api/v1/admin/rules", headers=auth(client))  # service role cannot read rules
    assert r.status_code == 403 and r.json()["error"]["code"] == "FORBIDDEN"
    bad = client.post(
        "/api/v1/auth/token",
        data={
            "grant_type": "client_credentials",
            "client_id": "pricing-admin",
            "client_secret": "wrong",
        },
    )
    assert bad.status_code == 401


def test_refresh_rotation_and_reuse_detection(ctx):
    client, _ = ctx
    first = client.post(
        "/api/v1/auth/token",
        data={
            "grant_type": "client_credentials",
            "client_id": "pricing-analyst",
            "client_secret": SECRET.format("pricing-analyst"),
        },
    ).json()
    second = client.post(
        "/api/v1/auth/token",
        data={"grant_type": "refresh_token", "refresh_token": first["refresh_token"]},
    )
    assert second.status_code == 200 and second.json()["refresh_token"] != first["refresh_token"]
    reuse = client.post(
        "/api/v1/auth/token",
        data={"grant_type": "refresh_token", "refresh_token": first["refresh_token"]},
    )
    assert reuse.status_code == 401 and "reuse" in reuse.json()["error"]["message"]
    # the whole family is now revoked: even the legitimately rotated token stops working
    third = client.post(
        "/api/v1/auth/token",
        data={"grant_type": "refresh_token", "refresh_token": second.json()["refresh_token"]},
    )
    assert third.status_code == 401


def test_rate_limits_per_user_with_retry_after(ctx):
    client, c = ctx
    c.settings.api_rate_limit_user_per_min = 3
    h = auth(client)
    codes = [
        client.post(
            "/api/v1/pricing/compute",
            json={"region_id": "sg-central", "product_type": PRODUCT},
            headers=h,
        ).status_code
        for _ in range(5)
    ]
    assert codes[:3] == [200, 200, 200] and codes[3] == 429
    r = client.post(
        "/api/v1/pricing/compute",
        json={"region_id": "sg-central", "product_type": PRODUCT},
        headers=h,
    )
    assert int(r.headers["Retry-After"]) >= 1 and r.json()["error"]["details"]["scope"] == "user"


def test_rate_limits_fall_back_pod_local_when_redis_fails(ctx):
    client, c = ctx

    class Down:
        async def check(self, *a, **k):
            raise ConnectionError("redis down")

    c.limiter = Down()
    c.settings.api_rate_limit_ip_per_min = 2
    codes = [
        client.post("/api/v1/auth/token", data={"grant_type": "nope"}).status_code for _ in range(3)
    ]
    assert codes == [400, 400, 429]


def test_cors_preflight(ctx):
    client, _ = ctx
    r = client.options(
        "/api/v1/pricing/compute",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )
    assert (
        r.status_code == 200 and r.headers["access-control-allow-origin"] == "http://localhost:3000"
    )
    r = client.options(
        "/api/v1/pricing/compute",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"},
    )
    assert "access-control-allow-origin" not in r.headers


# ------------------------------------------------------------------------------------ admin
def test_rule_crud_with_optimistic_concurrency(ctx):
    client, _ = ctx
    h = auth(client, "pricing-admin")
    body = {
        "region_id": "sg-east",
        "product_type": PRODUCT,
        "base_price": 7.0,
        "currency": "SGD",
        "effective_date": "2026-01-01",
    }
    r = client.post("/api/v1/admin/rules", json=body, headers=h)
    assert r.status_code == 201, r.text
    rid = r.json()["id"]
    r = client.patch(
        f"/api/v1/admin/rules/{rid}",
        json={"expected_version": 1, "base_price": 7.5, "reason": "inflation"},
        headers=h,
    )
    assert r.status_code == 200 and r.json()["version"] == 2
    r = client.patch(
        f"/api/v1/admin/rules/{rid}", json={"expected_version": 1, "base_price": 9.0}, headers=h
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "CONFLICT"
    hist = client.get(f"/api/v1/admin/rules/{rid}/history", headers=h).json()
    assert [x["version"] for x in hist] == [1, 2]
    p = client.post(
        "/api/v1/pricing/compute", json={"region_id": "sg-east", "product_type": PRODUCT}, headers=h
    ).json()
    assert p["base_price"] == 7.5  # change visible to pricing at once
    assert (
        client.delete(
            f"/api/v1/admin/rules/{rid}", params={"expected_version": 2}, headers=h
        ).status_code
        == 204
    )
    bad = client.post("/api/v1/admin/rules", json={**body, "params": {"bogus": 1}}, headers=h)
    assert bad.status_code == 400


def test_kill_switch_two_person_rule_end_to_end(ctx):
    client, _ = ctx
    alice, bob = auth(client, "pricing-admin"), auth(client, "pricing-admin-2")
    price = lambda: client.post(  # noqa: E731
        "/api/v1/pricing/compute",
        json={"region_id": "sg-central", "product_type": PRODUCT},
        headers=alice,
    ).json()
    assert price()["surge_multiplier"] > 1.0
    ov = client.post(
        "/api/v1/admin/overrides",
        json={"scope": "global", "kind": "freeze", "reason": "pricing incident"},
        headers=alice,
    ).json()
    assert ov["status"] == "pending" and price()["surge_multiplier"] > 1.0
    assert (
        client.post(f"/api/v1/admin/overrides/{ov['id']}/approve", headers=alice).status_code == 403
    )
    assert (
        client.post(f"/api/v1/admin/overrides/{ov['id']}/approve", headers=bob).json()["status"]
        == "active"
    )
    frozen = price()
    assert frozen["surge_multiplier"] == 1.0 and "override_freeze" in frozen["constraints_applied"]
    client.post(
        f"/api/v1/admin/overrides/{ov['id']}/revoke",
        json={"reason": "incident resolved"},
        headers=bob,
    )
    assert "override_freeze" not in price()["constraints_applied"]


def test_experiment_lifecycle_events_and_report(ctx):
    client, _ = ctx
    admin, svc = auth(client, "pricing-admin"), auth(client)
    body = {
        "experiment_id": "steep-k",
        "name": "Steeper curve",
        "variants": [
            {"name": "control", "weight": 50},
            {"name": "steep", "weight": 50, "params": {"k": 6}},
        ],
        "region_ids": ["sg-central"],
        "metrics": {"min_samples_per_variant": 5},
    }
    assert client.post("/api/v1/admin/experiments", json=body, headers=admin).status_code == 201
    assert (
        client.post("/api/v1/admin/experiments/steep-k/start", headers=admin).json()["status"]
        == "running"
    )
    variants = set()
    for i in range(30):
        p = client.post(
            "/api/v1/pricing/compute",
            json={"region_id": "sg-central", "product_type": PRODUCT, "user_id": f"u{i}"},
            headers=svc,
        ).json()
        variants.add(p["variant"])
        if i % 3 == 0:
            e = client.post(
                "/api/v1/experiments/events",
                json={"quote_id": p["quote_id"], "event": "conversion"},
                headers=svc,
            )
            assert e.json() == {"recorded": True, "duplicate": False}
    assert variants == {"control", "steep"}
    dup = client.post(
        "/api/v1/experiments/events",
        json={"quote_id": p["quote_id"], "event": "conversion"},
        headers=svc,
    )
    assert dup.json()["duplicate"] is (29 % 3 == 0)
    report = client.get("/api/v1/admin/experiments/steep-k/report", headers=admin).json()
    assert sum(a["exposures"] for a in report["arms"].values()) == 30
    md = client.get(
        "/api/v1/admin/experiments/steep-k/report", params={"format": "markdown"}, headers=admin
    )
    assert md.headers["content-type"].startswith("text/markdown") and "steep vs control" in md.text
    assert (
        client.post("/api/v1/admin/experiments/steep-k/stop", headers=admin).json()["status"]
        == "completed"
    )


def test_openapi_documents_every_endpoint(ctx):
    client, _ = ctx
    spec = client.get("/openapi.json").json()
    paths = set(spec["paths"])
    for p in (
        "/api/v1/pricing/compute", "/api/v1/pricing/batch", "/api/v1/pricing/explain",
        "/api/v1/forecast/demand", "/api/v1/forecast/multi-horizon", "/api/v1/auth/token",
        "/api/v1/admin/rules", "/api/v1/admin/overrides", "/api/v1/admin/experiments",
    ):  # fmt: skip
        assert p in paths
    assert "ErrorResponse" in spec["components"]["schemas"]
    assert client.get("/docs").status_code == 200


def test_health_ready_metrics(ctx):
    client, _ = ctx
    assert client.get("/health").json() == {"status": "ok"}
    ready = client.get("/ready").json()
    assert ready["checks"]["rules"] == "database"
    client.post(
        "/api/v1/pricing/compute",
        json={"region_id": "sg-central", "product_type": PRODUCT},
        headers=auth(client),
    )
    body = client.get("/metrics").content
    assert b"pricing_decisions_total" in body and b"http_requests_total" in body


# ------------------------------------------------------------------------------------ privacy
def test_privacy_request_flow_rbac_overdue_and_audit(ctx):
    from src.compliance.audit_log import InMemoryAuditLog
    from src.compliance.privacy import InMemoryRequestStore, InMemorySource, PrivacyService
    from src.security.crypto import EnvelopeCipher
    from src.security.pii import hash_identifier

    client, c = ctx
    salt = "test-salt"
    events = InMemorySource("events", [{"user_hash": hash_identifier("rider-7", salt), "x": 1}])
    now = [1_000_000.0]
    c.privacy = PrivacyService(
        InMemoryRequestStore(),
        [events],
        InMemoryAuditLog("k"),
        EnvelopeCipher.from_setting(TEST_KEK_B64),
        salt,
        clock=lambda: now[0],
    )
    url = "/api/v1/privacy/requests"
    body = {"kind": "erasure", "user_id": "rider-7", "contact": "rider7@example.com"}
    assert client.post(url, json=body, headers=auth(client, "pricing-admin")).status_code == 403
    officer = auth(client, "privacy-officer")
    created = client.post(url, json=body, headers=officer)
    assert created.status_code == 201, created.text
    assert "rider7@example.com" not in created.text and "contact_enc" not in created.json()
    rid = created.json()["id"]

    assert client.get(url, params={"overdue": True}, headers=officer).json() == []
    now[0] += 31 * 86400
    assert [r["id"] for r in client.get(url, params={"overdue": True}, headers=officer).json()] == [
        rid
    ]

    done = client.post(f"{url}/{rid}/process", headers=officer)
    assert done.status_code == 200 and done.json()["status"] == "completed", done.text
    assert events.rows == [] and done.json()["has_contact"] is False
    assert client.post(f"{url}/{rid}/process", headers=officer).status_code == 409
    v = client.get("/api/v1/privacy/audit/verify", headers=officer)
    assert v.status_code == 200 and v.json()["ok"] is True, v.text


TEST_KEK_B64 = "ZGV2LW9ubHktZGF0YS1rZXktY2hhbmdlLW1lLTAwMDA="
