# Runbook: model serving & model quality

Alerts: `InferenceServiceDown`, `InferenceErrorRateHigh`, `InferenceLatencyHigh`, `ModelInferenceSlow`, `ForecastRefreshStalled` (serving, issue #11) and `ModelAccuracyDegraded`, `ModelRegionAccuracyDegraded`, `PredictionDrift`, `ModelInputDrift`, `RetrainRequested`, `RetrainTriggerFailing`, `ModelMonitorDown` (quality, issue #12).

**What the customer sees.** Pricing never calls the model on the request path. It reads forecasts that the refresher writes to Redis with a 180 s TTL. A serving outage is invisible for 3 minutes. After that, pricing walks down its fallback ladder: last-known-good forecast (≤ 10 min), then the hour-of-week historical average, then the default multiplier. A *quality* problem has no fallback, though: a bad forecast is served as if it were good. That is why accuracy and drift are monitored separately.

## Serving

1. **`InferenceServiceDown` / `ForecastRefreshStalled`.** Check `docker compose --profile inference ps` and the `ml-inference` logs.
   - `ModelIntegrityError`: the ONNX file does not match the manifest sha256. Re-publish the version; never edit files in a published version.
   - `ModelNotFound`: the rollout state names a version that is not in `MODEL_REGISTRY_URI`. Run `python -m src.inference.admin status`, then `set-champion` to a version that exists.
   - Refresher logs `forecast_refresh_skipped missing_groups=[...]`: the features are missing, not the model. See [stale-features.md](stale-features.md).
2. **`InferenceErrorRateHigh`.** Look at the `outcome` label first.
   - `timeout`: the 50 ms budget is exceeded. Look at the queue: `ml_inference_batch_size` near `INFERENCE_MAX_BATCH` means saturation, so add a replica. A CPU-starved container shows the same symptom.
   - `error`: an exception in the model call. If only the canary's `model_version` errors, roll it back: `python -m src.inference.admin rollback --reason "errors"`. The rollout controller also does this by itself when the canary's error rate exceeds its policy.
3. **`InferenceLatencyHigh` without `ModelInferenceSlow`.** The model is fast but requests wait: queueing, batching wait or the event loop. Compare `ml_inference_request_duration_seconds` with `ml_inference_duration_seconds`. With `INFERENCE_OFFLOAD_THREAD=false` (the default), one slow batch blocks the loop. A model with more trees may need the thread offload switched on.
4. **`ModelInferenceSlow`.** The model itself got slower, typically after a new version with deeper or more trees. Compare it with the previous version on the *ML inference* dashboard. Roll back if it breaks the budget.

## Quality

How the monitor measures (`src/monitoring/model_monitor.py`):

- **Online MAPE.** Each served forecast is joined to the observed `booking_count_1min` of the minute it predicts, the same target the model was trained on. This runs per model version × region × horizon over a rolling hour. Minutes with fewer than 1 booking are excluded, the same rule as offline validation. `region_id="_all"` pools all regions, and `ml_model_mape` mirrors that pooled value.
- **Prediction drift.** PSI of the last 7 days of 5-minute forecasts against the version's own forecasts on the training hold-out (`prediction_reference.json` in the version directory). A new version shows no drift for its first ~6 days (the window must be 90% full). The pooled `_all` value drives alerts; per-region values are for diagnosis.
- **Input drift.** PSI of the assembled model inputs against the training inputs (`feature_reference.json`). The alert fires on the *share* of drifted features, because a single feature drifting is the `FeatureDrift` alert's job.

Triage:

1. **Is the monitor alive and does it have data?** `ModelMonitorDown`, or `ml_model_online_samples` near 0, means the alerts are blind. If drift panels are empty, look for `drift_reference_missing` in the monitor logs and backfill with `python -m src.monitoring.reference --version <v>`.
2. **Is it the model or the world?**
   - Accuracy dropped **and** input drift is high: demand behaves differently than in training (new event, holiday, a region launch, an upstream unit change). A retrain on recent data is the fix. Check `FeatureNullRateHigh` / `FeatureOutliersHigh` first, though. A broken upstream feature (all zeros, a unit change) looks exactly like drift and retraining on it makes things worse.
   - Accuracy dropped **without** drift: the relationship changed (a competitor, a pricing change feeding back into demand). Retraining helps if the change persists.
   - Only **one region** (`ModelRegionAccuracyDegraded`): usually a local event or a data problem in that region. Check its feature lag before anything else.
   - Only the **canary** version is bad: this is not a retraining case. The rollout controller rolls it back. Confirm with `python -m src.inference.admin status`.
3. **Retraining.** The monitor requests it automatically for the champion only, after a breach lasts 5 minutes, at most once per `RETRAIN_COOLDOWN_HOURS` (24 h). The cooldown is shared by all replicas through the Redis key `model_monitor:retrain_cooldown`.
   - `RetrainRequested` with `outcome="dry_run"`: no `RETRAIN_WEBHOOK_URL` is configured (local dev). Retrain by hand: `python -m src.ml.pipeline`, then `python -m src.ml.validation.run`, then `python -m src.inference.publish --version vN`, then `python -m src.inference.admin start-canary vN`.
   - `outcome="sent"`: `.github/workflows/retrain.yml` is running. The new model must still pass the validation gates (issue #9) and a canary rollout before it serves traffic. Nothing deploys by itself.
   - `RetrainTriggerFailing`: the webhook rejected the request (expired token, wrong URL). The claim is released, so the monitor retries every 5 minutes. Fix the secret; nothing else is needed.
   - To force a new request inside the cooldown: `redis-cli del model_monitor:retrain_cooldown`.
4. **Until a better model is live**, if the champion's MAPE is far above target (above 30%), consider rolling back to the previous champion: `python -m src.inference.admin rollback-champion --reason "..."`. Pricing guardrails (multiplier caps, issue #13) bound the damage of a bad forecast, but they don't remove it.
