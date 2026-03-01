# Personalized pricing and competitive intelligence

Issue #32 · Status: **design, proposed** · Needs: legal review + DPIA before any build beyond phase 0

## Summary

Today the price depends on **where and when**, never on **who**
([algorithm.py](../src/pricing/algorithm.py): "the user's identity is NOT an input"). This design
keeps that invariant for the price and adds personalisation only as **transparent benefits on
top of it**:

* Every rider in the same context sees the same **public price**.
* A rider may receive a **benefit**: a discount, a fare lock or a waived fee. Benefits come from a
  fixed catalogue and are granted to **cohorts**, not individuals, based on behaviour the rider
  controls. They are never based on who the rider is, or on proxies for it.
* A benefit can only **lower** the price. No cohort ever pays more than the public price.
* Every benefit is disclosed ("member discount −10 %"), can be explained, and the rider can opt
  out of personalisation entirely.
* **Competitor prices** are an input to the public price (a market signal and a cap). They come
  from licensed or public sources, are used unilaterally, and never cause our prices to be shared.

This captures most of the business value people expect from personalisation (retention,
conversion of price-sensitive riders, loyalty) while avoiding the parts that create
discrimination, regulatory and reputational risk: individual willingness-to-pay pricing, and
surcharges.

## Why not individual willingness-to-pay pricing

| Risk | Why it applies to us |
|---|---|
| Discrimination through proxies | Signals that predict willingness to pay (device model, home neighbourhood, battery level, language, payment method) correlate with income, ethnicity, age and disability. A model optimising revenue per rider learns these correlations even if protected attributes are never given to it |
| Regulation | Examples to review with counsel: EU Consumer Rights Directive as amended by the Omnibus Directive 2019/2161 (prices personalised by automated decision-making must be disclosed); GDPR Art. 22 (automated decisions with significant effects) and Art. 35 (DPIA for profiling); US state algorithmic-pricing disclosure laws (e.g. New York's, 2025) and the FTC's scrutiny of "surveillance pricing"; transport regulators' fare rules (`regulatory_cap` already exists per market) |
| Trust | Riders comparing prices in the same car queue discover surcharges quickly. The damage of "they charge iPhone users more" outlasts any revenue gain |
| Explainability | `/pricing/explain` must justify every price. "The model predicted you would pay more" is not a justification we can give a regulator or a rider |

## Architecture

```mermaid
flowchart LR
    subgraph offline [Offline, daily]
        ev[(events_raw<br/>pseudonymous user_hash)] --> seg[Cohort builder<br/>allowed features only]
        seg --> audit[Fairness audit<br/>gates publication]
        audit -- pass --> us[(user_segments<br/>ClickHouse)]
        us --> rs[(Redis<br/>segment:{user_hash})]
    end
    subgraph online [Request path]
        req[POST /pricing/compute<br/>user_id optional] --> eng[Engine: public price<br/>context only, unchanged]
        req --> h[hash_identifier] --> rs
        eng --> ben[Benefit resolver<br/>catalogue + cohort + opt-out<br/>can only lower]
        rs --> ben
        ben --> out[Response: public_price,<br/>benefit, final price, explanation]
    end
    comp[Competitor price feeds<br/>licensed / public] --> ci[competitor-prices topic] --> cf[Competitive factor<br/>+ parity cap] --> eng
```

### 1. Cohorts (privacy-preserving segmentation)

Cohorts are computed daily from **pseudonymous** history (`user_hash`, already HMAC-pseudonymised
at ingestion, [compliance.md](../docs/compliance.md)) into the existing `user_segments` table.
The segment is looked up by the same hash at request time, so no raw identity is involved.

| Allowed features (behaviour the rider controls, plainly relevant) | Forbidden (identity or proxy) |
|---|---|
| Ride frequency (last 30 / 90 days) | Age, gender, ethnicity, religion, disability, nationality, language |
| Tenure (months since first ride) | Device make / model / OS, app version, battery level |
| Subscription / membership status | Home or work location, neighbourhood, postcode |
| Recent service failures they experienced (cancellations by drivers, long waits): goodwill | Payment instrument type, card issuer |
| Explicit opt-ins (e.g. "notify me of off-peak discounts") | Price sensitivity *inferred* from past behaviour at different prices (that is WTP modelling) |

Rules for every cohort:

* **Size ≥ k = 1,000** riders per market. Smaller cohorts are merged or dropped. This prevents
  cohorts from identifying individuals.
* **Defined by a readable rule** (e.g. `rides_90d >= 20 AND tenure_months >= 6`), not by an
  opaque clustering. Every cohort has a named owner and a purpose.
* Cohort statistics published outside the pricing team (dashboards, reports) get **differential
  privacy** noise (Laplace, ε = 1 per daily release) on counts and sums.
* Retention follows `user_segments`: 2 years, deleted on GDPR erasure (already implemented).

### 2. Benefits

A small versioned catalogue (PostgreSQL, admin API, audited like pricing rules):

| Benefit | Example | Bound |
|---|---|---|
| Percentage discount | Members −10 % off-peak | `0 < discount ≤ max_discount` per market (e.g. 20 %) |
| Surge protection | Loyal riders: surge capped at 1.5× | Never below the public base price |
| Fee waiver | Booking fee waived after a driver-cancelled trip | One-off, expires |
| Fare lock | Price held for 10 minutes instead of 2 | Uses the existing quote mechanism (FR-8) |

The resolver runs **after** the public price is final (all constraints applied) and can only
lower it: `final = max(min_price, public_price × (1 − discount))`. If the segment lookup fails,
times out or the rider opted out, the rider pays the public price. That is the existing fallback
behaviour, and it is always safe.

API (additive, v1-compatible): `PriceOut` gains `public_price`, `benefits: [{id, type, amount,
reason}]`. `price` stays the amount charged. `/pricing/explain` lists the benefit and its cohort
rule in plain words. The `user_id` field already exists and is already hashed; its use widens
from experiment bucketing to benefit lookup, and that change is disclosed in the privacy notice.

### 3. Fairness and anti-discrimination controls

| Control | When | Threshold / action |
|---|---|---|
| Feature allowlist | Code review + a unit test on the cohort builder's inputs | Any feature outside the allowlist fails CI |
| **Adverse impact of benefits** across area groups (benefit receipt rate per neighbourhood income quintile, from public census data at area level, offline only) | Daily, before cohorts are published | Four-fifths rule: every group's receipt rate ≥ 0.8 × the highest group's. On failure the new cohorts are **not published** (yesterday's stay) and an issue is opened |
| **Price parity**: mean *final* price for the same context across area groups | Weekly audit | Gap ≤ 2 % after benefits; any gap above that needs a documented business reason, or the benefit is changed |
| Counterfactual test | Every catalogue change, in CI | For sampled contexts, every cohort's price ≤ the public price (monotonic) |
| No surcharge, ever | Engine invariant | `final_price <= public_price` asserted in code and tested |
| Opt-out | Always | One setting in the rider app; honoured on the next request |
| Human review | Quarterly | Pricing, legal and an external fairness reviewer sign off the audit reports |

Area-level demographic data is used **only to audit**, never as a pricing input.

### 4. Competitor pricing

**Purpose:** keep the public price competitive (e.g. do not surge to 2.5× when the market is
at 1.4×). It is not a mechanism for matching competitors to keep prices high.

| Aspect | Design |
|---|---|
| Sources | Licensed market-data providers, and our own sampling of **public** quote surfaces where the terms of service allow it. No scraping that violates ToS, and no login-walled data |
| Ingestion | `CompetitorPriceProvider` adapters (one per source) → Avro on a new `competitor-prices` topic: `(market, product_equivalent, competitor, price, currency, fees_included, observed_at, source)`. Same reliability path as other events (DLQ, schema registry) |
| Normalisation | Map products to equivalents (standard ↔ standard), the same currency (`fx_rates`), fees in, per km / per minute for trip comparability; median across competitors per market and 15-minute window |
| Freshness | Feature TTL 30 min. Stale or missing data makes the factor **0** (no effect). This is the same degradation rule as the supply factor ([resilience.md](../docs/resilience.md)) |
| Use in the engine | (a) A new signed factor `competition` in the composite (weight 0 until an experiment proves value), (b) a **parity cap** constraint `multiplier ≤ max(1.0, competitor_median_multiplier × 1.2)`, recorded in `constraints_applied` like `neighbor_parity` |
| Experiments | Both go through the A/B framework first ([experiments.md](../docs/experiments.md)) |

**Antitrust safeguards** (with counsel):

* **Unilateral use only.** We read public or licensed market data. We never share our prices,
  pricing logic or forecasts with competitors, directly or through a common vendor or "pricing
  advisor" that also sets competitors' prices. Hub-and-spoke algorithmic pricing is under active
  enforcement (e.g. the US DOJ action over shared rent-pricing software).
* **The cap limits our prices; it does not raise them.** Competitor data may cap our surge, but
  must never be used to raise a price toward theirs. The factor's weight is constrained to
  produce non-positive contributions until legal approves otherwise.
* **Retention:** competitor observations are kept 90 days (aggregates 2 years), with an audit
  trail of which observations influenced which decision (`pricing_decisions` gets the
  competitor median used).

## Compliance checklist (before phase 2)

- [ ] DPIA (GDPR Art. 35) for cohort profiling and benefit decisions
- [ ] Legal opinion per market on personalised-price disclosure and fare regulation
- [ ] Privacy notice and in-app disclosure text ("You received a member discount because…")
- [ ] Opt-out implemented and tested end to end
- [ ] Fairness audit job running for 4 weeks in shadow with no failures
- [ ] Competitor data sources' licences / ToS reviewed; antitrust guidance written into the runbook
- [ ] Records of processing updated ([compliance.md](../docs/compliance.md))

## Roadmap

| Phase | Scope | Exit criteria |
|---|---|---|
| 0. Foundations (3 weeks) | Competitor ingestion + normalisation, dashboard only; cohort builder + fairness audit in shadow (no pricing effect) | Competitor coverage ≥ 80 % of market-hours; audits pass 4 weeks running |
| 1. Competitive cap (3 weeks) | Parity cap as an experiment arm in 2 markets | Conversion ↑ without revenue-per-session loss (experiment report) |
| 2. Benefits (6 weeks) | Catalogue, resolver, API fields, explain, opt-out; one benefit (member off-peak discount) | Checklist above complete; experiment shows retention ↑; fairness audits pass |
| 3. Expand | More benefits / markets through the same gates | Quarterly human review sign-off |

## Trade-offs

| Decision | Chosen | Alternative | Why |
|---|---|---|---|
| What is personalised | Benefits on top of a common price | Individual price levels | No surcharges means no discrimination by price level; the benefit can be explained and disclosed |
| Unit | Cohorts (k ≥ 1,000), readable rules | Individual-level models | Privacy, explainability, auditability |
| Segmentation features | Behaviour the rider controls | Everything predictive | Predictive features are exactly the discriminatory proxies |
| Competitor data role | Cap + experimental factor, unilateral | Price matching / following | Competitiveness without collusion risk |
| Failure behaviour | Public price | Block the request | Personalisation is optional; pricing is not |
