"""Issue #30: the pricing simulator and bandit policies behave as the research doc claims."""

from __future__ import annotations

import numpy as np
import pytest

from research.rl_pricing.agents import (
    Guardrail,
    LinUCB,
    Oracle,
    RuleBased,
    ThompsonSampling,
    bucket,
    snap,
)
from research.rl_pricing.env import ARMS, Context, MarketSimulator
from research.rl_pricing.simulate import compare, markdown, run_policy


def _ctx(**kw) -> Context:
    base = dict(region=0, hour=18.0, rain=False, event=0.0, demand_score=1.2, supply_ratio=1.0)
    return Context(**{**base, **kw})


def test_simulator_is_reproducible_per_seed():
    a, b = MarketSimulator(seed=3), MarketSimulator(seed=3)
    for _ in range(50):
        ca, cb = a.next_context(), b.next_context()
        assert ca == cb
        assert a.step(ca, 1.3) == b.step(cb, 1.3)


def test_higher_price_loses_riders_but_pulls_drivers():
    sim = MarketSimulator(seed=0)
    ctx = _ctx(supply_ratio=2.0, demand_score=1.6)
    # expected reward is a smooth function of m with an interior optimum when supply is short
    rewards = [sim.expected_reward(ctx, m) for m in ARMS]
    best = ARMS[int(np.argmax(rewards))]
    assert 1.0 < best < 2.0
    with pytest.raises(ValueError):
        sim.step(ctx, 2.5)


def test_rain_and_events_lower_the_hidden_elasticity_and_drift_applies():
    sim = MarketSimulator(drift_at=0)
    calm, rain, event = _ctx(), _ctx(rain=True), _ctx(event=0.8)
    assert sim.elasticity(rain) < sim.elasticity(calm)
    assert sim.elasticity(event) < sim.elasticity(calm)
    assert MarketSimulator().elasticity(calm) > sim.elasticity(calm)  # drift: -30 %


def test_rule_based_uses_the_production_curve_and_stays_in_bounds():
    rb = RuleBased()
    assert rb.act(_ctx(demand_score=0.4, supply_ratio=0.3, hour=3)) == 1.0
    assert rb.act(_ctx(demand_score=2.0, supply_ratio=2.5, event=0.8)) == 2.0
    assert snap(1.234) == 1.2


def test_thompson_learns_the_best_arm_in_a_stationary_bucket():
    ts = ThompsonSampling(seed=1, discount=1.0)
    ctx = _ctx()
    truth = {a: -abs(a - 1.4) for a in ARMS}  # best arm 1.4
    rng = np.random.default_rng(0)
    for _ in range(1500):
        m = ts.act(ctx)
        ts.update(ctx, m, truth[m] + rng.normal(0, 0.1))
    picks = [ts.act(ctx) for _ in range(200)]
    assert max(set(picks), key=picks.count) == 1.4


def test_linucb_generalises_with_features():
    lin = LinUCB(n_regions=3, alpha=0.1)
    rng = np.random.default_rng(0)
    for _ in range(2000):
        ctx = _ctx(supply_ratio=float(rng.uniform(0.3, 2.5)))
        for m in (1.0, 1.5):  # reward prefers surge only under scarcity
            r = (m - 1.0) * (ctx.supply_ratio - 1.0)
            lin.update(ctx, m, r + rng.normal(0, 0.05))
    assert lin.act(_ctx(supply_ratio=2.4), allowed=(1.0, 1.5)) == 1.5
    assert lin.act(_ctx(supply_ratio=0.4), allowed=(1.0, 1.5)) == 1.0


def test_guardrail_respects_band_cap_and_step_limit():
    class Greedy(RuleBased):
        name = "greedy_max"

        def act(self, ctx, allowed=ARMS):
            return max(allowed)

    g = Guardrail(Greedy(), band=0.3, regulatory_cap={2: 1.5}, max_step=0.3)
    sim = MarketSimulator(seed=4)
    last: dict[int, float] = {}
    for _ in range(600):
        ctx = sim.next_context()
        m = g.act(ctx)
        if ctx.region == 2:
            assert m <= 1.5
        if ctx.region in last:
            assert abs(m - last[ctx.region]) <= 0.3 + 1e-9
        last[ctx.region] = m
        sim.step(ctx, m)
    assert g.name == "greedy_max+guardrail"


def test_oracle_has_zero_regret():
    r = run_policy(lambda sim: Oracle(sim), days=1, seed=0, drift_frac=None)
    assert r["regret_per_step"] == pytest.approx(0.0)
    assert 0 < r["conversion"] <= 1


def test_compare_report_shape():
    rep = compare(days=1, seeds=[0], drift_frac=0.5)
    assert set(rep["policies"]) >= {"rule_based", "thompson+guardrail", "oracle"}
    assert rep["policies"]["oracle"]["regret_per_step"]["mean"] == 0.0
    assert "| rule_based |" in markdown(rep)
    assert bucket(_ctx(rain=True))[2] == 1
