"""Surge pricing algorithm (issues #13, #14; architecture/data-flow.md "Pricing Algorithm").

Pure functions, no I/O: the engine gathers inputs, this module decides. Steps:

1. factors, each signed and 0 at "normal" conditions, so the weights are comparable:
   * demand  -- curve of the demand score (forecast / normal demand): sigmoid (default),
               linear, or exponential (grows faster the further demand is from normal)
   * supply  -- clip(forecast demand per available driver / target ratio - 1, -1, 1):
               scarcity > 0, surplus < 0. Missing supply data => 0 (never surge on a guess)
   * time    -- small per-local-hour adjustment (peaks +0.2, overnight -0.1)
   * event   -- nearby event score in [0, 1]
   * weather -- extreme temperatures in [0, 1]
2. raw = 1 + sum(weight_i * factor_i)
3. damping + hysteresis (FR-4 rate limit): per interval (60 s) the multiplier may move at most
   +0.3 / -0.2 from the previous interval's value, and moves under 0.05 are ignored -- prices
   never flip-flop and never jump. A cold start begins from 1.0, so surge always ramps.
4. constraints, in order, each recorded by name when it changed the multiplier:
   elasticity conversion floor, rule min/max, regulatory cap, neighbour parity.
5. final price = round(base x multiplier, increment), then absolute min/max price bounds.

Fairness (issue #14): the user's identity is NOT an input. Two people asking in the same context
get the same price; the only exception is an explicitly configured experiment arm, and the
constraints above still bound every arm.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

from src.pricing.models import AlgorithmParams, Override, PricingRule

COMFORT_TEMP_C = 24.0
TEMP_TOLERANCE_C = 8.0  # +-8 C around comfort is "normal" weather
NEIGHBOR_PARITY_GAP = 0.5  # max multiplier gap above the hottest neighbour


def _clip(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


# ------------------------------------------------------------------------------------ factors
def demand_factor(score: float | None, p: AlgorithmParams) -> float:
    if score is None or not math.isfinite(score):
        return 0.0
    x = score - p.d0
    if p.curve == "linear":
        return _clip(p.k * x, -1.0, 1.0)
    if p.curve == "exponential":
        return _clip(math.expm1(p.k * x), -1.0, 1.0)
    return 2.0 / (1.0 + math.exp(-p.k * x)) - 1.0  # sigmoid in [-1, 1], 0 at d0


def supply_factor(
    forecast_demand: float | None, available: float | None, p: AlgorithmParams
) -> float | None:
    """None when supply is unknown (the caller records the degradation and uses 0)."""
    if forecast_demand is None or available is None or not math.isfinite(available):
        return None
    ratio = forecast_demand / max(float(available), 1.0)
    return _clip(ratio / p.supply_target_ratio - 1.0, -1.0, 1.0)


def time_factor(local_hour: int, p: AlgorithmParams) -> float:
    return _clip(p.time_adjustments.get(int(local_hour) % 24, 0.0), -1.0, 1.0)


def event_factor(score: float | None) -> float:
    return 0.0 if score is None or not math.isfinite(score) else _clip(float(score), 0.0, 1.0)


def weather_factor(temp_c: float | None) -> float:
    if temp_c is None or not math.isfinite(temp_c):
        return 0.0
    return _clip((abs(temp_c - COMFORT_TEMP_C) - TEMP_TOLERANCE_C) / 10.0, 0.0, 1.0)


@dataclass(frozen=True)
class SurgeInputs:
    demand_score: float | None
    forecast_demand: float | None
    available_drivers: float | None
    local_hour: int
    event_score: float | None = None
    weather_temp: float | None = None


def factors(inp: SurgeInputs, p: AlgorithmParams) -> tuple[dict[str, float], bool]:
    """Returns (factors, supply_known)."""
    s = supply_factor(inp.forecast_demand, inp.available_drivers, p)
    return {
        "demand": demand_factor(inp.demand_score, p),
        "supply": 0.0 if s is None else s,
        "time": time_factor(inp.local_hour, p),
        "event": event_factor(inp.event_score),
        "weather": weather_factor(inp.weather_temp),
    }, s is not None


def composite(f: dict[str, float], weights: dict[str, float]) -> tuple[float, dict[str, float]]:
    contributions = {k: weights.get(k, 0.0) * v for k, v in f.items()}
    return 1.0 + sum(contributions.values()), contributions


# ------------------------------------------------------------------------------------ damping
@dataclass(frozen=True)
class SurgeState:
    interval_start: float  # epoch seconds, aligned to params.interval_seconds
    multiplier: float  # value decided for that interval
    previous: float  # value of the interval before it (the damping anchor inside an interval)

    def to_dict(self) -> dict:
        return {"i": self.interval_start, "m": self.multiplier, "p": self.previous}

    @classmethod
    def from_dict(cls, d: dict) -> SurgeState:
        return cls(float(d["i"]), float(d["m"]), float(d["p"]))


def damp(
    raw: float, state: SurgeState | None, now: float, p: AlgorithmParams
) -> tuple[float, SurgeState, list[str]]:
    """Bound the change vs the previous interval. Within one interval every call is anchored to
    the SAME previous value, so concurrent requests (and pods) agree."""
    interval = math.floor(now / p.interval_seconds) * p.interval_seconds
    if state is None:
        anchor, steps = 1.0, 1
    elif state.interval_start == interval:
        anchor, steps = state.previous, 1
    elif state.interval_start > interval:  # clock skew between pods: trust the stored state
        return state.multiplier, state, []
    else:
        anchor = state.multiplier
        steps = max(1, int(round((interval - state.interval_start) / p.interval_seconds)))
    lo, hi = anchor - p.max_step_down * steps, anchor + p.max_step_up * steps
    applied = []
    m = _clip(raw, lo, hi)
    if m != raw:
        applied.append("rate_limit_up" if raw > hi else "rate_limit_down")
    if abs(m - anchor) < p.hysteresis and m != anchor:
        m = anchor
        applied.append("hysteresis")
    return m, SurgeState(interval, m, anchor), applied


# ------------------------------------------------------------------------------------ constraints
def elasticity_cap(p: AlgorithmParams) -> float | None:
    """Highest multiplier whose expected relative conversion m^-e stays >= min_conversion.
    E.g. elasticity 0.6, floor 0.6 => cap 2.34x: beyond it we would lose > 40% of bookings."""
    if p.elasticity is None or p.min_conversion is None:
        return None
    return p.min_conversion ** (-1.0 / p.elasticity)


@dataclass
class Constrained:
    multiplier: float
    applied: list[str] = field(default_factory=list)


def constrain(
    m: float,
    rule: PricingRule,
    p: AlgorithmParams,
    neighbor_max: float | None = None,
) -> Constrained:
    out = Constrained(m)

    def cap(name: str, value: float) -> None:
        if out.multiplier > value:
            out.multiplier = value
            out.applied.append(name)

    e = elasticity_cap(p)
    if e is not None:
        cap("elasticity_floor", e)
    if out.multiplier < rule.min_multiplier:
        out.multiplier = rule.min_multiplier
        out.applied.append("min_multiplier")
    cap("max_multiplier", rule.max_multiplier)
    if rule.regulatory_cap is not None:
        cap("regulatory_cap", rule.regulatory_cap)
    if neighbor_max is not None:
        cap("neighbor_parity", max(1.0, neighbor_max + NEIGHBOR_PARITY_GAP))
    out.multiplier = max(out.multiplier, rule.min_multiplier)  # parity never breaks the floor
    return out


def apply_override(m: float, rule: PricingRule, ov: Override | None) -> Constrained:
    """Override > rules > model. A pin is still held to the REGULATORY cap: that one is law."""
    if ov is None:
        return Constrained(m)
    target = ov.effective_multiplier()
    out = Constrained(target, [f"override_{ov.kind}"])
    if rule.regulatory_cap is not None and target > rule.regulatory_cap:
        out.multiplier = rule.regulatory_cap
        out.applied.append("regulatory_cap")
    return out


def round_to(value: float, increment: float) -> float:
    q = (Decimal(str(value)) / Decimal(str(increment))).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return float(q * Decimal(str(increment)))


def final_price(base: float, multiplier: float, rule: PricingRule) -> tuple[float, list[str]]:
    applied = []
    price = round_to(base * multiplier, rule.rounding_increment)
    if rule.min_price is not None and price < rule.min_price:
        price = rule.min_price
        applied.append("min_price")
    if rule.max_price is not None and price > rule.max_price:
        price = rule.max_price
        applied.append("max_price")
    return price, applied
