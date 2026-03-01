"""Marketplace simulator for safe exploration of pricing policies (issue #30).

One step = one region for one 15-minute pricing interval. The policy sees a context and picks a
surge multiplier; the simulator draws what happens:

    riders    N ~ Poisson(base x time-of-day x rain x event)          (as src/ml/data/synthetic)
    accept    each rider books with p = c0 x exp(-e x (m - 1))         e = hidden price elasticity
    drivers   S = S0 x (1 + eta x (m - 1))                           surge pulls drivers online
    trips     min(bookings, S x trips_per_driver)
    revenue   trips x base_fare x m

The rider elasticity ``e`` is HIDDEN from the policy, differs by region, is lower in rain and at
events (people pay more when they need a ride) and can drift mid-run (``drift_at``): that is
what a learning policy has to discover and the rule-based engine cannot.

Reward (``RewardWeights``) balances the issue's three goals, all per potential rider so regions
of different size are comparable:

    revenue        trips x m / riders                    (normalised revenue per rider)
    conversion     trips / riders                        (completed rides: marketplace health)
    satisfaction   - priced_out / riders                 (riders who saw a price and walked)
                   - unserved / riders                    (booked, but no driver came)
                   - surge_penalty x max(0, m - 1.5)^2    (very high multipliers hurt trust)

Pricing never affects the next context here (no driver repositioning between regions), so the
problem is a *contextual bandit*, not a full MDP: see docs/research/rl-pricing.md for why that is
the right first model and what would make a DQN worth it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

from src.ml.data.synthetic import demand_multiplier

ARMS: tuple[float, ...] = tuple(round(1.0 + 0.1 * i, 1) for i in range(11))  # 1.0 .. 2.0


@dataclass(frozen=True)
class RewardWeights:
    revenue: float = 1.0
    conversion: float = 0.5
    priced_out: float = 0.3
    unserved: float = 1.0
    surge_penalty: float = 0.5


@dataclass(frozen=True)
class RegionSpec:
    region_id: str
    riders_per_interval: float  # mean potential riders per 15 min at multiplier 1 of the day
    drivers: float  # drivers online at multiplier 1.0
    elasticity: float  # hidden: price sensitivity in normal conditions
    trips_per_driver: float = 1.6  # per 15 min


DEFAULT_REGIONS: tuple[RegionSpec, ...] = (
    RegionSpec("sg-central", 260, 115, elasticity=1.2),
    RegionSpec("kl-central", 200, 80, elasticity=1.6),
    RegionSpec("dhk-gulshan", 60, 26, elasticity=2.4),
)


@dataclass(frozen=True)
class Context:
    region: int
    hour: float
    rain: bool
    event: float  # 0..1
    demand_score: float  # expected riders / normal riders (what the forecaster provides)
    supply_ratio: float  # expected riders per driver-trip of capacity at m = 1.0

    def features(self) -> np.ndarray:
        """Feature vector for linear policies (no hidden quantities)."""
        h = 2 * math.pi * self.hour / 24
        return np.array(
            [
                1.0,
                self.demand_score,
                min(self.supply_ratio, 3.0),
                float(self.rain),
                self.event,
                math.sin(h),
                math.cos(h),
            ]
        )


@dataclass
class Outcome:
    riders: int
    bookings: int
    trips: int
    priced_out: int
    unserved: int
    revenue: float  # in base-fare units
    reward: float


@dataclass
class MarketSimulator:
    regions: tuple[RegionSpec, ...] = DEFAULT_REGIONS
    weights: RewardWeights = field(default_factory=RewardWeights)
    base_conversion: float = 0.85
    supply_elasticity: float = 0.6  # eta: +10 % multiplier -> +6 % drivers online
    drift_at: int | None = None  # step at which every elasticity drops 30 % (market shift)
    seed: int = 0

    def __post_init__(self) -> None:
        self.rng = np.random.default_rng(self.seed)
        self.t = 0
        self._rain = [False] * len(self.regions)
        self._event = [0] * len(self.regions)

    # -------------------------------------------------------------------- context process
    def next_context(self) -> Context:
        r = self.t % len(self.regions)
        hour = ((self.t // len(self.regions)) * 0.25) % 24
        # rain and events are persistent episodes (Markov), so a policy can learn their effect
        if self._rain[r]:
            self._rain[r] = self.rng.random() > 1 / 8  # ~2 h
        else:
            self._rain[r] = self.rng.random() < 0.01
        if self._event[r]:
            self._event[r] -= 1
        elif self.rng.random() < 0.006:
            self._event[r] = int(self.rng.integers(8, 16))
        event = 0.8 if self._event[r] else 0.0
        spec = self.regions[r]
        score = (
            float(demand_multiplier(hour))
            * (1.25 if self._rain[r] else 1.0)
            * (1.6 if event else 1.0)
        )
        expected_riders = spec.riders_per_interval * score
        ratio = expected_riders / (spec.drivers * spec.trips_per_driver)
        return Context(r, hour, self._rain[r], event, score, ratio)

    # -------------------------------------------------------------------- hidden dynamics
    def elasticity(self, ctx: Context) -> float:
        e = self.regions[ctx.region].elasticity
        if ctx.rain:
            e *= 0.6
        if ctx.event:
            e *= 0.5
        if self.drift_at is not None and self.t >= self.drift_at:
            e *= 0.7
        return e

    def _components(self, ctx: Context, m: float, riders: float, bookings: float, trips: float):
        w = self.weights
        n = max(riders, 1.0)
        priced_out = riders * self.base_conversion - bookings  # would have booked at m = 1.0
        unserved = bookings - trips
        reward = (
            w.revenue * trips * m / n
            + w.conversion * trips / n
            - w.priced_out * max(priced_out, 0.0) / n
            - w.unserved * unserved / n
            - w.surge_penalty * max(0.0, m - 1.5) ** 2
        )
        return priced_out, unserved, reward

    def expected_reward(self, ctx: Context, m: float) -> float:
        """Noise-free reward: used ONLY by the oracle to measure regret."""
        spec = self.regions[ctx.region]
        riders = spec.riders_per_interval * ctx.demand_score
        p = self.base_conversion * math.exp(-self.elasticity(ctx) * (m - 1.0))
        bookings = riders * p
        capacity = spec.drivers * (1 + self.supply_elasticity * (m - 1.0)) * spec.trips_per_driver
        trips = min(bookings, capacity)
        return self._components(ctx, m, riders, bookings, trips)[2]

    def step(self, ctx: Context, m: float) -> Outcome:
        if not ARMS[0] - 1e-9 <= m <= ARMS[-1] + 1e-9:
            raise ValueError(f"multiplier {m} outside [{ARMS[0]}, {ARMS[-1]}]")
        spec = self.regions[ctx.region]
        riders = int(self.rng.poisson(spec.riders_per_interval * ctx.demand_score))
        p = self.base_conversion * math.exp(-self.elasticity(ctx) * (m - 1.0))
        bookings = int(self.rng.binomial(riders, min(p, 1.0)))
        drivers = self.rng.poisson(spec.drivers * (1 + self.supply_elasticity * (m - 1.0)))
        trips = int(min(bookings, round(drivers * spec.trips_per_driver)))
        priced_out, unserved, reward = self._components(ctx, m, riders, bookings, trips)
        self.t += 1
        return Outcome(
            riders,
            bookings,
            trips,
            int(max(priced_out, 0)),
            int(unserved),
            trips * m,
            reward,
        )
