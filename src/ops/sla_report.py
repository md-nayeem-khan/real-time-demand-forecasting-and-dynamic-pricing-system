"""Monthly SLA report (issue #24).

    python -m src.ops.sla_report --month 2026-11 --prometheus http://prometheus:9090
    python -m src.ops.sla_report --month previous --webhook-url $SLA_REPORT_WEBHOOK_URL

Reads the raw request / latency / freshness series for one calendar month (UTC) from Prometheus,
compares them with config/ops/sla.yaml and writes Markdown + JSON (``--out``). With a webhook URL
(Slack / Teams incoming webhook) the Markdown is posted too. Runs on the 1st of each month as a
Kubernetes CronJob (Helm ``cronJobs.sla-report``), because Prometheus is not reachable from CI.

Prometheus must retain at least the month being reported (the chart sets 35 days); for longer
history point ``--prometheus`` at Thanos / Mimir, which speak the same API.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import yaml

from src.ops.delivery import post_webhook, write_report
from src.ops.prometheus import Prometheus

CONFIG = Path(__file__).resolve().parents[2] / "config/ops/sla.yaml"
SERVICES_RE = "pricing-api|ingestion-api"


def month_bounds(month: str, now: datetime | None = None) -> tuple[datetime, datetime]:
    """[start, end) of ``YYYY-MM`` (or ``previous`` / ``current``) in UTC; a month still in
    progress ends now."""
    now = now or datetime.now(UTC)
    if month in ("previous", "current"):
        y, m = now.year, now.month
        if month == "previous":
            y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    else:
        y, m = (int(x) for x in month.split("-"))
    start = datetime(y, m, 1, tzinfo=UTC)
    end = datetime(y + (m == 12), 1 if m == 12 else m + 1, 1, tzinfo=UTC)
    return start, min(end, now)


@dataclass
class ServiceSla:
    service: str
    requests: float | None
    availability: float | None
    latency_p99_ms: float | None
    latency_good_ratio: float | None
    targets: dict
    checks: dict[str, bool | None] = field(default_factory=dict)

    @property
    def error_budget_used(self) -> float | None:
        if self.availability is None:
            return None
        return (1.0 - self.availability) / (1.0 - self.targets["availability"])

    def evaluate(self) -> ServiceSla:
        t = self.targets

        def ge(v, target):
            return None if v is None else v >= target

        self.checks = {
            "availability": ge(self.availability, t["availability"]),
            "latency_p99": (
                None if self.latency_p99_ms is None else self.latency_p99_ms <= t["latency_p99_ms"]
            ),
            "latency_good_ratio": ge(self.latency_good_ratio, t["latency_good_ratio"]),
        }
        return self


@dataclass
class SlaReport:
    month: str
    start: str
    end: str
    services: list[ServiceSla]
    freshness_good_ratio: float | None
    freshness_target: float
    critical_alerts: dict[str, float]
    generated_at: str

    @property
    def met(self) -> bool:
        vals = [v for s in self.services for v in s.checks.values()]
        if self.freshness_good_ratio is not None:
            vals.append(self.freshness_good_ratio >= self.freshness_target)
        return all(v is not False for v in vals)

    def to_dict(self) -> dict:
        d = {k: v for k, v in vars(self).items() if k != "services"}
        d["services"] = [
            vars(s) | {"error_budget_used": s.error_budget_used} for s in self.services
        ]
        d["met"] = self.met
        return d


def collect(prom: Prometheus, start: datetime, end: datetime, config: dict) -> SlaReport:
    rng = f"{max(60, int((end - start).total_seconds()))}s"
    at = end.timestamp()
    sel = f'service=~"{SERVICES_RE}"'
    total = prom.by_label(
        f"sum by (service) (increase(http_requests_total{{{sel}}}[{rng}]))", "service", at
    )
    errors = prom.by_label(
        f'sum by (service) (increase(http_requests_total{{{sel},status=~"5.."}}[{rng}]))',
        "service",
        at,
    )
    p99 = prom.by_label(
        f"histogram_quantile(0.99, sum by (service, le) (increase(http_request_duration_seconds_bucket{{{sel}}}[{rng}])))",
        "service", at,
    )  # fmt: skip
    good = prom.by_label(
        f'sum by (service) (increase(http_request_duration_seconds_bucket{{{sel},le="0.05"}}[{rng}]))',
        "service", at,
    )  # fmt: skip
    count = prom.by_label(
        f"sum by (service) (increase(http_request_duration_seconds_count{{{sel}}}[{rng}]))",
        "service",
        at,
    )
    freshness = prom.scalar(f"avg_over_time(sla:freshness_good:bool[{rng}])", at)
    alerts = prom.by_label(
        f'count by (alertname) (max_over_time(ALERTS{{alertstate="firing",severity="critical"}}[{rng}]))',
        "alertname", at,
    )  # fmt: skip

    services = []
    for name, targets in config["services"].items():
        n = total.get(name)
        avail = None if not n else 1.0 - errors.get(name, 0.0) / n
        lat = p99.get(name)
        services.append(
            ServiceSla(
                service=name,
                requests=round(n) if n else None,
                availability=avail,
                latency_p99_ms=None if lat is None or lat != lat else round(lat * 1000, 2),
                latency_good_ratio=(good.get(name, 0.0) / count[name]) if count.get(name) else None,
                targets=targets,
            ).evaluate()
        )
    return SlaReport(
        month=start.strftime("%Y-%m"),
        start=start.isoformat(),
        end=end.isoformat(),
        services=services,
        freshness_good_ratio=freshness,
        freshness_target=config["data"]["freshness"]["good_minutes_ratio"],
        critical_alerts=alerts,
        generated_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )


def _pct(v: float | None, digits: int = 3) -> str:
    return "no data" if v is None else f"{v * 100:.{digits}f} %"


def _mark(ok: bool | None) -> str:
    return {True: "met", False: "**MISSED**", None: "no data"}[ok]


def render_markdown(r: SlaReport) -> str:
    lines = [
        f"# SLA report {r.month}",
        "",
        f"Period {r.start} to {r.end} (UTC). Overall: **{'SLA met' if r.met else 'SLA MISSED'}**.",
        "",
        "| Service | Requests | Availability | Error budget used | P99 | Within 50 ms |",
        "|---|---|---|---|---|---|",
    ]
    for s in r.services:
        t = s.targets
        budget = "no data" if s.error_budget_used is None else f"{s.error_budget_used * 100:.0f} %"
        p99 = "no data" if s.latency_p99_ms is None else f"{s.latency_p99_ms} ms"
        lines.append(
            f"| {s.service} | {s.requests or 0:,} "
            f"| {_pct(s.availability)} (target {_pct(t['availability'], 1)}, {_mark(s.checks['availability'])}) "
            f"| {budget} "
            f"| {p99} (target {t['latency_p99_ms']} ms, {_mark(s.checks['latency_p99'])}) "
            f"| {_pct(s.latency_good_ratio, 2)} (target {_pct(t['latency_good_ratio'], 0)}, {_mark(s.checks['latency_good_ratio'])}) |"
        )
    fresh_ok = (
        None if r.freshness_good_ratio is None else r.freshness_good_ratio >= r.freshness_target
    )
    lines += [
        "",
        f"**Data freshness:** features < 1 min behind for {_pct(r.freshness_good_ratio, 2)} of minutes "
        f"(target {_pct(r.freshness_target, 1)}, {_mark(fresh_ok)}).",
        "",
        "## Critical alerts that fired",
        "",
    ]
    if r.critical_alerts:
        lines += [f"* `{name}`" for name in sorted(r.critical_alerts)]
    else:
        lines.append("None.")
    lines += [
        "",
        "Error budget policy (config/ops/sla.yaml): below 25 % remaining, feature releases freeze;",
        "a missed SLA gets a post-incident review within 5 business days.",
    ]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--month", default="previous", help="YYYY-MM, previous or current")
    ap.add_argument("--prometheus", default="http://127.0.0.1:9090")
    ap.add_argument("--config", type=Path, default=CONFIG)
    ap.add_argument("--out", type=Path, default=Path("reports/sla"))
    ap.add_argument("--webhook-url", default=None, help="Slack/Teams incoming webhook (optional)")
    args = ap.parse_args(argv)

    config = yaml.safe_load(args.config.read_text(encoding="utf-8"))
    start, end = month_bounds(args.month)
    report = collect(Prometheus(args.prometheus), start, end, config)
    md = render_markdown(report)
    write_report(args.out, f"sla-{report.month}", md, report.to_dict())
    print(md)
    if args.webhook_url and not post_webhook(args.webhook_url, md):
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
