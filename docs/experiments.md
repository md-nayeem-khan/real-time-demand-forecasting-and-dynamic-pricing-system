# Pricing experiments (A/B tests)

This page is for anyone who wants to test a pricing change on a share of riders before rolling it out. The code is in `src/experiments/`, the API is under `/api/v1/admin/experiments`, and client events go to `/api/v1/experiments/events`.

## What an experiment can change

An experiment changes the **surge algorithm parameters** for the riders in a treatment arm. Those are the fields of `AlgorithmParams` in `src/pricing/models.py`:

| Parameter | Default | Meaning |
|---|---|---|
| `curve` | `sigmoid` | Demand-factor curve: `sigmoid`, `linear` or `exponential` |
| `k` | `3.0` | Curve steepness |
| `supply_target_ratio` | `1.0` | Forecast demand / available drivers considered balanced |
| `max_step_up` / `max_step_down` | `0.3` / `0.2` | Damping: the most the multiplier may move per interval |
| `hysteresis` | `0.05` | Ignore multiplier changes smaller than this |
| `elasticity`, `min_conversion` | unset | Cap the multiplier so expected conversion stays above a floor |
| `weights` | see code | Weights of demand, supply, time and weather factors |

An experiment **cannot** change anything below:

- **Base prices.** Those are rules (`/admin/rules`).
- **Multiplier bounds and regulatory caps.** The rule's `min_multiplier`, `max_multiplier` and `regulatory_cap` still apply to every arm, so an experiment can never price above what the jurisdiction allows.
- **Overrides.** A surge freeze or pin wins over any arm.

The `control` arm runs the rule's own parameters and may not set any `params`.

## Lifecycle

```
draft ──start──▶ running ──pause──▶ paused ──resume──▶ running ──stop──▶ completed
  │ PATCH allowed                     (stop also works from paused)     (final report stored)
```

- **Create** with `POST /admin/experiments`. You need at least two variants, one of them named `control`. Weights must sum to 100.
- **`PATCH`** works only while the experiment is a draft. Once riders have seen prices, changing an arm would mix two treatments into one set of numbers.
- **`start`** fails with **409** if another live experiment targets an overlapping (region × product) set. A request belongs to at most one experiment, so effects never stack.
- **`stop`** computes the report and stores it with the experiment, so the result stays readable after the Redis counters are gone.

### Example

```bash
curl -s -X POST localhost:8000/api/v1/admin/experiments -H "Authorization: Bearer $ADMIN" \
  -H 'Content-Type: application/json' -d '{
    "experiment_id": "sg-gentler-surge",
    "name": "Gentler surge curve in Singapore",
    "hypothesis": "A flatter curve (k=2) keeps conversion up at peak without losing revenue per exposure",
    "region_ids": ["sg-central"],
    "product_types": ["standard_ride"],
    "traffic_pct": 20,
    "variants": [
      {"name": "control", "weight": 50},
      {"name": "flat", "weight": 50, "params": {"k": 2.0}}
    ],
    "metrics": {"primary": "conversion_rate", "guardrails": ["revenue_per_exposure"],
                "mde": 0.02, "alpha": 0.05, "power": 0.8, "min_samples_per_variant": 1000}
  }'
curl -s -X POST localhost:8000/api/v1/admin/experiments/sg-gentler-surge/start -H "Authorization: Bearer $ADMIN"
```

## Assignment

```
enrolled  = sha256(salt : experiment : "enrol"   : subject_hash) mod 10 000  <  traffic_pct × 100
arm       = sha256(salt : experiment : "variant" : subject_hash) mod 10 000  → cumulative weights
```

- **The subject is the rider.** The API hashes `user_id` with a keyed HMAC (`INGESTION_HASH_SALT`), and the raw id never reaches the experiment code or the audit trail. **A request without `user_id` is never enrolled.** It gets standard pricing.
- **Assignment is deterministic.** A rider always lands in the same arm, so their price does not flip between requests.
- **Enrolment and arm use different hashes.** Raising `traffic_pct` from 10 to 50 adds riders, and nobody already enrolled changes arm.
- **Each experiment has its own random salt,** so the arms of two experiments are not correlated.
- **Assignment chooses parameters, never a price input.** The rider's identity does not influence the price beyond choosing which parameter set applies. See [personalized pricing](../architecture/personalized-pricing.md) for why prices are not personalised.

## Events and metrics

The unit of analysis is the **quote**, meaning one priced exposure.

| Event | Recorded by | How |
|---|---|---|
| `exposure` | The engine, automatically, when it serves an experiment price | Server-side |
| `impression` | The client, when the fare was actually shown | `POST /api/v1/experiments/events` |
| `click` | The client, when the rider tapped book or opened the fare | Same endpoint |
| `conversion` | The booking service, when the ride was booked at that quote (with `revenue`) | Same endpoint |

```bash
curl -s -X POST localhost:8000/api/v1/experiments/events -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"quote_id": "q_7f3c...", "event": "conversion", "revenue": 14.75}'
# {"recorded": true, "duplicate": false}
```

- **Events carry only the quote id.** The server looks up the experiment and arm from the stored quote, so a client cannot attribute an event to an arm it was not shown.
- **Each (event, quote) counts once.** A retry returns `{"recorded": false, "duplicate": true}`.
- **Totals live in Redis** as sufficient statistics: counts, revenue sum and sum of squares. They are flushed once a second off the request path, and the Prometheus counters `experiment_events_total` and `experiment_revenue_total` mirror them for dashboards.

| Metric | Definition | Test |
|---|---|---|
| `conversion_rate` | conversions / exposures | Two-proportion z-test |
| `click_through_rate` | clicks / impressions | Two-proportion z-test |
| `revenue_per_exposure` | revenue / exposures | Welch's t-test |

## Reading the report

`GET /api/v1/admin/experiments/{id}/report?format=markdown` (or `json`) returns these fields:

- **`required_samples_per_variant`:** the larger of `min_samples_per_variant` and the sample size needed to detect `mde` on the primary metric at the configured `alpha` and `power`, given the control's current rate.
- **`alpha_per_comparison`:** `alpha` divided by the number of treatment arms (Bonferroni). With three treatments, each is tested at α/3.
- **`comparisons`:** the primary metric and every guardrail for each arm, against control. Each comparison gives the difference, its confidence interval and the p-value.
- **`decision`:**

| Decision | Meaning | What to do |
|---|---|---|
| `insufficient_data` | Some arm is below `required_samples_per_variant` | Keep running. Do not stop early because a number looks good: peeking inflates false positives. |
| `stop_<arm>` | A guardrail got significantly worse in that arm | Stop the experiment or remove the arm |
| `ship_<arm>` | The primary metric improved significantly and no guardrail was harmed (best arm if several) | Copy the arm's `params` into the rule (`PATCH /admin/rules/{id}` with a `reason` that names the experiment), then stop |
| `no_significant_difference` | Enough data, no effect detected at the `mde` | Stop; the change is not worth shipping |

The executive dashboard and the daily BI report show arm-level conversion and revenue per exposure for orientation ([finops.md](finops.md)). Only this report makes the decision.

## Guardrails worth keeping

- **Always keep `revenue_per_exposure` as a guardrail** when the primary metric is conversion, and the other way round.
- **Watch the pricing dashboard's degraded share during a test.** A treatment arm that triggers more fallbacks measures the fallback, not the treatment.
- **Use a few days as a minimum duration** even when the sample size arrives sooner, so weekday and weekend demand both show up in both arms.
- **Do not overlap an experiment with a planned surge freeze** in the same region. Overrides apply to every arm and flatten the difference.
