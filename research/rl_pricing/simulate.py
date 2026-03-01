"""Compare pricing policies on the issue #30 simulator.

    python -m research.rl_pricing.simulate [--days 60] [--seeds 5] [--quick]

Every policy faces the SAME market (same seed => same riders, rain and events) for ``days`` of
15-minute intervals across three regions; after 60 % of the run every elasticity drops 30 %
(a market shift), so adaptation is measured too. Writes reports/research/rl_pricing.json and
prints a Markdown table. Regret is against the oracle that knows the hidden elasticities.
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import numpy as np

from research.rl_pricing.agents import (
    EpsilonGreedy,
    Guardrail,
    LinUCB,
    Oracle,
    Policy,
    RuleBased,
    ThompsonSampling,
)
from research.rl_pricing.env import DEFAULT_REGIONS, MarketSimulator


def make_policies(sim: MarketSimulator, seed: int) -> list[Policy]:
    n = len(sim.regions)
    caps = {2: 1.5}  # dhk-gulshan: regulatory cap, as in config/pricing/default_rules.yaml
    return [
        RuleBased(),
        EpsilonGreedy(0.1, seed=seed),
        ThompsonSampling(seed=seed),
        LinUCB(n),
        Guardrail(ThompsonSampling(seed=seed), regulatory_cap=caps),
        Guardrail(LinUCB(n), regulatory_cap=caps),
        Oracle(sim),
    ]


def run_policy(policy_factory, days: int, seed: int, drift_frac: float | None) -> dict:
    steps = days * 96 * len(DEFAULT_REGIONS)
    sim = MarketSimulator(seed=seed, drift_at=int(steps * drift_frac) if drift_frac else None)
    policy = policy_factory(sim)
    oracle = Oracle(sim)
    tot = dict(reward=0.0, regret=0.0, riders=0, trips=0, revenue=0.0, priced_out=0, unserved=0)
    mults, jumps, last = [], [], {}
    late_reward = late_steps = 0.0
    for t in range(steps):
        ctx = sim.next_context()
        m = policy.act(ctx)
        best = oracle.act(ctx)
        tot["regret"] += sim.expected_reward(ctx, best) - sim.expected_reward(ctx, m)
        out = sim.step(ctx, m)
        policy.update(ctx, m, out.reward)
        tot["reward"] += out.reward
        tot["riders"] += out.riders
        tot["trips"] += out.trips
        tot["revenue"] += out.revenue
        tot["priced_out"] += out.priced_out
        tot["unserved"] += out.unserved
        mults.append(m)
        if ctx.region in last:
            jumps.append(abs(m - last[ctx.region]))
        last[ctx.region] = m
        if t >= steps * 0.8:  # last 20 %: after the drift, after learning
            late_reward += out.reward
            late_steps += 1
    riders = max(tot["riders"], 1)
    return {
        "mean_reward": tot["reward"] / steps,
        "late_mean_reward": late_reward / max(late_steps, 1),
        "regret_per_step": tot["regret"] / steps,
        "revenue_per_rider": tot["revenue"] / riders,
        "conversion": tot["trips"] / riders,
        "priced_out_rate": tot["priced_out"] / riders,
        "unserved_rate": tot["unserved"] / riders,
        "mean_multiplier": float(np.mean(mults)),
        "p95_multiplier": float(np.percentile(mults, 95)),
        "mean_abs_change": float(np.mean(jumps)) if jumps else 0.0,
        "max_change": float(np.max(jumps)) if jumps else 0.0,
    }


def compare(days: int, seeds: list[int], drift_frac: float | None = 0.6) -> dict:
    names = [p.name for p in make_policies(MarketSimulator(), 0)]
    results: dict[str, list[dict]] = {n: [] for n in names}
    for seed in seeds:
        for i, name in enumerate(names):
            r = run_policy(
                lambda sim, i=i, s=seed: make_policies(sim, s)[i], days, seed, drift_frac
            )
            results[name].append(r)
    summary = {}
    for name, runs in results.items():
        summary[name] = {
            k: {
                "mean": round(float(np.mean([r[k] for r in runs])), 4),
                "std": round(float(np.std([r[k] for r in runs])), 4),
            }
            for k in runs[0]
        }
    return {"days": days, "seeds": seeds, "drift_at_fraction": drift_frac, "policies": summary}


def markdown(rep: dict) -> str:
    cols = [
        ("mean_reward", "reward/step", "{:.3f}"),
        ("regret_per_step", "regret/step", "{:.3f}"),
        ("late_mean_reward", "reward last 20 %", "{:.3f}"),
        ("revenue_per_rider", "revenue/rider", "{:.3f}"),
        ("conversion", "conversion", "{:.1%}"),
        ("priced_out_rate", "priced out", "{:.1%}"),
        ("unserved_rate", "unserved", "{:.1%}"),
        ("mean_multiplier", "mean m", "{:.2f}"),
        ("max_change", "max jump", "{:.1f}"),
    ]
    lines = [
        "| policy | " + " | ".join(c[1] for c in cols) + " |",
        "|---|" + "---|" * len(cols),
    ]
    for name, s in rep["policies"].items():
        lines.append(
            f"| {name} | " + " | ".join(fmt.format(s[k]["mean"]) for k, _, fmt in cols) + " |"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--days", type=int, default=60)
    ap.add_argument("--seeds", type=int, default=5)
    ap.add_argument("--no-drift", action="store_true")
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--out", default="reports/research/rl_pricing.json")
    a = ap.parse_args(argv)
    t0 = time.perf_counter()
    days, seeds = (3, [0]) if a.quick else (a.days, list(range(a.seeds)))
    rep = compare(days, seeds, None if a.no_drift else 0.6)
    rep["duration_seconds"] = round(time.perf_counter() - t0, 1)
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rep, indent=2), encoding="utf-8")
    print(markdown(rep))
    print(f"\nreport: {out}  ({rep['duration_seconds']} s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
