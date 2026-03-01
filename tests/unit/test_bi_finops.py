"""BI KPI report and FinOps cost report (issue #25)."""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import yaml

from src.bi import report as bi
from src.finops import cost_report as cost
from src.ops.delivery import post_webhook
from src.ops.prometheus import Prometheus

ROOT = Path(__file__).resolve().parents[2]


# ------------------------------------------------------------------------------------- BI
class FakeResult:
    def __init__(self, rows):
        self.result_rows = rows


class FakeClickHouse:
    """Returns canned KPI rows keyed by (window start, grouped-by-region)."""

    def __init__(self, data: dict):
        self.data, self.calls = data, []

    def query(self, sql, parameters):
        by_region = "GROUP BY region_id" in sql
        self.calls.append((parameters["start"], by_region))
        return FakeResult(self.data.get((parameters["start"].date(), by_region), []))


def row(
    searches, bookings, revenue, quotes, avg_price, avg_mult, max_mult=2.0, surge=0, degraded=0.0
):
    return [searches, bookings, 0, revenue, quotes, avg_price * quotes, avg_mult * quotes, max_mult, surge,
            degraded * quotes]  # fmt: skip


def test_period_bounds():
    s, e, _ = bi.period_bounds("daily", date(2026, 12, 20))
    assert (s, e) == (datetime(2026, 12, 20, tzinfo=UTC), datetime(2026, 12, 21, tzinfo=UTC))
    s, e, _ = bi.period_bounds("weekly", date(2026, 12, 17))  # a Thursday
    assert s == datetime(2026, 12, 14, tzinfo=UTC) and (e - s).days == 7
    s, _, _ = bi.period_bounds("daily")
    assert s.date() < datetime.now(UTC).date()
    with pytest.raises(ValueError):
        bi.period_bounds("monthly")


def test_change_handles_missing_baseline():
    assert bi.change(150, 100) == pytest.approx(0.5)
    assert bi.change(1, 0) is None and bi.change(None, 1) is None


def test_daily_report_kpis_deltas_and_regions(tmp_path):
    cur, prev = date(2026, 12, 20), date(2026, 12, 19)
    ch = FakeClickHouse({
        (cur, False): [row(400, 100, 1000.0, 200, 9.0, 1.3, surge=12, degraded=0.01)],
        (prev, False): [row(400, 80, 800.0, 200, 8.0, 1.1)],
        (cur, True): [["sg", *row(300, 80, 900.0, 150, 9.5, 1.4)], ["kl", *row(100, 20, 100.0, 50, 7.5, 1.0)]],
        (prev, True): [["sg", *row(300, 60, 600.0, 150, 8.0, 1.1)]],
    })  # fmt: skip
    r = bi.collect(ch, "daily", cur)
    k = r.current.summary()
    assert k["conversion"] == pytest.approx(0.25)
    assert k["avg_price_usd"] == pytest.approx(9.0)
    assert k["avg_multiplier"] == pytest.approx(1.3)
    assert k["revenue_per_booking"] == pytest.approx(10.0)
    assert k["degraded_share"] == pytest.approx(0.01)
    d = r.deltas()
    assert d["revenue_usd"] == pytest.approx(0.25) and d["bookings"] == pytest.approx(0.25)

    md = bi.render_markdown(r)
    assert "Daily business report — 2026-12-20" in md
    assert md.index("| sg |") < md.index("| kl |")  # sorted by revenue
    assert "▲ +50.0%" in md  # sg revenue 600 -> 900
    kl_line = next(line for line in md.splitlines() if line.startswith("| kl |"))
    assert kl_line.split("|")[3].strip() == "—"  # no baseline for kl
    data = r.to_dict()
    assert data["regions"]["sg"]["revenue_change"] == pytest.approx(0.5)
    json.dumps(data, default=str)


def test_weekly_label_and_empty_window():
    ch = FakeClickHouse({})
    r = bi.collect(ch, "weekly", date(2026, 12, 17))
    assert r.label == "2026-W51"
    assert r.current.conversion is None and r.current.avg_price_usd is None
    md = bi.render_markdown(r)
    assert "_no data in this window_" in md and "Weekly" in md
    # both windows queried overall and per region
    assert len(ch.calls) == 4


def _prom(handler) -> Prometheus:
    return Prometheus("http://prom", transport=httpx.MockTransport(handler))


def _vector(series):
    return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": [
        {"metric": m, "value": [0, str(v)]} for m, v in series]}})  # fmt: skip


def test_experiment_arms_from_prometheus():
    def handler(req: httpx.Request):
        q = parse_qs(urlparse(str(req.url)).query)["query"][0]
        assert "[86400s]" in q
        if "experiment_revenue_total" in q:
            return _vector([({"experiment": "e1", "variant": "control"}, 500.0)])
        return _vector([
            ({"experiment": "e1", "variant": "control", "event": "exposure"}, 1000.0),
            ({"experiment": "e1", "variant": "control", "event": "conversion"}, 100.0),
            ({"experiment": "e1", "variant": "treatment", "event": "exposure"}, 0.0),
        ])  # fmt: skip

    ch = FakeClickHouse({})
    r = bi.collect(ch, "daily", date(2026, 12, 20), prom=_prom(handler))
    arms = {a["variant"]: a for a in r.experiments}
    assert arms["control"]["conversion_rate"] == pytest.approx(0.1)
    assert arms["control"]["revenue_per_exposure"] == pytest.approx(0.5)
    assert arms["treatment"]["conversion_rate"] is None
    assert "## Experiments" in bi.render_markdown(r)


def test_bi_main_writes_files_and_posts(tmp_path, monkeypatch):
    posted = []
    monkeypatch.setattr(bi, "post_webhook", lambda url, text: posted.append(url) or False)
    ch = FakeClickHouse({(date(2026, 12, 20), False): [row(10, 1, 5.0, 2, 4.0, 1.0)]})
    rc = bi.main(["--period", "daily", "--date", "2026-12-20", "--out", str(tmp_path),
                  "--webhook-url", "http://hook"], client=ch)  # fmt: skip
    assert rc == 2 and posted == ["http://hook"]  # delivery failure is reported
    assert (tmp_path / "bi-daily-2026-12-20.md").exists()
    assert (
        json.loads((tmp_path / "bi-daily-2026-12-20.json").read_text())["current"]["bookings"] == 1
    )


def test_kpi_sql_aliases_do_not_shadow_columns():
    # ClickHouse rejects sum(x) AS x when another aggregate reads x (ILLEGAL_AGGREGATION)
    aliases = re.findall(r"AS (\w+)", bi.KPI_SQL)
    assert aliases and all(a.startswith("k_") for a in aliases)


# ---------------------------------------------------------------------------------- delivery
def test_post_webhook_retries_then_gives_up():
    calls = []

    def handler(req):
        calls.append(json.loads(req.content)["text"])
        return httpx.Response(500 if len(calls) < 2 else 200)

    assert post_webhook(
        "http://hook", "hi", transport=httpx.MockTransport(handler), sleep=lambda s: None
    )
    assert calls == ["hi", "hi"]
    bad = httpx.MockTransport(lambda r: httpx.Response(503))
    assert not post_webhook("http://hook", "hi", attempts=2, transport=bad, sleep=lambda s: None)


# ------------------------------------------------------------------------------------- cost
MODEL = cost.load_model()


def cost_handler(overrides: dict | None = None):
    """Prometheus stub: answers each query by matching a fragment of its PromQL."""
    o = overrides or {}

    def handler(req: httpx.Request):
        q = parse_qs(urlparse(str(req.url)).query)["query"][0]
        if q == "cost:hourly_usd:sum_by_team":
            return _vector(o.get("hourly", [({"team": "pricing"}, 4.0), ({"team": "data"}, 1.0)]))
        if q == "cost:monthly_projected_usd:sum_by_team":
            return _vector(o.get("projected", [({"team": "pricing"}, 2920.0)]))
        if q == "cost:usd_per_million_prices":
            return _vector(o.get("per_million", [({}, 0.42)]))
        if q.startswith("count by"):
            return _vector([({"namespace": "pricing", "container": "api"}, 3)])
        if 'resource="cpu"' in q and "requests" in q:
            return _vector([({"namespace": "pricing", "container": "api"}, 2.0),
                            ({"namespace": "pricing", "container": "worker"}, 0.5),
                            ({"namespace": "pricing", "container": "ok"}, 1.0)])  # fmt: skip
        if "container_cpu_usage_seconds_total" in q:
            return _vector([({"namespace": "pricing", "container": "api"}, 0.3),
                            ({"namespace": "pricing", "container": "worker"}, 0.49),
                            ({"namespace": "pricing", "container": "ok"}, 0.6)])  # fmt: skip
        if 'resource="memory"' in q:
            return _vector([({"namespace": "pricing", "container": "api"}, 2 * cost.GIB)])
        if "container_memory_working_set_bytes" in q:
            return _vector([({"namespace": "pricing", "container": "api"}, 0.25 * cost.GIB)])
        raise AssertionError(q)

    return handler


def test_cost_report_budgets_and_rightsizing():
    r = cost.collect(_prom(cost_handler()), MODEL, now=datetime(2026, 12, 28, tzinfo=UTC))
    teams = {t.team: t for t in r.teams}
    assert teams["pricing"].budget_used == pytest.approx(2920 / 3000)
    assert teams["pricing"].status(MODEL["alert_thresholds"]) == "at risk"
    # no projected series yet: falls back to hourly x hours_per_month
    assert teams["data"].projected_month_usd == pytest.approx(730.0)
    assert (
        teams["security"].hourly_usd == 0
        and teams["security"].status(MODEL["alert_thresholds"]) == "ok"
    )

    recs = {(x.container, x.resource): x for x in r.recommendations}
    api_cpu = recs[("api", "cpu")]
    assert api_cpu.verdict == "over-provisioned" and api_cpu.recommended == pytest.approx(
        0.4
    )  # 0.3 x 1.3 -> 50m steps
    assert api_cpu.replicas == 3
    assert api_cpu.monthly_delta_usd == pytest.approx((0.4 - 2.0) * 0.024 * 730 * 3, abs=0.01)
    assert recs[("worker", "cpu")].verdict == "under-provisioned"  # 98 % of request
    assert recs[("api", "memory")].recommended == pytest.approx(0.375)  # 0.325 GiB -> 384Mi
    assert ("ok", "cpu") not in recs
    assert r.potential_saving_usd > 0

    md = cost.render_markdown(r)
    assert "| pricing | api | cpu | 3 | 2000m | 300m | 400m | over-provisioned |" in md
    assert "$0.42" in md
    json.dumps(r.to_dict())


def test_cost_report_status_bands_and_empty_recommendations(tmp_path):
    over = cost.TeamCost("x", 1, 400, 300)
    assert over.status(MODEL["alert_thresholds"]) == "over budget"
    assert cost.TeamCost("y", 1, 1, None).status(MODEL["alert_thresholds"]) == "no budget"
    r = cost.CostReport(
        datetime(2026, 12, 28, tzinfo=UTC), "7d", [over], None, [], MODEL["alert_thresholds"]
    )
    assert "No container is outside" in cost.render_markdown(r)

    rc = cost.main(["--out", str(tmp_path)], prom=_prom(cost_handler({"per_million": []})))
    assert rc == 0 and list(tmp_path.glob("cost-*.md"))


def test_round_request():
    assert cost._round_request("cpu", 0.01) == 0.05
    assert cost._round_request("cpu", 0.26) == 0.3
    assert cost._round_request("memory", 0.1) == pytest.approx(0.125)


def test_cost_model_matches_prometheus_rules():
    """config/finops/cost_model.yaml and rules/cost.yml must not drift apart."""
    rules = yaml.safe_load(
        (ROOT / "deployments/observability/prometheus/rules/cost.yml").read_text("utf-8")
    )
    by_name = {r.get("record") or r["alert"]: r for g in rules["groups"] for r in g["rules"]}
    hourly = by_name["cost:hourly_usd:sum_by_team"]["expr"]
    prices = MODEL["unit_prices_usd_per_hour"]
    assert f"cost:cpu_request_cores:sum_by_team * {prices['cpu_core']:.4f}" in hourly
    assert f"cost:memory_request_gib:sum_by_team * {prices['memory_gib']:.4f}" in hourly
    assert (
        f"* {MODEL['hours_per_month']}" in by_name["cost:monthly_projected_usd:sum_by_team"]["expr"]
    )
    pairs = re.findall(
        r'vector\((\d+)\), "team", "([\w-]+)"', by_name["cost:monthly_budget_usd"]["expr"]
    )
    assert {t: int(v) for v, t in pairs} == MODEL["budgets_usd_per_month"]
    th = MODEL["alert_thresholds"]
    assert by_name["CostBudgetForecastHigh"]["expr"].endswith(f"> {th['warning']}")
    assert by_name["CostBudgetExceeded"]["expr"].endswith(f"> {th['critical']}")


def test_helm_cronjobs_point_at_real_modules():
    values = yaml.safe_load(
        (ROOT / "deployments/kubernetes/helm/pricing-system/values.yaml").read_text("utf-8")
    )
    for name, job in values["cronJobs"].items():
        mod = re.search(r"python -m ([\w.]+)", " ".join(job["command"])).group(1)
        assert (ROOT / (mod.replace(".", "/") + ".py")).exists(), f"{name}: {mod} missing"
