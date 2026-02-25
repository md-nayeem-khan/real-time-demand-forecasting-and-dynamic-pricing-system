"""Surge algorithm (issues #13, #14): factors, curves, damping, constraints, overrides, rounding."""

from __future__ import annotations

import math
from datetime import date

import pytest

from src.pricing import algorithm as alg
from src.pricing.models import AlgorithmParams, Override, PricingRule

P = AlgorithmParams()


def rule(**kw) -> PricingRule:
    return PricingRule(**{"region_id": "r", "product_type": "p", "base_price": 10.0, **kw})


# ------------------------------------------------------------------------------------ factors
@pytest.mark.parametrize("curve", ["sigmoid", "linear", "exponential"])
def test_demand_factor_is_zero_at_normal_demand_monotone_and_bounded(curve):
    p = AlgorithmParams(curve=curve)
    assert alg.demand_factor(1.0, p) == pytest.approx(0.0)
    xs = [0.2, 0.6, 0.9, 1.0, 1.1, 1.5, 2.0, 4.0]
    ys = [alg.demand_factor(x, p) for x in xs]
    assert ys == sorted(ys)
    assert all(-1.0 <= y <= 1.0 for y in ys)


def test_demand_factor_curves_differ_in_shape():
    s, lin, ex = (
        alg.demand_factor(1.2, AlgorithmParams(curve=c))
        for c in ("sigmoid", "linear", "exponential")
    )
    assert lin == pytest.approx(0.6)  # k * 0.2
    assert ex == pytest.approx(math.expm1(0.6))  # grows fastest
    assert s < lin < ex


def test_missing_demand_score_is_neutral():
    assert alg.demand_factor(None, P) == 0.0
    assert alg.demand_factor(float("nan"), P) == 0.0


def test_supply_factor_scarcity_surplus_and_unknown():
    p = AlgorithmParams(supply_target_ratio=8.0)
    assert alg.supply_factor(80, 10, p) == pytest.approx(0.0)  # 8 per driver = balanced
    assert alg.supply_factor(160, 10, p) == pytest.approx(1.0)
    assert alg.supply_factor(1000, 1, p) == 1.0  # clipped
    assert alg.supply_factor(40, 10, p) == pytest.approx(-0.5)
    assert alg.supply_factor(80, None, p) is None
    assert alg.supply_factor(80, 0, p) == 1.0  # no drivers counts as 1, not a division by zero


def test_unknown_supply_never_surges():
    f, known = alg.factors(alg.SurgeInputs(1.0, 500.0, None, 12), P)
    assert not known and f["supply"] == 0.0


def test_time_event_weather_factors():
    assert (
        alg.time_factor(8, P) == 0.2
        and alg.time_factor(3, P) == -0.1
        and alg.time_factor(13, P) == 0.0
    )
    assert alg.event_factor(1.7) == 1.0 and alg.event_factor(None) == 0.0
    assert alg.weather_factor(24) == 0.0 and alg.weather_factor(31) == 0.0  # inside comfort band
    assert alg.weather_factor(40) == pytest.approx(0.8)
    assert alg.weather_factor(-20) == 1.0


def test_composite_is_one_plus_weighted_sum():
    f = {"demand": 0.5, "supply": 0.4, "time": 0.2, "event": 0.0, "weather": 0.0}
    raw, contrib = alg.composite(f, P.weights)
    assert raw == pytest.approx(1 + 0.8 * 0.5 + 0.5 * 0.4 + 0.2 * 0.2)
    assert sum(contrib.values()) == pytest.approx(raw - 1)


# ------------------------------------------------------------------------------------ damping
def test_cold_start_ramps_from_one():
    m, st, applied = alg.damp(2.5, None, 600.0, P)
    assert m == pytest.approx(1.3) and applied == ["rate_limit_up"]
    assert st.interval_start == 600.0 and st.previous == 1.0


def test_damping_steps_per_interval_and_is_stable_within_one():
    m1, s1, _ = alg.damp(2.5, None, 600.0, P)
    # same interval, different raw: still anchored to the same previous value
    m1b, s1b, _ = alg.damp(2.4, s1, 630.0, P)
    assert m1b == pytest.approx(1.3) and s1b.previous == 1.0
    m2, s2, _ = alg.damp(2.5, s1b, 660.0, P)
    assert m2 == pytest.approx(1.6)
    m3, _, applied = alg.damp(0.5, s2, 720.0, P)
    assert m3 == pytest.approx(1.4) and applied == ["rate_limit_down"]


def test_gap_of_several_intervals_allows_several_steps():
    _, s, _ = alg.damp(1.0, None, 0.0, P)
    m, _, _ = alg.damp(3.0, s, 180.0, P)  # 3 intervals later
    assert m == pytest.approx(1.9)


def test_hysteresis_ignores_tiny_moves():
    s = alg.SurgeState(0.0, 1.5, 1.4)
    m, _, applied = alg.damp(1.53, s, 60.0, P)
    assert m == 1.5 and applied == ["hysteresis"]


def test_clock_skew_trusts_stored_state():
    s = alg.SurgeState(1200.0, 1.7, 1.5)
    assert alg.damp(1.0, s, 1150.0, P)[0] == 1.7


# ------------------------------------------------------------------------------------ constraints
def test_rule_bounds_and_regulatory_cap():
    c = alg.constrain(4.0, rule(max_multiplier=3.0, regulatory_cap=1.5), P)
    assert c.multiplier == 1.5 and c.applied == ["max_multiplier", "regulatory_cap"]
    c = alg.constrain(0.5, rule(min_multiplier=0.9), P)
    assert c.multiplier == 0.9 and c.applied == ["min_multiplier"]


def test_elasticity_floor_caps_surge():
    p = AlgorithmParams(elasticity=0.6, min_conversion=0.6)
    cap = alg.elasticity_cap(p)
    assert cap == pytest.approx(0.6 ** (-1 / 0.6))
    assert cap ** (-0.6) == pytest.approx(0.6)  # conversion at the cap = the floor
    c = alg.constrain(2.9, rule(), p)
    assert c.multiplier == pytest.approx(cap) and "elasticity_floor" in c.applied


def test_neighbor_parity_never_breaks_the_floor():
    c = alg.constrain(2.5, rule(min_multiplier=1.0), P, neighbor_max=1.2)
    assert c.multiplier == pytest.approx(1.7) and c.applied == ["neighbor_parity"]
    c = alg.constrain(1.2, rule(min_multiplier=1.0), P, neighbor_max=0.4)
    assert c.multiplier == 1.0  # parity cap is max(1, neighbour + gap)


def _ov(kind="pin", m=2.5, scope="region"):
    return Override(
        "o1",
        scope,
        kind,
        "test",
        "alice",
        1e12,
        region_id="r",
        multiplier=m if kind == "pin" else None,
    )


def test_override_wins_but_regulatory_cap_still_applies():
    out = alg.apply_override(1.3, rule(regulatory_cap=2.0), _ov("pin", 2.5))
    assert out.multiplier == 2.0 and out.applied == ["override_pin", "regulatory_cap"]
    out = alg.apply_override(2.2, rule(), _ov("freeze"))
    assert out.multiplier == 1.0 and out.applied == ["override_freeze"]
    assert alg.apply_override(1.3, rule(), None).multiplier == 1.3


def test_rounding_and_absolute_price_bounds():
    assert alg.round_to(10.125, 0.25) == 10.25  # half-up, Decimal: no float surprises
    assert alg.round_to(1.005, 0.01) == 1.01
    price, applied = alg.final_price(10.0, 1.37, rule())
    assert price == 13.75 and applied == []
    price, applied = alg.final_price(10.0, 1.0, rule(min_price=12.0))
    assert price == 12.0 and applied == ["min_price"]
    price, applied = alg.final_price(10.0, 3.0, rule(max_price=25.0))
    assert price == 25.0 and applied == ["max_price"]


# ------------------------------------------------------------------------------------ models
def test_params_reject_unknown_keys_and_merge_weights():
    with pytest.raises(ValueError, match="unknown"):
        AlgorithmParams.from_dict({"max_multiplier": 9})  # bounds live on the rule, not params
    p = P.merged({"weights": {"demand": 1.0}, "k": 4})
    assert p.weights["demand"] == 1.0 and p.weights["supply"] == 0.5 and p.k == 4


def test_rule_validation_and_effective_max():
    with pytest.raises(ValueError):
        rule(min_multiplier=2.0, max_multiplier=1.5)
    with pytest.raises(ValueError):
        rule(regulatory_cap=0.9)
    assert rule(max_multiplier=3.0, regulatory_cap=1.5).effective_max == 1.5
    r = rule(effective_date=date(2026, 1, 1), expires_date=date(2026, 2, 1))
    assert r.active_on(date(2026, 1, 15)) and not r.active_on(date(2026, 2, 1))
    assert PricingRule.from_dict(r.to_dict()) == r


def test_override_validation():
    with pytest.raises(ValueError):
        Override("x", "global", "freeze", "r", "a", 1.0, region_id="r")
    with pytest.raises(ValueError):
        Override("x", "region", "pin", "r", "a", 1.0, region_id="r")  # pin without multiplier
    ov = Override(
        "x",
        "region_product",
        "pin",
        "r",
        "a",
        1e12,
        region_id="r",
        product_type="p",
        multiplier=1.2,
    )
    assert ov.specificity == 2 and ov.matches("r", "p") and not ov.matches("r", "q")
    assert ov.live(0.0) and not ov.live(2e12)
