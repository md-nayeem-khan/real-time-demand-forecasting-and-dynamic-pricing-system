"""Human-readable justification for a price (issue #14, FR-7).

Built only from fields recorded on the decision, so the same text can be regenerated later from
the ClickHouse audit row: an explanation never depends on state that has since changed.
"""

from __future__ import annotations

from src.forecast.store import ExplainSummary
from src.pricing.models import PriceDecision

FACTOR_TEXT = {
    "demand": ("demand above normal", "demand below normal"),
    "supply": ("few drivers available for the expected demand", "plenty of drivers available"),
    "time": ("peak hour", "quiet hour"),
    "event": ("a nearby event", "no nearby events"),
    "weather": ("extreme weather", "mild weather"),
}
CONSTRAINT_TEXT = {
    "rate_limit_up": "price rises are limited to +0.3x per minute",
    "rate_limit_down": "price drops are limited to -0.2x per minute",
    "hysteresis": "changes under 0.05x are ignored to keep the price stable",
    "elasticity_floor": "capped so expected conversion stays above the configured floor",
    "min_multiplier": "raised to the rule's minimum multiplier",
    "max_multiplier": "capped at the rule's maximum multiplier",
    "regulatory_cap": "capped by the regulatory surge limit for this area",
    "neighbor_parity": "capped to stay close to neighbouring areas",
    "override_freeze": "surge frozen by an operator override",
    "override_pin": "multiplier pinned by an operator override",
    "min_price": "raised to the minimum fare",
    "max_price": "capped at the maximum fare",
    "static_base_price": "no demand forecast available: base price",
}
TIER_TEXT = {
    "fresh_forecast": "the live demand forecast",
    "last_known_good": "the most recent forecast (live one unavailable, <= 10 minutes old)",
    "historical_average": "the historical average for this hour of the week (forecast unavailable)",
    "static_base_price": "no forecast (every forecast source unavailable)",
}


def shap_top(summary: ExplainSummary | None, n: int = 5) -> list[dict]:
    """Top-n forecast drivers by absolute effect, as plain dicts (feature, value, effect)."""
    if summary is None:
        return []
    rows = sorted(
        summary.contributions, key=lambda c: abs(c.get("relative_effect", 0.0)), reverse=True
    )
    return [
        {
            "feature": c["feature"],
            "value": c.get("value"),
            "effect": round(float(c.get("relative_effect", 0.0)), 4),
        }
        for c in rows[:n]
    ]


def _fmt_money(v: float, currency: str) -> str:
    return f"{currency} {v:,.2f}"


def explain(d: PriceDecision) -> str:
    parts = [
        f"Price {_fmt_money(d.price, d.currency)} = base {_fmt_money(d.base_price, d.currency)}"
        f" x {d.surge_multiplier:.2f} surge"
        + (" (rounded)" if abs(d.base_price * d.surge_multiplier - d.price) > 1e-9 else "")
        + "."
    ]
    if d.override_id:
        kind = "frozen" if "override_freeze" in d.constraints_applied else "pinned"
        parts.append(f"Surge {kind} by operator override {d.override_id}.")
    else:
        drivers = sorted(
            ((k, v) for k, v in d.contributions.items() if abs(v) >= 0.005),
            key=lambda kv: -abs(kv[1]),
        )
        if drivers:
            bits = []
            for k, v in drivers:
                up, down = FACTOR_TEXT.get(k, (k, k))
                bits.append(f"{up if v > 0 else down} ({v:+.2f}x)")
            parts.append("Drivers: " + "; ".join(bits) + ".")
        if d.demand_score is not None:
            parts.append(
                f"Expected demand is {d.demand_score:.2f}x normal for this time"
                f" (forecast confidence {d.confidence:.0%})."
            )
        if abs(d.raw_multiplier - d.surge_multiplier) >= 0.005:
            parts.append(f"The model suggested {d.raw_multiplier:.2f}x.")
    limits = [
        CONSTRAINT_TEXT.get(c, c) for c in d.constraints_applied if not c.startswith("override_")
    ]
    if limits:
        parts.append("Adjustments: " + "; ".join(limits) + ".")
    parts.append(f"Based on {TIER_TEXT.get(d.forecast_tier, d.forecast_tier)}.")
    if d.experiment_id:
        parts.append(f"Experiment {d.experiment_id}, arm {d.variant}.")
    if d.shap:
        top = ", ".join(f"{s['feature']} ({s['effect']:+.0%})" for s in d.shap[:3])
        parts.append(f"Top forecast drivers: {top}.")
    return " ".join(parts)
