"""SLA report, Prometheus client, post-deploy smoke test and load profiles (issues #23, #24)."""

from __future__ import annotations

import json
import math
import re
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import yaml

from scripts import smoke_test
from src.ops import sla_report
from src.ops.prometheus import Prometheus, PrometheusError
from tests.load import profiles

ROOT = Path(__file__).resolve().parents[2]
CONFIG = yaml.safe_load((ROOT / "config/ops/sla.yaml").read_text("utf-8"))


def _vector(series):
    return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": [
        {"metric": m, "value": [0, str(v)]} for m, v in series]}})  # fmt: skip


def _prom(handler) -> Prometheus:
    return Prometheus("http://prom", transport=httpx.MockTransport(handler))


# ------------------------------------------------------------------------------- prometheus
def test_prometheus_client_vector_scalar_and_errors():
    def handler(req):
        q = parse_qs(urlparse(str(req.url)).query)
        if q["query"][0] == "scalar(1)":
            assert q["time"] == ["10.000"]
            return httpx.Response(
                200,
                json={"status": "success", "data": {"resultType": "scalar", "result": [0, "1"]}},
            )
        if q["query"][0] == "bad":
            return httpx.Response(400, text="parse error")
        if q["query"][0] == "fail":
            return httpx.Response(200, json={"status": "error", "error": "boom"})
        return _vector([({"service": "a"}, 2)])

    p = _prom(handler)
    assert p.scalar("scalar(1)", at=10) == 1.0
    assert p.by_label("x", "service") == {"a": 2.0}
    with pytest.raises(PrometheusError, match="400"):
        p.query("bad")
    with pytest.raises(PrometheusError, match="boom"):
        p.query("fail")


# ------------------------------------------------------------------------------- SLA report
def test_month_bounds():
    now = datetime(2026, 1, 15, tzinfo=UTC)
    assert sla_report.month_bounds("previous", now) == (
        datetime(2025, 12, 1, tzinfo=UTC),
        datetime(2026, 1, 1, tzinfo=UTC),
    )
    assert sla_report.month_bounds("current", now) == (datetime(2026, 1, 1, tzinfo=UTC), now)
    s, e = sla_report.month_bounds("2025-12", now)
    assert (s.month, e.year, e.month) == (12, 2026, 1)


def sla_handler(errors_pricing=50.0, p99=0.04, freshness=0.999, alerts=()):
    def handler(req):
        q = parse_qs(urlparse(str(req.url)).query)["query"][0]
        if "ALERTS" in q:
            return _vector([({"alertname": a}, 1) for a in alerts])
        if "sla:freshness_good:bool" in q:
            return _vector([({}, freshness)] if freshness is not None else [])
        if "histogram_quantile" in q:
            return _vector(
                [({"service": "pricing-api"}, p99), ({"service": "ingestion-api"}, float("nan"))]
            )
        if 'status=~"5.."' in q:
            return _vector([({"service": "pricing-api"}, errors_pricing)])
        if 'le="0.05"' in q:
            return _vector([({"service": "pricing-api"}, 99_500.0)])
        if "http_request_duration_seconds_count" in q:
            return _vector([({"service": "pricing-api"}, 100_000.0)])
        if "http_requests_total" in q:
            return _vector([({"service": "pricing-api"}, 100_000.0)])
        raise AssertionError(q)

    return handler


def test_sla_report_met():
    s, e = datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 12, 1, tzinfo=UTC)
    r = sla_report.collect(_prom(sla_handler()), s, e, CONFIG)
    pricing = next(x for x in r.services if x.service == "pricing-api")
    assert pricing.availability == pytest.approx(0.9995)
    assert pricing.error_budget_used == pytest.approx(0.5)
    assert pricing.latency_p99_ms == 40.0 and pricing.checks["latency_p99"] is True
    assert pricing.latency_good_ratio == pytest.approx(0.995)
    ingestion = next(x for x in r.services if x.service == "ingestion-api")
    assert ingestion.availability is None and ingestion.latency_p99_ms is None  # NaN -> no data
    assert r.met
    md = sla_report.render_markdown(r)
    assert "SLA met" in md and "None." in md
    json.dumps(r.to_dict())


def test_sla_report_missed_and_main(tmp_path, monkeypatch):
    s, e = datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 12, 1, tzinfo=UTC)
    r = sla_report.collect(_prom(sla_handler(errors_pricing=500, p99=0.08, freshness=0.9,
                                              alerts=("PricingApiDown",))), s, e, CONFIG)  # fmt: skip
    assert not r.met
    md = sla_report.render_markdown(r)
    assert "SLA MISSED" in md and "**MISSED**" in md and "`PricingApiDown`" in md

    monkeypatch.setattr(sla_report, "Prometheus", lambda url: _prom(sla_handler()))
    posted = []
    monkeypatch.setattr(sla_report, "post_webhook", lambda url, text: posted.append(text) or True)
    assert (
        sla_report.main(["--month", "2026-11", "--out", str(tmp_path), "--webhook-url", "http://h"])
        == 0
    )
    assert (tmp_path / "sla-2026-11.json").exists() and posted


def test_sla_rules_match_config():
    """rules/sla.yml thresholds must be the targets in config/ops/sla.yaml."""
    text = (ROOT / "deployments/observability/prometheus/rules/sla.yml").read_text("utf-8")
    p = CONFIG["services"]["pricing-api"]
    assert f'< {p["availability"]}' in text
    assert f'le="{p["latency_p99_ms"] / 1000:g}"' in text
    assert f'{{service="pricing-api"}} < {p["latency_good_ratio"]}' in text
    budget = round(1 - p["availability"], 6)
    assert f"/ {budget:g})" in text
    assert (
        f"sla:freshness_good:ratio_30d < {CONFIG['data']['freshness']['good_minutes_ratio']}"
        in text
    )


# ------------------------------------------------------------------------------- smoke test
def smoke_client(price_status=200, degraded=False, health=200, token=200):
    def handler(req: httpx.Request):
        if req.url.path == "/health":
            return httpx.Response(health)
        if req.url.path == "/api/v1/auth/token":
            return httpx.Response(token, json={"access_token": "t"})
        assert req.headers["Authorization"] == "Bearer t"
        region = json.loads(req.content)["region_id"]
        if price_status != 200:
            return httpx.Response(price_status, text="nope")
        return httpx.Response(200, json={
            "price": 10.0, "currency": "SGD", "surge_multiplier": 1.2, "fallback_tier": "model",
            "degraded": degraded, "degraded_reasons": ["forecast_missing"] if degraded else [], "region": region})  # fmt: skip

    return httpx.Client(base_url="http://api", transport=httpx.MockTransport(handler))


def test_smoke_test_paths(capsys):
    run = smoke_test.run
    assert run("u", "c", "s", ["sg", "kl"], "standard_ride", False, smoke_client()) == []
    assert run("u", "c", "s", ["sg"], "standard_ride", False, smoke_client(degraded=True)) == []
    assert run("u", "c", "s", ["sg"], "standard_ride", True, smoke_client(degraded=True)) == [
        "sg: degraded (forecast_missing)"
    ]
    assert run("u", "c", "s", ["sg"], "p", False, smoke_client(health=503)) == [
        "/health is not 200"
    ]
    assert run("u", "c", "s", ["sg"], "p", False, smoke_client(token=401)) == [
        "token endpoint answered 401"
    ]
    assert run("u", "c", "s", ["sg"], "p", False, smoke_client(price_status=503))[0].startswith(
        "sg: HTTP 503"
    )

    def boom(req):
        raise httpx.ConnectError("refused")

    broken = httpx.Client(base_url="http://api", transport=httpx.MockTransport(boom))
    assert run("u", "c", "s", ["sg"], "p", False, broken)[0].startswith("transport error")


def test_smoke_test_main(monkeypatch):
    seen = {}

    def fake_run(url, client_id, secret, regions, product, strict):
        seen.update(secret=secret, regions=regions, strict=strict)
        return ["x"] if strict else []

    monkeypatch.setattr(smoke_test, "run", fake_run)
    assert smoke_test.main(["--regions", "sg, kl"]) == 0
    assert seen["secret"] == "rider-app-backend-dev-secret" and seen["regions"] == ["sg", "kl"]
    assert smoke_test.main(["--strict"]) == 1
    assert len(seen["regions"]) >= 1  # from config/regions.yaml


# ----------------------------------------------------------------------------- load profiles
def test_profiles_match_issue_targets():
    sustained = profiles.build_profile("sustained")
    assert sustained.total_s == 3600 and sustained.stages[0].rps == 10_000
    burst = profiles.build_profile("burst")
    assert [s.rps for s in burst.stages] == [10_000, 20_000, 10_000]
    assert burst.stages[1].duration_s == 300
    assert profiles.build_profile("smoke", scale=0.5).stages[0].rps == pytest.approx(100)
    with pytest.raises(ValueError):
        profiles.build_profile("soak")


def test_rps_at_ramps_up_but_not_down():
    p = profiles.build_profile("burst", scale=0.01, ramp_s=60)
    assert p.rps_at(0) == 0 and p.rps_at(30) == pytest.approx(50)
    assert p.rps_at(60) == 100
    assert p.rps_at(120 + 30) == pytest.approx(150)  # 100 -> 200 ramp
    assert p.rps_at(120 + 300) == 100  # drops straight back
    assert p.rps_at(p.total_s) is None


def test_percentile_users_env_and_judge():
    assert profiles.percentile_ms([5, 1, 3, 2, 4], 50) == 3
    assert profiles.percentile_ms(list(range(1, 101)), 99) == 99
    assert math.isnan(profiles.percentile_ms([], 50))
    assert (
        profiles.users_for(95, 10) == 10
        and profiles.users_for(0, 10) == 0
        and profiles.users_for(1, 10) == 1
    )
    p, per_user = profiles.profile_from_env({"LOAD_PROFILE": "burst", "LOAD_SCALE": "0.001",
                                             "LOAD_DURATION": "30", "LOAD_PER_USER_RPS": "5"})  # fmt: skip
    assert p.name == "burst" and p.stages[1].duration_s == 30 and per_user == 5
    ok = profiles.judge("price_compute", 5, 10, 40, failures=0, requests=1000)
    assert ok["passed"] and ok["budget_ms"]["p99"] == 45
    slow = profiles.judge("price_compute", 5, 10, 60, failures=0, requests=1000)
    assert not slow["passed"] and slow["checks"] == {"failures": True, "p99": False}
    failing = profiles.judge("other", 1, 1, 1, failures=2, requests=1000)
    assert not failing["passed"] and "budget_ms" not in failing


def test_budgets_match_readme_targets():
    readme = (ROOT / "README.md").read_text("utf-8")
    # the price-compute P99 budget must be inside the published < 50 ms SLA
    assert profiles.BUDGETS_MS["price_compute"][2] < 50
    assert re.search(r"P99", readme)
