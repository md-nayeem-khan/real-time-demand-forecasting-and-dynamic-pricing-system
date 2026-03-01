"""Weekly cost and right-sizing report (issue #25).

    python -m src.finops.cost_report --prometheus http://prometheus:9090
    python -m src.finops.cost_report --prometheus $PROMETHEUS_URL --webhook-url $REPORT_WEBHOOK_URL

Estimates compute spend per owning team from the ``cost:*`` recording rules
(deployments/observability/prometheus/rules/cost.yml), compares the projected month with the
budgets in config/finops/cost_model.yaml, prices one million served quotes, and lists
containers whose requests are far from their P95 usage over the lookback window with a
recommended request and the monthly saving. Runs as the Helm CronJob ``cost-report``.

These are request-based estimates at list price (see cost_model.yaml); the invoice comes from
the cloud bill filtered by the same ``team`` / ``cost-center`` tags.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import yaml

from src.ops.delivery import post_webhook, write_report
from src.ops.prometheus import Prometheus

CONFIG = Path(__file__).resolve().parents[2] / "config/finops/cost_model.yaml"
GIB = 1024**3
NAMESPACES_RE = "pricing|streaming|data|ml|observability"


def load_model(path: Path = CONFIG) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


@dataclass
class TeamCost:
    team: str
    hourly_usd: float
    projected_month_usd: float
    budget_usd: float | None

    @property
    def budget_used(self) -> float | None:
        return self.projected_month_usd / self.budget_usd if self.budget_usd else None

    def status(self, thresholds: dict) -> str:
        used = self.budget_used
        if used is None:
            return "no budget"
        if used >= thresholds["critical"]:
            return "over budget"
        if used >= thresholds["warning"]:
            return "at risk"
        return "ok"


@dataclass
class Recommendation:
    namespace: str
    container: str
    resource: str  # cpu (cores) | memory (GiB)
    replicas: int
    request: float
    p95_usage: float
    recommended: float
    verdict: str  # over-provisioned | under-provisioned
    monthly_delta_usd: float  # negative = saving

    @property
    def utilisation(self) -> float | None:
        return self.p95_usage / self.request if self.request else None


@dataclass
class CostReport:
    generated_at: datetime
    lookback: str
    teams: list[TeamCost]
    usd_per_million_prices: float | None
    recommendations: list[Recommendation] = field(default_factory=list)
    thresholds: dict = field(default_factory=dict)

    @property
    def total_month_usd(self) -> float:
        return sum(t.projected_month_usd for t in self.teams)

    @property
    def potential_saving_usd(self) -> float:
        return -sum(r.monthly_delta_usd for r in self.recommendations if r.monthly_delta_usd < 0)

    def to_dict(self) -> dict:
        return {
            "generated_at": self.generated_at.isoformat(),
            "lookback": self.lookback,
            "total_projected_month_usd": round(self.total_month_usd, 2),
            "potential_monthly_saving_usd": round(self.potential_saving_usd, 2),
            "usd_per_million_prices": self.usd_per_million_prices,
            "teams": [
                {**asdict(t), "budget_used": t.budget_used, "status": t.status(self.thresholds)}
                for t in self.teams
            ],
            "recommendations": [
                {**asdict(r), "utilisation": r.utilisation} for r in self.recommendations
            ],
        }


def _key(m: dict) -> tuple[str, str]:
    return m.get("namespace", ""), m.get("container", "")


def _series(prom: Prometheus, expr: str) -> dict[tuple[str, str], float]:
    return {_key(s["metric"]): s["value"] for s in prom.query(expr)}


def rightsizing(prom: Prometheus, model: dict) -> list[Recommendation]:
    rs, prices = model["rightsizing"], model["unit_prices_usd_per_hour"]
    lb, hours = rs["lookback"], model["hours_per_month"]
    sel = f'namespace=~"{NAMESPACES_RE}",container!="",container!="POD"'
    queries = {
        "cpu": (
            f'max by (namespace, container) (kube_pod_container_resource_requests{{resource="cpu",{sel}}})',
            f"max by (namespace, container) (quantile_over_time(0.95, "
            f"(sum by (namespace, pod, container) (rate(container_cpu_usage_seconds_total{{{sel}}}[5m])))[{lb}:5m]))",
            1.0,
            prices["cpu_core"],
        ),
        "memory": (
            f'max by (namespace, container) (kube_pod_container_resource_requests{{resource="memory",{sel}}})',
            f"max by (namespace, container) (quantile_over_time(0.95, container_memory_working_set_bytes{{{sel}}}[{lb}]))",
            float(GIB),
            prices["memory_gib"],
        ),
    }
    replicas = _series(
        prom,
        f'count by (namespace, container) (kube_pod_container_resource_requests{{resource="cpu",{sel}}})',
    )
    out: list[Recommendation] = []
    for resource, (req_q, use_q, unit, price) in queries.items():
        requests, usage = _series(prom, req_q), _series(prom, use_q)
        for key, req in requests.items():
            if key not in usage or req <= 0:
                continue
            request, p95 = req / unit, usage[key] / unit
            ratio = p95 / request
            if ratio < rs["over_provisioned_below"]:
                verdict = "over-provisioned"
            elif ratio > rs["under_provisioned_above"]:
                verdict = "under-provisioned"
            else:
                continue
            recommended = _round_request(resource, p95 * rs["headroom"])
            if recommended == request:
                continue
            n = int(replicas.get(key, 1)) or 1
            out.append(
                Recommendation(
                    namespace=key[0], container=key[1], resource=resource, replicas=n,
                    request=round(request, 3), p95_usage=round(p95, 3), recommended=recommended,
                    verdict=verdict, monthly_delta_usd=round((recommended - request) * price * hours * n, 2),
                )  # fmt: skip
            )
    return sorted(out, key=lambda r: r.monthly_delta_usd)


def _round_request(resource: str, value: float) -> float:
    """Requests people would actually write: CPU to 50m, memory to 64Mi, with a floor."""
    if resource == "cpu":
        return max(0.05, round(-(-value // 0.05) * 0.05, 2))
    step = 64 / 1024
    return max(step, round(-(-value // step) * step, 4))


def collect(prom: Prometheus, model: dict, now: datetime | None = None) -> CostReport:
    hourly = prom.by_label("cost:hourly_usd:sum_by_team", "team")
    projected = prom.by_label("cost:monthly_projected_usd:sum_by_team", "team")
    budgets = model["budgets_usd_per_month"]
    teams = [
        TeamCost(
            team=t,
            hourly_usd=round(hourly.get(t, 0.0), 4),
            projected_month_usd=round(
                projected.get(t, hourly.get(t, 0.0) * model["hours_per_month"]), 2
            ),
            budget_usd=budgets.get(t),
        )
        for t in sorted(set(hourly) | set(projected) | set(budgets))
    ]
    return CostReport(
        generated_at=now or datetime.now(UTC),
        lookback=model["rightsizing"]["lookback"],
        teams=teams,
        usd_per_million_prices=prom.scalar("cost:usd_per_million_prices"),
        recommendations=rightsizing(prom, model),
        thresholds=model["alert_thresholds"],
    )


def _usd(v: float | None) -> str:
    return "—" if v is None else f"${v:,.2f}"


def _qty(resource: str, v: float) -> str:
    return f"{v * 1000:.0f}m" if resource == "cpu" else f"{v * 1024:.0f}Mi"


def render_markdown(r: CostReport) -> str:
    lines = [
        f"# Compute cost report — {r.generated_at:%Y-%m-%d}",
        "",
        f"Projected month: **{_usd(r.total_month_usd)}** · potential saving from right-sizing: "
        f"**{_usd(r.potential_saving_usd)}/month** · cost per 1M prices served: "
        f"**{_usd(r.usd_per_million_prices)}**",
        "",
        "_Request-based estimate at list price (config/finops/cost_model.yaml); the cloud bill is authoritative._",
        "",
        "## Budgets",
        "",
        "| Team | $/hour | Projected month | Budget | Used | Status |",
        "|---|---:|---:|---:|---:|---|",
    ]
    for t in sorted(r.teams, key=lambda t: -(t.budget_used or 0)):
        used = "—" if t.budget_used is None else f"{t.budget_used * 100:.0f}%"
        lines.append(
            f"| {t.team} | {_usd(t.hourly_usd)} | {_usd(t.projected_month_usd)} | {_usd(t.budget_usd)} "
            f"| {used} | {t.status(r.thresholds)} |"
        )
    lines += ["", f"## Right-sizing (P95 usage over {r.lookback})", ""]
    if not r.recommendations:
        lines.append("No container is outside the target utilisation band.")
    else:
        lines += [
            "| Namespace | Container | Resource | Replicas | Request | P95 use | Recommended | Verdict | $/month |",
            "|---|---|---|---:|---:|---:|---:|---|---:|",
        ]
        for x in r.recommendations:
            lines.append(
                f"| {x.namespace} | {x.container} | {x.resource} | {x.replicas} | {_qty(x.resource, x.request)} "
                f"| {_qty(x.resource, x.p95_usage)} | {_qty(x.resource, x.recommended)} | {x.verdict} "
                f"| {x.monthly_delta_usd:+,.2f} |"
            )
        lines += [
            "",
            "Under-provisioned containers cost more after the change but risk throttling / OOM kills "
            "today; raise them first. Apply via the chart's per-service `resources` values.",
        ]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None, prom: Prometheus | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--prometheus", default="http://127.0.0.1:9090")
    ap.add_argument("--config", type=Path, default=CONFIG)
    ap.add_argument("--out", type=Path, default=Path("reports/cost"))
    ap.add_argument("--webhook-url", default=None, help="Slack/Teams incoming webhook (optional)")
    args = ap.parse_args(argv)

    report = collect(prom or Prometheus(args.prometheus), load_model(args.config))
    md = render_markdown(report)
    write_report(args.out, f"cost-{report.generated_at:%Y-%m-%d}", md, report.to_dict())
    print(md)
    if args.webhook_url and not post_webhook(args.webhook_url, md):
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
