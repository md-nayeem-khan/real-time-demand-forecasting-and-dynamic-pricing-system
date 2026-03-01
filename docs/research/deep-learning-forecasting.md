# Research: deep learning for long-horizon demand forecasting

Issue #29 · Status: **complete, recommendation below** · Prototype: [research/dl_forecasting](../../research/dl_forecasting)

## Question

The production forecaster predicts 1–60 minutes ahead with one XGBoost model per horizon
([ml-pipeline.md](../ml-pipeline.md)). Capacity planning, driver incentives and pre-positioning need
**multi-hour and next-day** demand. Do LSTM or Transformer models do that better than XGBoost,
what would they cost to run, and should we build them?

## Answer

**No, not now.** On our data, a direct XGBoost model with lag and calendar features was more
accurate than both networks at **every** horizon from 1 to 24 hours (mean WMAPE 6.1 % against
6.9 % for the Transformer and 7.3 % for the LSTM). It trained 18–35× faster, and it fits the
existing ONNX / validation / rollout pipeline unchanged. The networks did learn the structure:
both beat seasonal naive by about 3 points. But at our data scale they have nothing to add that
explicit lag features don't already give the trees.

Recommended:

1. **Build** the long-horizon forecaster as hourly *direct XGBoost* (1–24 h). This is the
   prototype's `DirectXGBoost`, moved into `src/ml` behind the same validation gate.
2. **Revisit deep learning** once the conditions listed under *When deep learning would win*
   hold, using the Transformer prototype (the better of the two networks) as the starting point.

## Setup

| | |
|---|---|
| Data | The project's synthetic generator ([src/ml/data/synthetic.py](../../src/ml/data/synthetic.py)): commute peaks, weekday/weekend, growth of 0.3 %/day, rain episodes (+25 %), events (+60 %), Poisson noise. **120 days × 6 regions**, aggregated to region-hours |
| Task | At forecast origin t0, predict demand at t0+1 … t0+24 h from the last **168 h** (one week) |
| Known future | Calendar only (hour, day of week, weekend). Events and weather are *not* known ahead; a real deployment would add weather **forecasts** |
| Normalisation | Each window divided by its trailing-week mean demand (RevIN-style), applied identically to all models. Without it, trend growth leaves test demand above anything seen in training, which trees cannot extrapolate |
| Split | Temporal 70 / 15 / 15 on the forecast origin, with a 24 h purge gap. Windows: 10,950 train / 2,460 val / 2,448 test |
| Metric | WMAPE on the demand scale, test period only, at horizons 1, 3, 6, 12, 24 h |
| Hardware | Laptop CPU, 4 cores (Intel family 6 model 61), PyTorch 2.16 CPU (2 threads), XGBoost 3.5. No GPU |

Models:

* **Seasonal naive**: the same hour last week. The floor.
* **Direct XGBoost**: one model per reported horizon, L1 objective, early stopping on validation;
  features are the last 3 hours, 6 h / 24 h means, same hour yesterday and last week, current
  event score and temperature, the target hour's calendar, and the region.
* **LSTM**: 2 layers × 64 units over the history (with a region embedding), then an MLP decoder
  that also sees the 24 future calendar vectors and emits all 24 hours at once. 82,120 parameters.
* **Transformer**: encoder-only, 2 layers, d=64, 4 heads, over 14 history tokens (12-hour
  **patches**, PatchTST-style) followed by 24 future-hour query tokens (calendar plus a learned
  "unknown demand" embedding), whose outputs are the forecast. 76,481 parameters. One token per
  hour (192 tokens) was 10× slower for no accuracy gain in a smoke run, so the patched variant
  is the one evaluated.
* Both networks: AdamW, L1 loss, batch 256, LR halved on plateau, early stopping (patience 4,
  at most 25 epochs).

Reproduce: `python -m research.dl_forecasting.benchmark --days 120 --epochs 25` (22 min on
the laptop above). Full numbers: `reports/research/dl_forecasting.json`.

## Results

### Accuracy (test WMAPE, lower is better)

| Model | 1 h | 3 h | 6 h | 12 h | 24 h | Mean |
|---|---|---|---|---|---|---|
| Seasonal naive | 10.3 % | 10.3 % | 10.3 % | 10.4 % | 10.6 % | 10.4 % |
| **Direct XGBoost** | **3.6 %** | **6.4 %** | **6.6 %** | **6.9 %** | **7.0 %** | **6.1 %** |
| LSTM | 7.1 % | 7.2 % | 7.2 % | 7.5 % | 7.7 % | 7.3 % |
| Transformer (patched) | 6.8 % | 6.7 % | 6.8 % | 7.0 % | 7.2 % | 6.9 % |

* Past 3 hours, every model's error is almost flat. Unannounced rain and events dominate the
  remaining error, and **no model can know about them in advance** from calendar-only covariates.
  That remaining error belongs to the data, not to the model choice. Adding weather forecasts and
  event calendars would do more for accuracy than any architecture change.
* The biggest gap is at **1 hour** (3.6 % vs ~7 %). XGBoost gets "the last hour" as an explicit
  feature, while the networks have to rediscover it from a normalised sequence. A residual
  connection from the last observation to the output would probably close most of that gap.
  It is the first thing to try if the networks are revisited.
* The Transformer beat the LSTM at every horizon, trained in half the time, and runs inference
  about 2× faster (batch 1 and batch 256).

### Cost

| Model | Size | Train time (CPU) | CPU latency b=1 (p50 / p99) | CPU latency b=256 (p50 / p99) |
|---|---|---|---|---|
| Direct XGBoost (5 horizons) | 69,598 leaves | **23.5 s** | 8.8 / 14.2 ms | **16.5** / 222.6 ms |
| LSTM | 82,120 params | 832 s (23 epochs) | 2.6 / 7.0 ms | 124 / 370 ms |
| Transformer (patched) | 76,481 params | 422 s (17 epochs) | **1.4 / 4.1 ms** | 62 / 149 ms |

* XGBoost latency here is **five native boosters** called one after another through
  `inplace_predict`, unoptimised. Production serves horizons as one fused ONNX graph
  ([ml-pipeline.md](../ml-pipeline.md) §5). Treat the XGBoost row as an upper bound.
* p99 values are noisy: other jobs shared the laptop during parts of the run. Compare p50s.
* A long-horizon forecast is consumed **hourly** by a background refresher, never on the request
  path. Even the slowest option (LSTM, 124 ms per 256 region-products) is negligible at that
  cadence, so latency does not decide this question.

### GPU requirements

None at the current scale: all three models train on a laptop CPU in minutes. Extrapolating
linearly to a realistic production history:

| | This study | Production estimate |
|---|---|---|
| Series | 6 regions × 1 product | 500 regions × 3 products = 1,500 |
| History | 84 training days | 2 years |
| Training windows (stride 1) | 10,950 | ≈ 26 M (~2,400×) |
| Transformer, one epoch on 4 CPU cores | ~25 s | ≈ 17 h, **not viable** |
| Same on one T4 / L4 / A10G-class GPU (est. 20–50× for an ~80K-param model) | — | ≈ 20–50 min per epoch; with stride-6 sub-sampling ≈ 5–10 min |

So: **train on a GPU, serve on CPU**. One spot GPU instance (g5.xlarge / g6.xlarge class) for the
duration of the retrain workflow is enough. Inference stays on the existing CPU inference
service through a `torch.onnx` export. The 20–50× speed-up is an estimate for models this small
(they cannot fill a large GPU) and should be measured before budgeting. XGBoost at that scale
remains a CPU job (`hist`, multithreaded) of minutes to an hour.

## When deep learning would win

Deep models win in the literature when one or more of these is true. Revisit when at least two are:

1. **Many related series** (thousands of region × product × service-level cells). A single
   network learns patterns shared across them; per-horizon trees with a region id learn less from
   their neighbours.
2. **Long, rich history**: at least one year of real data, so the networks see several annual
   cycles and holidays.
3. **Known-future covariates with structure**: weather forecasts, event calendars and promotions,
   for every future hour. Sequence models use these naturally.
4. **Probabilistic multi-horizon outputs** for driver incentives, e.g. quantile heads (P10/P50/P90
   for all 24 hours from one forward pass).

Adoption gate (same as for any model): beat direct XGBoost by **≥ 0.5 point WMAPE at 6–24 h**
on a rolling-origin backtest over at least 8 weeks, with a significant Diebold-Mariano test, and
pass the existing validation gate (calibration, worst-day robustness).

## Limitations

* **Synthetic data.** Its structure (smooth seasonality plus memoryless random episodes) suits
  trees with lag features. Real demand has interactions, regime changes and holidays that may
  favour sequence models.
* **One seed, one configuration per network**, with no hyper-parameter search. A tuned
  Transformer would do better than the number reported, though not by the 0.8 points needed to
  match XGBoost on this data.
* **No probabilistic evaluation.** Interval coverage would matter for incentive planning.
