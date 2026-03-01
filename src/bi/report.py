"""Automated business KPI reports (issue #25).

    python -m src.bi.report --period daily              # yesterday vs the day before
    python -m src.bi.report --period weekly             # last ISO week vs the week before
    python -m src.bi.report --period daily --date 2026-12-01 --webhook-url $REPORT_WEBHOOK_URL

KPIs come from ClickHouse ``business_kpis_hourly`` (migration 007): revenue (USD at the
``fx_rates`` table's rates), bookings, conversion (bookings / searches), average quoted price,
surge minutes and degraded-price share, overall and per region. With ``--prometheus`` the
report adds the A/B arms from the ``experiment_*_total`` counters over the same window (the
decision-grade statistics stay in ``GET /v1/experiments/{id}/report``).

Runs as the Helm CronJobs ``bi-daily`` and ``bi-weekly``; connection settings are the
services' own CLICKHOUSE_* env vars.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from src.ops.delivery import post_webhook, write_report

KPI_SQL = """
-- aliases are prefixed: ClickHouse resolves an alias that shadows a column inside other aggregates
SELECT
    {group}
    sum(searches)                                        AS k_searches,
    sum(bookings)                                        AS k_bookings,
    sum(cancels)                                         AS k_cancels,
    sum(revenue_usd)                                     AS k_revenue_usd,
    sum(price_quotes)                                    AS k_price_quotes,
    sum(avg_price_usd * price_quotes)                    AS k_price_usd_sum,
    sum(avg_multiplier * price_quotes)                   AS k_multiplier_sum,
    max(max_multiplier)                                  AS k_max_multiplier,
    sum(surge_minutes)                                   AS k_surge_minutes,
    sum(degraded_share * price_quotes)                   AS k_degraded_quotes
FROM business_kpis_hourly
WHERE hour >= %(start)s AND hour < %(end)s
{group_by}
"""

KPI_COLUMNS = (
    "searches", "bookings", "cancels", "revenue_usd", "price_quotes", "price_usd_sum",
    "multiplier_sum", "max_multiplier", "surge_minutes", "degraded_quotes",
)  # fmt: skip


@dataclass
class Kpis:
    searches: int = 0
    bookings: int = 0
    cancels: int = 0
    revenue_usd: float = 0.0
    price_quotes: int = 0
    price_usd_sum: float = 0.0
    multiplier_sum: float = 0.0
    max_multiplier: float = 0.0
    surge_minutes: int = 0
    degraded_quotes: float = 0.0

    @classmethod
    def from_row(cls, row) -> Kpis:
        v = dict(zip(KPI_COLUMNS, row, strict=True))
        return cls(**{k: (x if x is not None else 0) for k, x in v.items()})

    @property
    def conversion(self) -> float | None:
        return self.bookings / self.searches if self.searches else None

    @property
    def avg_price_usd(self) -> float | None:
        return self.price_usd_sum / self.price_quotes if self.price_quotes else None

    @property
    def avg_multiplier(self) -> float | None:
        return self.multiplier_sum / self.price_quotes if self.price_quotes else None

    @property
    def degraded_share(self) -> float | None:
        return self.degraded_quotes / self.price_quotes if self.price_quotes else None

    @property
    def revenue_per_booking(self) -> float | None:
        return self.revenue_usd / self.bookings if self.bookings else None

    def summary(self) -> dict:
        return {
            "revenue_usd": round(self.revenue_usd, 2),
            "bookings": self.bookings,
            "searches": self.searches,
            "cancels": self.cancels,
            "conversion": self.conversion,
            "avg_price_usd": self.avg_price_usd,
            "revenue_per_booking": self.revenue_per_booking,
            "price_quotes": self.price_quotes,
            "avg_multiplier": self.avg_multiplier,
            "max_multiplier": self.max_multiplier,
            "surge_minutes": self.surge_minutes,
            "degraded_share": self.degraded_share,
        }


@dataclass
class BiReport:
    period: str
    start: datetime
    end: datetime
    current: Kpis
    previous: Kpis
    regions: dict[str, Kpis]
    previous_regions: dict[str, Kpis]
    experiments: list[dict] = field(default_factory=list)

    @property
    def label(self) -> str:
        if self.period == "weekly":
            y, w, _ = self.start.isocalendar()
            return f"{y}-W{w:02d}"
        return self.start.date().isoformat()

    def deltas(self) -> dict[str, float | None]:
        cur, prev = self.current.summary(), self.previous.summary()
        return {k: change(cur[k], prev[k]) for k in cur}

    def to_dict(self) -> dict:
        return {
            "period": self.period,
            "label": self.label,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "current": self.current.summary(),
            "previous": self.previous.summary(),
            "change": self.deltas(),
            "regions": {
                r: {**k.summary(), "revenue_change": change(
                    k.revenue_usd, self.previous_regions.get(r, Kpis()).revenue_usd)}
                for r, k in self.regions.items()
            },
            "experiments": self.experiments,
            "raw": {"current": asdict(self.current), "previous": asdict(self.previous)},
        }  # fmt: skip


def change(cur: float | None, prev: float | None) -> float | None:
    """Relative change; None when there is no baseline."""
    if cur is None or prev is None or prev == 0:
        return None
    return (cur - prev) / prev


def period_bounds(period: str, day: date | None = None) -> tuple[datetime, datetime, timedelta]:
    """[start, end) of the reported period plus its length. Daily: the given day (default
    yesterday, UTC). Weekly: the ISO week (Mon-Sun) containing the given day (default: last
    complete week)."""
    today = datetime.now(UTC).date()
    if period == "daily":
        d = day or today - timedelta(days=1)
        start = datetime(d.year, d.month, d.day, tzinfo=UTC)
        return start, start + timedelta(days=1), timedelta(days=1)
    if period == "weekly":
        d = day or today - timedelta(days=7)
        monday = d - timedelta(days=d.weekday())
        start = datetime(monday.year, monday.month, monday.day, tzinfo=UTC)
        return start, start + timedelta(days=7), timedelta(days=7)
    raise ValueError(f"unknown period {period!r}")


def query_kpis(client, start: datetime, end: datetime, by_region: bool = False):
    sql = KPI_SQL.format(
        group="region_id," if by_region else "",
        group_by="GROUP BY region_id ORDER BY region_id" if by_region else "",
    )
    params = {"start": start.replace(tzinfo=None), "end": end.replace(tzinfo=None)}
    rows = client.query(sql, parameters=params).result_rows
    if by_region:
        return {r[0]: Kpis.from_row(r[1:]) for r in rows}
    return Kpis.from_row(rows[0]) if rows else Kpis()


def experiment_arms(prom, start: datetime, end: datetime) -> list[dict]:
    """Per-arm exposures / conversions / revenue over the window from the Prometheus counters."""
    window = f"{int((end - start).total_seconds())}s"
    at = end.timestamp()
    events = prom.query(
        f"sum by (experiment, variant, event) (increase(experiment_events_total[{window}]))", at
    )
    revenue = prom.query(
        f"sum by (experiment, variant) (increase(experiment_revenue_total[{window}]))", at
    )
    arms: dict[tuple[str, str], dict] = {}
    for s in events:
        m = s["metric"]
        arm = arms.setdefault((m.get("experiment", ""), m.get("variant", "")), {})
        arm[m.get("event", "")] = s["value"]
    for s in revenue:
        m = s["metric"]
        arms.setdefault((m.get("experiment", ""), m.get("variant", "")), {})["revenue"] = s["value"]
    out = []
    for (exp, variant), v in sorted(arms.items()):
        exposures = v.get("exposure", 0.0)
        out.append({
            "experiment": exp,
            "variant": variant,
            "exposures": round(exposures),
            "conversions": round(v.get("conversion", 0.0)),
            "conversion_rate": v.get("conversion", 0.0) / exposures if exposures else None,
            "revenue": round(v.get("revenue", 0.0), 2),
            "revenue_per_exposure": v.get("revenue", 0.0) / exposures if exposures else None,
        })  # fmt: skip
    return out


def collect(client, period: str, day: date | None = None, prom=None) -> BiReport:
    start, end, length = period_bounds(period, day)
    prev_start, prev_end = start - length, start
    return BiReport(
        period=period,
        start=start,
        end=end,
        current=query_kpis(client, start, end),
        previous=query_kpis(client, prev_start, prev_end),
        regions=query_kpis(client, start, end, by_region=True),
        previous_regions=query_kpis(client, prev_start, prev_end, by_region=True),
        experiments=experiment_arms(prom, start, end) if prom is not None else [],
    )


# ---------------------------------------------------------------------------------- rendering
def _money(v: float | None) -> str:
    return "—" if v is None else f"${v:,.2f}"


def _pct(v: float | None, digits: int = 1) -> str:
    return "—" if v is None else f"{v * 100:.{digits}f}%"


def _delta(v: float | None) -> str:
    if v is None:
        return "—"
    arrow = "▲" if v > 0 else "▼" if v < 0 else "■"
    return f"{arrow} {v * 100:+.1f}%"


def _num(v: float | None, digits: int = 0) -> str:
    return "—" if v is None else f"{v:,.{digits}f}"


def render_markdown(r: BiReport) -> str:
    cur, d = r.current, r.deltas()
    vs = "day before" if r.period == "daily" else "previous week"
    lines = [
        f"# {'Daily' if r.period == 'daily' else 'Weekly'} business report — {r.label}",
        "",
        f"Window {r.start:%Y-%m-%d %H:%M} → {r.end:%Y-%m-%d %H:%M} UTC; change is vs the {vs}.",
        "",
        "| KPI | Value | Change |",
        "|---|---:|---:|",
        f"| Revenue (USD) | {_money(cur.revenue_usd)} | {_delta(d['revenue_usd'])} |",
        f"| Bookings | {_num(cur.bookings)} | {_delta(d['bookings'])} |",
        f"| Conversion (bookings / searches) | {_pct(cur.conversion, 2)} | {_delta(d['conversion'])} |",
        f"| Average quoted price (USD) | {_money(cur.avg_price_usd)} | {_delta(d['avg_price_usd'])} |",
        f"| Revenue per booking (USD) | {_money(cur.revenue_per_booking)} | {_delta(d['revenue_per_booking'])} |",
        f"| Average surge multiplier | {_num(cur.avg_multiplier, 2)} | {_delta(d['avg_multiplier'])} |",
        f"| Surge minutes (≥ 1.5×, summed over regions) | {_num(cur.surge_minutes)} | {_delta(d['surge_minutes'])} |",
        f"| Degraded-price share | {_pct(cur.degraded_share, 2)} | {_delta(d['degraded_share'])} |",
        "",
        "## Regions",
        "",
        "| Region | Revenue (USD) | Change | Bookings | Conversion | Avg price | Surge min | Max × |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]  # fmt: skip
    for region, k in sorted(r.regions.items(), key=lambda kv: -kv[1].revenue_usd):
        prev = r.previous_regions.get(region, Kpis())
        lines.append(
            f"| {region} | {_money(k.revenue_usd)} | {_delta(change(k.revenue_usd, prev.revenue_usd))} "
            f"| {_num(k.bookings)} | {_pct(k.conversion, 2)} | {_money(k.avg_price_usd)} "
            f"| {_num(k.surge_minutes)} | {_num(k.max_multiplier, 2)} |"
        )
    if not r.regions:
        lines.append("| _no data in this window_ | | | | | | | |")
    if r.experiments:
        lines += [
            "",
            "## Experiments (arms over the window)",
            "",
            "| Experiment | Arm | Exposures | Conversion | Revenue / exposure |",
            "|---|---|---:|---:|---:|",
        ]
        for a in r.experiments:
            lines.append(
                f"| {a['experiment']} | {a['variant']} | {_num(a['exposures'])} "
                f"| {_pct(a['conversion_rate'], 2)} | {_money(a['revenue_per_exposure'])} |"
            )
        lines += ["", "_Significance and ship/stop decisions: `GET /v1/experiments/{id}/report`._"]
    return "\n".join(lines) + "\n"


def _client():
    import clickhouse_connect

    from src.common.config import get_settings

    s = get_settings()
    return clickhouse_connect.get_client(
        host=s.clickhouse_host, port=s.clickhouse_port, username=s.clickhouse_user,
        password=s.clickhouse_password, database=s.clickhouse_database,
    )  # fmt: skip


def main(argv: list[str] | None = None, client=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--period", choices=["daily", "weekly"], default="daily")
    ap.add_argument("--date", type=date.fromisoformat, default=None,
                    help="a day inside the period to report (default: the last complete one)")  # fmt: skip
    ap.add_argument("--prometheus", default=None, help="add experiment arms from Prometheus")
    ap.add_argument("--out", type=Path, default=Path("reports/bi"))
    ap.add_argument("--webhook-url", default=None, help="Slack/Teams incoming webhook (optional)")
    args = ap.parse_args(argv)

    prom = None
    if args.prometheus:
        from src.ops.prometheus import Prometheus

        prom = Prometheus(args.prometheus)
    report = collect(client or _client(), args.period, args.date, prom)
    md = render_markdown(report)
    write_report(args.out, f"bi-{args.period}-{report.label}", md, report.to_dict())
    print(md)
    if args.webhook_url and not post_webhook(args.webhook_url, md):
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
