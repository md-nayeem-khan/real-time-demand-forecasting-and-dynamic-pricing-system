"""Pricing policies for the issue #30 simulator.

* RuleBased         the production surge formula (src/pricing/algorithm.py: demand + supply
                    factors through the same sigmoid / clip / weights), snapped to an arm. No
                    learning: the reference every learner must beat.
* EpsilonGreedy     tabular per context bucket; the textbook baseline
* ThompsonSampling  Gaussian posterior per (bucket, arm); exploration is proportional to doubt
* LinUCB            disjoint linear UCB on the context features (generalises across buckets)
* Oracle            knows the hidden elasticities: the upper bound used to compute regret

``Guardrail`` wraps any learner with the safety envelope the production engine already
enforces: only arms within +-``band`` of the rule-based multiplier, under the regulatory cap,
and moving at most ``max_step`` per interval. Exploration is therefore never more than a nudge.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

from research.rl_pricing.env import ARMS, Context, MarketSimulator
from src.pricing.algorithm import composite, demand_factor, time_factor
from src.pricing.models import AlgorithmParams


def snap(m: float, arms: tuple[float, ...] = ARMS) -> float:
    return min(arms, key=lambda a: abs(a - m))


def bucket(ctx: Context) -> tuple[int, int, int]:
    """Coarse context for the tabular learners: region x supply pressure x (rain or event)."""
    pressure = int(np.digitize(ctx.supply_ratio, [0.6, 0.9, 1.2, 1.6]))
    return ctx.region, pressure, int(ctx.rain or ctx.event > 0)


class Policy:
    name = "policy"

    def act(self, ctx: Context, allowed: tuple[float, ...] = ARMS) -> float:
        raise NotImplementedError

    def update(self, ctx: Context, m: float, reward: float) -> None:  # noqa: B027 - optional
        pass


class RuleBased(Policy):
    name = "rule_based"

    def __init__(self, params: AlgorithmParams | None = None):
        # same curve and weights as production; supply measured as riders per driver-trip
        self.params = params or AlgorithmParams(supply_target_ratio=1.0)

    def multiplier(self, ctx: Context) -> float:
        p = self.params
        f = {
            "demand": demand_factor(ctx.demand_score, p),
            "supply": max(-1.0, min(1.0, ctx.supply_ratio / p.supply_target_ratio - 1.0)),
            "time": time_factor(int(ctx.hour), p),
            "event": ctx.event,
        }
        raw, _ = composite(f, p.weights)
        return max(ARMS[0], min(ARMS[-1], raw))

    def act(self, ctx: Context, allowed: tuple[float, ...] = ARMS) -> float:
        return snap(self.multiplier(ctx), allowed)


class EpsilonGreedy(Policy):
    name = "epsilon_greedy"

    def __init__(self, epsilon: float = 0.1, seed: int = 0):
        self.epsilon = epsilon
        self.rng = np.random.default_rng(seed)
        self.n: dict = {}
        self.mean: dict = {}

    def act(self, ctx: Context, allowed: tuple[float, ...] = ARMS) -> float:
        if self.rng.random() < self.epsilon:
            return float(self.rng.choice(allowed))
        b = bucket(ctx)
        return max(allowed, key=lambda a: self.mean.get((b, a), math.inf))  # untried first

    def update(self, ctx: Context, m: float, reward: float) -> None:
        k = (bucket(ctx), m)
        self.n[k] = self.n.get(k, 0) + 1
        self.mean[k] = self.mean.get(k, 0.0) + (reward - self.mean.get(k, 0.0)) / self.n[k]


class ThompsonSampling(Policy):
    """Normal-Normal model with a known-ish noise scale and an optimistic-neutral prior. A
    ``discount`` < 1 forgets old evidence so the policy follows a drifting market."""

    name = "thompson"

    def __init__(
        self, noise: float = 0.15, prior_var: float = 1.0, discount: float = 0.999, seed=0
    ):
        self.noise2, self.prior_var, self.discount = noise**2, prior_var, discount
        self.rng = np.random.default_rng(seed)
        self.n: dict = {}
        self.s: dict = {}

    def _posterior(self, k) -> tuple[float, float]:
        n, s = self.n.get(k, 0.0), self.s.get(k, 0.0)
        prec = 1 / self.prior_var + n / self.noise2
        return (s / self.noise2) / prec, 1 / prec

    def act(self, ctx: Context, allowed: tuple[float, ...] = ARMS) -> float:
        b = bucket(ctx)
        draws = []
        for a in allowed:
            mu, var = self._posterior((b, a))
            draws.append(self.rng.normal(mu, math.sqrt(var)))
        return allowed[int(np.argmax(draws))]

    def update(self, ctx: Context, m: float, reward: float) -> None:
        b = bucket(ctx)
        if self.discount < 1:
            for k in [k for k in self.n if k[0] == b]:
                self.n[k] *= self.discount
                self.s[k] *= self.discount
        k = (b, m)
        self.n[k] = self.n.get(k, 0.0) + 1
        self.s[k] = self.s.get(k, 0.0) + reward


class LinUCB(Policy):
    """Disjoint LinUCB (Li et al. 2010) per arm, with arm-specific ridge regressions on
    ``Context.features()`` plus a region one-hot."""

    name = "linucb"

    def __init__(self, n_regions: int, alpha: float = 0.5, ridge: float = 1.0):
        self.alpha, self.n_regions = alpha, n_regions
        d = 7 + n_regions
        self.A = {a: np.eye(d) * ridge for a in ARMS}
        self.b = {a: np.zeros(d) for a in ARMS}

    def _x(self, ctx: Context) -> np.ndarray:
        onehot = np.zeros(self.n_regions)
        onehot[ctx.region] = 1.0
        return np.concatenate([ctx.features(), onehot])

    def act(self, ctx: Context, allowed: tuple[float, ...] = ARMS) -> float:
        x = self._x(ctx)
        best, best_ucb = allowed[0], -math.inf
        for a in allowed:
            inv = np.linalg.inv(self.A[a])
            theta = inv @ self.b[a]
            ucb = float(theta @ x + self.alpha * math.sqrt(x @ inv @ x))
            if ucb > best_ucb:
                best, best_ucb = a, ucb
        return best

    def update(self, ctx: Context, m: float, reward: float) -> None:
        x = self._x(ctx)
        self.A[m] += np.outer(x, x)
        self.b[m] += reward * x


class Oracle(Policy):
    name = "oracle"

    def __init__(self, sim: MarketSimulator):
        self.sim = sim

    def act(self, ctx: Context, allowed: tuple[float, ...] = ARMS) -> float:
        return max(allowed, key=lambda a: self.sim.expected_reward(ctx, a))


@dataclass
class Guardrail:
    """Safety envelope around a learner (what would ship first, as an experiment arm)."""

    learner: Policy
    reference: RuleBased = field(default_factory=RuleBased)
    band: float = 0.3  # never further than this from the rule-based multiplier
    regulatory_cap: dict[int, float] = field(default_factory=dict)  # region -> cap
    max_step: float = 0.3  # per interval, same as the engine's damping (max_step_up)
    _last: dict[int, float] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return f"{self.learner.name}+guardrail"

    def allowed(self, ctx: Context) -> tuple[float, ...]:
        ref = self.reference.multiplier(ctx)
        cap = self.regulatory_cap.get(ctx.region, ARMS[-1])
        last = self._last.get(ctx.region)
        out = tuple(
            a
            for a in ARMS
            if abs(a - ref) <= self.band + 1e-9
            and a <= cap + 1e-9
            and (last is None or abs(a - last) <= self.max_step + 1e-9)
        )
        if out:
            return out
        # band and step limit do not overlap (the reference moved more than max_step): the cap is
        # law, the step limit protects riders from jumps, so walk toward the reference
        reachable = [
            a
            for a in ARMS
            if a <= cap + 1e-9 and (last is None or abs(a - last) <= self.max_step + 1e-9)
        ]
        target = min(ref, cap)
        return (min(reachable, key=lambda a: abs(a - target)) if reachable else snap(target),)

    def act(self, ctx: Context, allowed: tuple[float, ...] = ARMS) -> float:
        envelope = tuple(a for a in self.allowed(ctx) if a in allowed) or self.allowed(ctx)
        m = self.learner.act(ctx, envelope)
        self._last[ctx.region] = m
        return m

    def update(self, ctx: Context, m: float, reward: float) -> None:
        self.learner.update(ctx, m, reward)
