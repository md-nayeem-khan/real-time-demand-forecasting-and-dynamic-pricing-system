"""Load profiles and SLO budgets for the Locust scenarios (issue #23). Pure functions: unit-tested.

A profile is a list of stages ``(duration_s, target_rps)``. Every simulated user sends at a fixed
rate (``constant_throughput``), so the number of users is ``ceil(rps / per_user_rps)`` and the
request rate follows the profile no matter how fast the server answers (an open-ish model: a slow
server does not get a gentler load).

``LOAD_SCALE`` multiplies every rate: 1.0 is the production target (10K req/s sustained,
20K req/s burst; run distributed, see docs/performance.md), 0.005 is ~50 req/s for a laptop.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass

SUSTAINED_RPS = 10_000
BURST_RPS = 20_000


@dataclass(frozen=True)
class Stage:
    duration_s: int
    rps: float


@dataclass(frozen=True)
class LoadProfile:
    name: str
    stages: tuple[Stage, ...]
    ramp_s: int = 60

    @property
    def total_s(self) -> int:
        return sum(s.duration_s for s in self.stages)

    def rps_at(self, t: float) -> float | None:
        """Target request rate at second ``t``; None once the profile is over."""
        elapsed = 0
        prev = 0.0
        for st in self.stages:
            if t < elapsed + st.duration_s:
                into = t - elapsed
                if self.ramp_s and into < self.ramp_s and st.rps > prev:  # ramp UP only
                    return prev + (st.rps - prev) * (into / self.ramp_s)
                return st.rps
            elapsed += st.duration_s
            prev = st.rps
        return None


def build_profile(
    name: str, scale: float = 1.0, duration_s: int | None = None, ramp_s: int = 60
) -> LoadProfile:
    """``sustained``: 10K req/s for 1 h. ``burst``: 10K for 2 min, 20K for 5 min, 10K for 3 min
    (the last stage shows whether latency recovers). ``smoke``: 2 % of sustained for 1 min."""
    s = SUSTAINED_RPS * scale
    b = BURST_RPS * scale
    if name == "sustained":
        stages = (Stage(duration_s or 3600, s),)
    elif name == "burst":
        stages = (Stage(120, s), Stage(duration_s or 300, b), Stage(180, s))
    elif name == "smoke":
        stages = (Stage(duration_s or 60, s * 0.02),)
    else:
        raise ValueError(f"unknown profile {name!r} (sustained | burst | smoke)")
    return LoadProfile(name, stages, ramp_s)


def percentile_ms(values: list[float], q: float) -> float:
    """Nearest-rank percentile (same definition Locust and the chaos probes use)."""
    if not values:
        return math.nan
    s = sorted(values)
    return s[max(0, min(len(s) - 1, math.ceil(q / 100.0 * len(s)) - 1))]


def users_for(rps: float, per_user_rps: float) -> int:
    return max(1, math.ceil(rps / per_user_rps)) if rps > 0 else 0


def profile_from_env(env=os.environ) -> tuple[LoadProfile, float]:
    profile = build_profile(
        env.get("LOAD_PROFILE", "smoke"),
        scale=float(env.get("LOAD_SCALE", "1.0")),
        duration_s=int(env["LOAD_DURATION"]) if env.get("LOAD_DURATION") else None,
        ramp_s=int(env.get("LOAD_RAMP", "60")),
    )
    return profile, float(env.get("LOAD_PER_USER_RPS", "10"))


# --------------------------------------------------------------------------- SLO budgets
# (request name in Locust) -> P50 / P95 / P99 budgets in ms, from the README "Performance Targets".
BUDGETS_MS: dict[str, tuple[float, float, float]] = {
    "price_compute": (12.0, 25.0, 45.0),
    "forecast_fetch": (3.0, 6.0, 10.0),
    "feature_retrieval": (1.0, 3.0, 5.0),
}
MAX_FAILURE_RATIO = 0.001  # 99.9 % availability


def judge(name: str, p50: float, p95: float, p99: float, failures: int, requests: int) -> dict:
    budget = BUDGETS_MS.get(name)
    ratio = failures / requests if requests else 0.0
    out = {"name": name, "requests": requests, "failure_ratio": round(ratio, 5),
           "p50_ms": p50, "p95_ms": p95, "p99_ms": p99}  # fmt: skip
    checks = {"failures": ratio <= MAX_FAILURE_RATIO}
    if budget:
        out["budget_ms"] = {"p50": budget[0], "p95": budget[1], "p99": budget[2]}
        checks["p99"] = p99 <= budget[2]
    out["checks"] = checks
    out["passed"] = all(checks.values())
    return out
