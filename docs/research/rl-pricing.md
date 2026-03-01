# Research: reinforcement learning for pricing

Issue #30 · Status: **complete, recommendation below** · Prototype: [research/rl_pricing](../../research/rl_pricing)

## Question

Today's surge multiplier comes from a hand-tuned formula: demand and supply factors through a
sigmoid, weights, damping and constraints ([src/pricing/algorithm.py](../../src/pricing/algorithm.py)).
Could a learning policy price better, and what would it take to explore safely?

## Answer

**Yes, as a contextual bandit, and only inside the rule engine's guardrails.**

In simulation, Thompson sampling and LinUCB cut the rule-based engine's regret by **~68 %**,
raised revenue per potential rider by **~5 %** and completed rides by **~6 points**, and adapted
to a mid-run shift in rider price sensitivity. Restricted to ±0.3× around the rule-based price,
with the regulatory caps and a 0.3× per-interval step limit, they still recover **about half** of
the gap (regret −47 to −51 %, revenue +3.5 %), and every price stays inside the envelope the
current engine guarantees.

Recommended: ship **LinUCB-with-guardrail** as an **A/B experiment arm** behind the existing
experiment framework, after a shadow period (plan below). A Deep Q-Network is not justified yet.

## Problem framing: bandit, not full RL

The choice between a bandit and a DQN depends on whether today's price changes tomorrow's state.

| Effect of a price | Does it change the next state? | In this market |
|---|---|---|
| Riders book or walk | No, the next interval has new riders | Dominant effect |
| Drivers come online (surge pulls supply) | Within the same interval | Modelled as an immediate effect |
| Drivers **reposition** between regions | Yes, over 15–60 min | Real, but second-order, and the rule engine's neighbour-parity cap already bounds it |
| Riders remember high prices (churn) | Yes, over weeks | Real, but too slow and too noisy to learn online. Handled through the reward's satisfaction term and the surge cap |

With the first-order effects all immediate, the problem is a **contextual bandit**: observe the
context, choose a multiplier, observe the reward. A DQN learns the same thing with far more data,
far less stability and no meaningful confidence bounds. It becomes worth it when repositioning is
modelled explicitly (a multi-region MDP with driver flows) and there is a high-fidelity simulator
to train it in. That is a later step on top of the simulator built here, not a starting point.

## Reward function

Each step is one region over one 15-minute interval. Terms are per *potential* rider, so regions
of different size are comparable ([env.py](../../research/rl_pricing/env.py) `RewardWeights`):

```
reward =   1.0 × revenue per rider            (trips × multiplier / riders)
         + 0.5 × completion rate              (trips / riders: marketplace health)
         − 0.3 × priced-out rate              (would have booked at 1.0×, did not at this price)
         − 1.0 × unserved rate                (booked, no driver came: the worst experience)
         − 0.5 × max(0, multiplier − 1.5)²     (very high multipliers erode trust)
```

| Goal from the issue | Term | Why this form |
|---|---|---|
| Revenue | revenue per rider | The business outcome |
| Conversion | completion rate, priced-out rate | Completed trips, not bookings. A booking with no driver is not a conversion |
| Satisfaction | unserved rate (weight 1.0), surge penalty (quadratic above 1.5×) | An unserved booking is worse than a lost sale. The penalty is zero for normal surge and grows quickly at the extremes, where complaints and press come from |

The weights are a **policy decision**, not a modelling one. They encode how much revenue the
business would trade for one point of conversion. Product and finance should set them, using the
simulator to show what each setting implies.

## Simulator

[env.py](../../research/rl_pricing/env.py): three regions (sizes and elasticities like
sg-central, kl-central and dhk-gulshan). The time-of-day demand curve is the one the forecaster's
synthetic data uses. Rain and events are persistent random episodes. Each step:

* riders ~ Poisson(base × demand curve × rain × event)
* each rider books with probability 0.85 × exp(−e × (m − 1)), where the **hidden** elasticity e
  depends on the region, is 40 % lower in rain and 50 % lower at events, and **drops 30 %** after
  60 % of the run (a market shift the policy must notice)
* drivers online = base × (1 + 0.6 × (m − 1)); trips = min(bookings, drivers × 1.6)

The policy sees only what the production engine sees: the demand score (forecast / normal), the
supply ratio, rain, event score and hour. It never sees the elasticity. The simulator is seeded,
so every policy faces exactly the same riders, rain and events, and differences are due to the
policy alone. It also exposes the noise-free expected reward, which the **oracle** (best arm with
the hidden parameters known) uses to measure regret.

Safe exploration is the simulator's whole point: a policy can make every mistake here, thousands
of times, before any rider sees it.

## Policies compared

| Policy | Idea |
|---|---|
| `rule_based` | The production formula (same `demand_factor`, `time_factor`, weights, `composite`), snapped to the 0.1× grid 1.0–2.0 |
| `epsilon_greedy` | 10 % random exploration, per context bucket (region × supply pressure × rain-or-event) |
| `thompson` | Gaussian posterior per (bucket, arm), discount 0.999 so old evidence fades |
| `linucb` | Ridge regression per arm on the context features + region; upper confidence bound |
| `*+guardrail` | Same learner, but may only choose arms within ±0.3× of the rule-based price, under the regulatory cap (dhk-gulshan 1.5×), and at most 0.3× from its previous price in that region |
| `oracle` | Knows the hidden elasticities: the upper bound |

## Results

60 simulated days × 3 regions × 96 intervals = 17,280 steps per run, **5 seeds**, market shift
at day 36. Means over seeds; the standard deviation across seeds is ≤ 0.004 for every reward
figure, so all differences below are far outside the noise. Reproduce with
`python -m research.rl_pricing.simulate` (4.5 min); full numbers in
`reports/research/rl_pricing.json`.

| Policy | Reward / step | Regret / step | Reward, last 20 % | Revenue / rider | Completed | Priced out | Unserved | Mean m | Max jump |
|---|---|---|---|---|---|---|---|---|---|
| rule_based | 1.091 | 0.096 | 1.127 | 0.764 | 64.5 % | 20.3 % | 0.7 % | 1.17 | 1.0 |
| epsilon_greedy | 1.109 | 0.074 | 1.144 | 0.790 | 68.7 % | 14.5 % | 2.1 % | 1.13 | 1.0 |
| **thompson** | 1.150 | **0.031** | **1.173** | 0.801 | 70.6 % | 12.7 % | 2.1 % | 1.09 | 1.0 |
| **linucb** | **1.151** | 0.032 | 1.165 | **0.803** | 70.4 % | 12.4 % | 2.6 % | 1.09 | 1.0 |
| thompson+guardrail | 1.134 | 0.051 | 1.163 | 0.791 | 68.0 % | 16.2 % | 1.1 % | 1.12 | **0.3** |
| linucb+guardrail | 1.137 | 0.047 | 1.162 | 0.792 | 68.2 % | 16.0 % | 1.2 % | 1.11 | **0.3** |
| oracle | 1.171 | 0 | 1.185 | 0.812 | 72.6 % | 11.1 % | 1.7 % | 1.07 | 0.7 |

What this says:

* **The rule-based price is too high for this market** (mean 1.17× vs the oracle's 1.07×). It
  prices 20 % of riders out to avoid almost every unserved booking (0.7 %). The learners find
  that a little more unserved risk (≈ 2 %) buys a lot of conversion (+6 points) and revenue. This
  reflects calibration: the formula's weights were never fitted to rider behaviour, and here
  rider behaviour is known. A re-tuned rule would close part of the gap. The structural advantage
  of learning is that it **keeps** re-tuning: after the market shift (last 20 % of the run) the
  learners stay close to the oracle without anyone touching a weight.
* **Thompson sampling and LinUCB tie**, both far ahead of ε-greedy, which wastes 10 % of
  intervals on random prices. LinUCB generalises across contexts through its features, so it
  needs less data per bucket. It also gives a per-decision confidence bound that can be logged and
  explained, which favours it for production.
* **Guardrails cost about half the gain and remove all the risk.** No price jumps more than 0.3×
  between intervals (the rule engine itself jumps 1.0× at 15-minute resolution), the regulatory
  cap is never crossed, and no price is more than 0.3× from what the current engine would charge.
  Unserved stays at 1.1–1.2 %.

## Trade-offs vs rule-based pricing

| | Rule-based (today) | Contextual bandit (guardrailed) |
|---|---|---|
| Accuracy of the price | As good as its last manual tuning | Keeps tuning itself; adapts to drift |
| Explainability | Every factor and weight is named; `/pricing/explain` shows them | "Rule price 1.4×, learner chose 1.3×: arm 1.3 had the highest upper bound for this context." Explainable, but by data rather than by formula |
| Predictability / audit | Deterministic; replayable from inputs | Stochastic (TS) or deterministic given state (LinUCB). Every decision must log the context, the allowed arms, the chosen arm and the **propensity** to be replayable and evaluable offline |
| Regulatory | Caps applied in code | The same caps, as the envelope the learner chooses inside |
| Fairness | Price depends on context only, never on the person | Same: the context has no user features. Personalisation is a separate decision ([personalized-pricing.md](../../architecture/personalized-pricing.md)) |
| Failure mode | Mis-tuned weights persist silently | A feedback loop learns the wrong thing from a broken metric. Needs reward monitoring and a kill switch (the existing global override) |
| Operating cost | Analyst time for re-tuning | An online learner (tiny CPU), state in Redis, offline evaluation |
| Cold start | Works on day one | Needs the rule price as a prior and the guardrail while it learns |

## Rollout plan

1. **Shadow (2 weeks).** The learner runs next to the engine, logs the price it *would* have
   charged and the propensity, and never serves it. Off-policy evaluation (inverse propensity
   scoring, doubly-robust estimation) on the logs estimates its reward. The rule engine's own
   decisions are deterministic, so the logging policy needs a small randomisation (±0.1× on 5 %
   of decisions, inside the existing damping) to make the estimate possible.
2. **Experiment arm (≥ 2 weeks per region tier).** The learner serves a 5 % arm through the A/B
   framework ([experiments.md](../experiments.md)), with the guardrail. Primary metric: revenue
   per session. Guardrail metrics: conversion, unserved rate, complaint rate. The framework's fixed-sample
   rule applies: run until every arm reaches `required_samples_per_variant`, no early stop on a
   good-looking number.
3. **Ramp** region by region if it wins. The global override (freeze to 1.0×) and the experiment
   `stop` action are the kill switches.
4. **Widen the band** (±0.3× → ±0.5×) only after a full quarter without guardrail metric
   regressions.

Production design sketch: LinUCB state (one d×d matrix and vector per arm per region tier) lives
in Redis and is updated by a consumer of the `pricing-decisions` topic joined with booking
outcomes. The engine reads the parameters with a few seconds' staleness. No model runs on the
request path, only a dot product per arm.

## Limitations

* The simulator is the model of the world, and the results are only as good as its elasticities
  and supply response. Before step 2, **calibrate it** against the historical conversion-by-
  multiplier curve from ClickHouse `pricing-decisions` joined with bookings.
* Single-region decisions. Cross-region effects (driver repositioning, neighbour parity) are
  bounded by the guardrail, not learned.
* Reward weights were set by judgement, not by the business (see *Reward function*).
