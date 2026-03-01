# ML pipeline: from events to a served forecast

How the demand forecaster is built, validated, shipped, watched and replaced. Each stage links to
the code that implements it; the issue numbers are where the design discussion lives.

```mermaid
flowchart LR
    A[Kafka events] --> B[Flink windows<br/>1m / 5m / 15m]
    B --> C[(Redis online<br/>feature store)]
    A --> D[(ClickHouse<br/>offline history)]
    D --> E[ETL + features<br/>src/ml/data]
    E --> F[Prophet decomposition<br/>+ tuned XGBoost x5 horizons]
    F --> G{Validation gate<br/>src/ml/validation}
    G -- pass --> H[ONNX export<br/>+ parity + latency]
    H --> I[(Immutable registry<br/>version vN)]
    I --> J[Canary 5% → 25% → 100%<br/>src/inference/rollout]
    C --> K[Forecast refresher]
    J --> K
    K --> L[(Redis forecasts)]
    L --> M[Pricing API]
    C --> N[Model monitor<br/>accuracy + drift]
    L --> N
    N -- out of bounds --> O[retrain.yml]
    O --> E
```

## 1. Model architecture

| Piece | What | Why |
|---|---|---|
| Strategy | **Direct multi-horizon**: one model per horizon (1, 5, 15, 30, 60 min) | A recursive 1-minute model feeds its own error back 60 times; independent models keep error bounded and tune per horizon |
| Learner | XGBoost, `count:poisson`, `hist` trees ([xgb_trainer.py](../src/ml/training/xgb_trainer.py)) | Demand is a count; the log link turns peak x rain x event into additive effects; predictions come out on the demand scale, so the ONNX graph has no inverse transform |
| Tuning | Optuna TPE, 15 trials per horizon, objective = **validation MAPE**; a sane default is always trial 0 | Tuning on the metric we are held to; a short search can never end up worse than untuned |
| Final fit | Refit on train + validation with the early-stopped tree count x 1.1 | The most recent period is the most like tomorrow; the tree count comes from validation, so nothing is peeked at |
| Decomposition | Prophet on the training split ([prophet_trainer.py](../src/ml/training/prophet_trainer.py)) | Interpretable trend / daily / weekly baseline; optional features (`--prophet-features`) |
| Baselines | Seasonal naive and ridge ([baselines.py](../src/ml/training/baselines.py)) | The gate requires a *significant* win over both |

Latest run on synthetic data (21 days x 6 regions, `artifacts/training/training_report.json`):

| Horizon | 1 min | 5 min | 15 min | 30 min | 60 min |
|---|---|---|---|---|---|
| Test MAPE | 5.8 % | 6.1 % | 7.1 % | 8.4 % | 10.3 % |
| Test WMAPE | 4.5 % | 4.9 % | 6.1 % | 7.9 % | 10.4 % |

All horizons meet the 15 % target (issue #9). Prophet alone reaches 19.9 % at 15 minutes. On
synthetic data these numbers show the pipeline is correct; they do not predict production
accuracy. Forecasts several hours or a day ahead are a separate study
([research/deep-learning-forecasting.md](research/deep-learning-forecasting.md)).

## 2. Feature engineering

One implementation per feature family, shared by training (pandas) and serving (dict):
[src/features/engineering.py](../src/features/engineering.py). The refresher calls
`assemble_online_features`, the training pipeline calls the DataFrame functions, and both go
through the same arithmetic, so there is no training/serving skew.

| Family | Features | Source online |
|---|---|---|
| Time | hour, minute, day of week, weekend, peak hour, holiday, cyclic sin/cos | clock + region timezone |
| Location | latitude, longitude, region tier, UTC offset | `regions` table |
| Historical | 7-day rolling average, same hour last week, trend, seasonality score | Redis `historical` group, written by Flink |
| Real-time | bookings / searches / cancels per 1, 5, 15 min, cancel rate, drivers available / busy, utilisation, supply-demand ratio | Redis groups written by the Flink job |
| External | temperature, traffic index, event score | external-events topic |

Feature groups, TTLs and freshness limits live in
[config/features/feature_groups.yaml](../config/features/feature_groups.yaml); quality
monitoring (nulls, ranges, freshness, PSI drift) is described in [feature-store.md](feature-store.md).

## 3. Training

```bash
python -m src.ml.pipeline                                # synthetic, 21 days, 15 trials (~10 min)
python -m src.ml.pipeline --source clickhouse            # production history
python -m src.ml.pipeline --source parquet --path s3://features/offline/minute.parquet
```

ETL ([etl.py](../src/ml/data/etl.py)) runs in this order: clean (invalid rows, duplicates from
at-least-once delivery, MAD-winsorised spikes) → regular 1-minute grid → impute (interpolate ≤ 5
min, carry forward ≤ 60 min, drop the rest) → features → targets `y_h = demand[t+h]` →
**temporal** split 70/15/15 with a purge gap of the largest horizon → scaler fitted on train only.
Every stage reports counts, which are logged to MLflow with the run.

Output: an MLflow run (params, metrics per horizon, ETL report, data fingerprint) and a registry
version with alias `candidate`. Training **never** promotes anything.

## 4. Validation gate

`python -m src.ml.validation.run --promote` ([run.py](../src/ml/validation/run.py)) promotes
the candidate to `champion` only if every check passes:

* **Accuracy**: test MAPE under target at every horizon, and the bootstrap upper bound is not far above it.
* **Baselines**: significantly better than seasonal naive and ridge (Diebold-Mariano, p < 0.05).
* **Champion**: not significantly worse than the current champion.
* **Calibration**: bias is small. A model that over-forecasts over-prices.
* **Robustness**: the worst day is close to the average, and time-series CV folds are stable.

The report goes to `validation_report.json` and to the candidate's MLflow run.

## 5. Optimisation and packaging

`python -m src.ml.optimization.run` exports each horizon to ONNX and fuses them into one
all-horizon graph. It also builds an FP16 variant and checks parity with native XGBoost on real
test rows (NaN rows included). It then compares end-to-end MAPE through the ONNX session,
sweeps batch sizes against the 10 ms P99 budget, and picks the fastest variant that stays faithful.

`python -m src.inference.publish --version vN` writes an **immutable** registry version
(local directory or `s3://`): the ONNX model, native boosters (for TreeSHAP), the manifest with
sha256, and the drift references. Publishing never overwrites a version, and the server refuses a
model whose hash does not match its manifest.

## 6. Deployment

The gRPC inference service ([src/inference](../src/inference)) loads versions on demand, as an
LRU that never evicts a version receiving traffic. Rollout is driven by
[rollout.py](../src/inference/rollout.py):

```
idle → canary 5 % → 25 % → 100 % → promoted          (healthy for min_stage_seconds each)
         └──────── unhealthy at any stage ────────→ rolled_back (0 %, reason recorded)
```

The canary is judged on its own traffic: error rate, P99, and **divergence** from the champion
on shadow-scored requests. Traffic is split by a stable hashed key, so one region always lands on
the same model during a rollout. The state lives in Redis with compare-and-set, so every pod
routes the same way. The operator commands are in
[runbooks/model-degradation.md](runbooks/model-degradation.md).

The pricing request path never calls the model. The refresher
([refresher.py](../src/inference/refresher.py)) predicts every 60 s (hot regions) or 300 s
(others) and writes forecasts to Redis with a 180 s TTL. The API reads them, and falls back to
last-known-good, then historical average, then base price ([resilience.md](resilience.md)).

## 7. Monitoring

`python -m src.monitoring.service` ([model_monitor.py](../src/monitoring/model_monitor.py)),
every 20 s:

* **Online accuracy.** Every served forecast is joined to the actual demand of the minute it
  predicted, giving rolling-hour MAPE per version × region × horizon.
* **Prediction drift.** PSI of live 5-minute forecasts against the version's own hold-out forecasts.
* **Feature drift.** The share of model inputs with PSI above the threshold, over a 7-day window.
  Shorter windows report the weekly cycle as drift.

Metrics, alerts and dashboards: [observability.md](observability.md), Grafana *Model
Performance*. Runbook: [runbooks/model-degradation.md](runbooks/model-degradation.md).

## 8. Retraining

When the **champion's** accuracy or drift stays out of bounds for 15 consecutive cycles (5 min),
the monitor sends a retrain request ([retrain.py](../src/monitoring/retrain.py)). A Redis
`SET NX` cooldown (24 h by default) makes sure that happens once, even with several monitor
replicas. The request is a `repository_dispatch` to
[.github/workflows/retrain.yml](../.github/workflows/retrain.yml), which trains, runs the
validation gate, and publishes `rN`. **Nothing reaches traffic automatically**: an operator starts
the canary, and the rollout controller promotes it or rolls it back. A degrading *canary* is a
rollback, not a retrain.

| Trigger | Threshold (default, `MonitorConfig`) | Notes |
|---|---|---|
| Online MAPE | > max(target, 1.5 × validation MAPE), with ≥ 100 pooled samples per horizon | per version × horizon |
| Feature drift | > 30 % of drift-checked inputs with PSI > 0.25 | 7-day window, ≥ 90 % coverage; calendar and location inputs exempt |
| Sustained | 15 cycles × 20 s | blips never retrain |
| Cooldown | `RETRAIN_COOLDOWN_HOURS` = 24 | per champion |
| Manual | anyone with workflow access | `workflow_dispatch` on retrain.yml |
