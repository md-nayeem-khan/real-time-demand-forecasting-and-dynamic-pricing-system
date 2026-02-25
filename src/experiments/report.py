"""Automated experiment report (issue #15): every treatment arm vs control, on the primary metric
and the guardrails, with a plain recommendation.

Decision rule (conservative on purpose -- prices are customer-facing):
* any arm under ``min_samples_per_variant`` exposures, or under the computed required sample
  size for the primary metric  -> ``insufficient_data`` (keep running)
* a guardrail significantly WORSE in an arm                     -> ``stop_<arm>`` (harm)
* primary significantly better, no guardrail harmed             -> ``ship_<arm>`` (best such arm)
* otherwise                                                      -> ``no_significant_difference``
Several treatment arms share alpha (Bonferroni).
"""

from __future__ import annotations

import time

from src.experiments.events import ArmTotals
from src.experiments.models import CONTROL, Experiment
from src.experiments.stats import TestResult, sample_size_proportion, two_proportion, welch

METRIC_LABEL = {
    "conversion_rate": "Conversion rate (bookings / exposures)",
    "click_through_rate": "Click-through rate (clicks / impressions)",
    "revenue_per_exposure": "Revenue per exposure",
}


def _rate(t: ArmTotals, metric: str) -> tuple[int, int]:
    if metric == "conversion_rate":
        return t.conversions, t.exposures
    if metric == "click_through_rate":
        return t.clicks, t.impressions
    raise ValueError(metric)


def compare(metric: str, c: ArmTotals, t: ArmTotals, alpha: float) -> TestResult | None:
    try:
        if metric == "revenue_per_exposure":
            return welch(
                c.exposures,
                c.revenue_sum,
                c.revenue_sq,
                t.exposures,
                t.revenue_sum,
                t.revenue_sq,
                alpha,
            )
        xc, nc = _rate(c, metric)
        xt, nt = _rate(t, metric)
        return two_proportion(xc, nc, xt, nt, alpha)
    except ValueError:
        return None  # not enough data for this metric yet


def build_report(exp: Experiment, totals: dict[str, ArmTotals], now: float | None = None) -> dict:
    m = exp.metrics
    treatments = [v.name for v in exp.variants if v.name != CONTROL]
    alpha = m.alpha / max(1, len(treatments))
    control = totals.get(CONTROL, ArmTotals())
    base_rate = None
    if m.primary != "revenue_per_exposure":
        x, n = _rate(control, m.primary)
        base_rate = x / n if n else None
    required = (
        max(m.min_samples_per_variant, sample_size_proportion(base_rate, m.mde, alpha, m.power))
        if base_rate
        else m.min_samples_per_variant
    )
    arms = {
        name: {
            "exposures": t.exposures,
            "impressions": t.impressions,
            "clicks": t.clicks,
            "conversions": t.conversions,
            "revenue": round(t.revenue_sum, 2),
            "conversion_rate": round(t.conversions / t.exposures, 6) if t.exposures else None,
            "click_through_rate": round(t.clicks / t.impressions, 6) if t.impressions else None,
            "revenue_per_exposure": round(t.revenue_sum / t.exposures, 6) if t.exposures else None,
        }
        for name, t in totals.items()
    }
    comparisons: dict[str, dict] = {}
    winners, harmed = [], []
    enough = all(totals.get(v.name, ArmTotals()).exposures >= required for v in exp.variants)
    for arm in treatments:
        t = totals.get(arm, ArmTotals())
        primary = compare(m.primary, control, t, alpha)
        guards = {g: compare(g, control, t, alpha) for g in m.guardrails if g != m.primary}
        comparisons[arm] = {
            "primary": primary.to_dict() if primary else None,
            "guardrails": {g: r.to_dict() if r else None for g, r in guards.items()},
        }
        if not enough:
            continue
        if any(r is not None and r.significant and r.diff < 0 for r in guards.values()):
            harmed.append(arm)
        elif primary is not None and primary.significant and primary.diff > 0:
            winners.append((primary.diff, arm))
    if not enough:
        decision = "insufficient_data"
    elif harmed:
        decision = f"stop_{harmed[0]}"
    elif winners:
        decision = f"ship_{max(winners)[1]}"
    else:
        decision = "no_significant_difference"
    return {
        "experiment_id": exp.experiment_id,
        "name": exp.name,
        "status": exp.status,
        "hypothesis": exp.hypothesis,
        "generated_at": now if now is not None else time.time(),
        "primary_metric": m.primary,
        "guardrails": list(m.guardrails),
        "alpha": m.alpha,
        "alpha_per_comparison": alpha,
        "required_samples_per_variant": required,
        "arms": arms,
        "comparisons": comparisons,
        "decision": decision,
    }


def _pct(v: float | None) -> str:
    return "n/a" if v is None else f"{v:+.2%}"


def render_markdown(r: dict) -> str:
    lines = [
        f"# Experiment report: {r['name']} (`{r['experiment_id']}`)",
        "",
        f"**Decision: `{r['decision']}`** -- status {r['status']}; primary metric"
        f" {METRIC_LABEL[r['primary_metric']]}; alpha {r['alpha']} ({r['alpha_per_comparison']:.4f} per"
        f" comparison); required exposures per arm: {r['required_samples_per_variant']:,}.",
        "",
    ]
    if r["hypothesis"]:
        lines += [f"Hypothesis: {r['hypothesis']}", ""]
    lines += [
        "| Arm | Exposures | Conversions | Conv. rate | CTR | Revenue / exposure |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for name, a in r["arms"].items():
        cr = "n/a" if a["conversion_rate"] is None else f"{a['conversion_rate']:.2%}"
        ctr = "n/a" if a["click_through_rate"] is None else f"{a['click_through_rate']:.2%}"
        rpe = "n/a" if a["revenue_per_exposure"] is None else f"{a['revenue_per_exposure']:.2f}"
        lines.append(
            f"| {name} | {a['exposures']:,} | {a['conversions']:,} | {cr} | {ctr} | {rpe} |"
        )
    lines.append("")
    for arm, c in r["comparisons"].items():
        lines.append(f"## {arm} vs control")
        for label, res in [(r["primary_metric"], c["primary"]), *c["guardrails"].items()]:
            if res is None:
                lines.append(f"- {METRIC_LABEL[label]}: not enough data")
                continue
            lines.append(
                f"- {METRIC_LABEL[label]}: diff {res['diff']:+.4f} (lift {_pct(res['lift'])}),"
                f" CI [{res['ci_low']:+.4f}, {res['ci_high']:+.4f}], p = {res['p_value']:.4f}"
                f" -> {'significant' if res['significant'] else 'not significant'}"
            )
        lines.append("")
    return "\n".join(lines)
