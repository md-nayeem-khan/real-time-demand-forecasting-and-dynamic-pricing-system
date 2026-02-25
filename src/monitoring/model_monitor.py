"""Model performance monitor (issue #12).

Every cycle (default 20 s, so no 1-minute demand window is missed), for each (region, product):

* **online accuracy** -- every served forecast is remembered by the minute it predicts
  (``ForecastRecord.target_minute``). When the feature store's ``demand_1m`` window for that
  minute closes, the observed ``booking_count_1min`` (the training target, see
  src/ml/data/sources.py) is joined to it and the absolute percentage error kept for a rolling
  hour. Published per model version x region x horizon, plus ``region_id="_all"``.
* **prediction drift** -- PSI of the 5-minute forecasts vs the version's own forecasts on the
  training hold-out (``prediction_reference.json``, see reference.py).
* **feature drift** -- PSI of the assembled model inputs (same assembly code as serving) vs the
  training inputs (``feature_reference.json``), reported as the share of drifted features.

Both drift checks compare a rolling **7-day** window. Demand has daily and weekly cycles, so a
shorter window is "drifted" from an all-days reference by the calendar alone: replaying unchanged
data, 4 h windows gave PSI ~5 and a weekend day 0.3-0.65 per region (weekdays ~0.1). Values are kept as hourly counts on
the reference bins (``RollingHistogram``), so memory does not grow with traffic or region count,
and PSI is only published once the window is ``min_drift_coverage`` full. Calendar and location
inputs (``DRIFT_EXEMPT``) are not drift-checked: their distribution is set by the clock and the
region list, not by a change in the world.

Latency and error rates come straight from the inference server's own metrics
(``ml_inference_request_duration_seconds``, ``ml_inference_requests_total{outcome}``) and are
alerted on in Prometheus; this process does not re-measure them.

Retraining is requested (retrain.py) only for the CHAMPION and only when a breach is sustained for
``sustain_cycles`` consecutive cycles: a canary that degrades is the rollout controller's job
(automatic rollback, issue #11), not a reason to retrain.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import time
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

from src.common import metrics
from src.common.logging import get_logger
from src.features.engineering import assemble_online_features
from src.features.quality.drift import PSI_ALERT, FeatureReference, load_profile, psi_from_counts
from src.features.regions import RegionMeta
from src.forecast.store import ForecastRecord, ForecastStore
from src.ml.config import HORIZONS_MIN, MIN_ACTUAL_FOR_MAPE, TARGET_MAPE
from src.monitoring.reference import (
    ALL_REGIONS,
    FEATURE_REFERENCE,
    PREDICTION_REFERENCE,
    REFERENCE_HORIZON,
)
from src.monitoring.retrain import RetrainRequest, RetrainTrigger

log = get_logger(__name__)

ACTUAL_FEATURE = "booking_count_1min"
ACTUAL_GROUP = "demand_1m"
DRIFT_EXEMPT = frozenset(
    {
        "hour_of_day", "minute_of_hour", "day_of_week", "is_weekend", "is_peak_hour",
        "is_holiday", "hour_sin", "hour_cos", "dow_sin", "dow_cos",
        "latitude", "longitude", "region_tier", "utc_offset_hours",
    }
)  # fmt: skip


@dataclass(frozen=True)
class MonitorConfig:
    accuracy_window_minutes: int = 60
    pending_grace_minutes: int = 5  # actual never arrived (outage): forget the forecast
    min_samples: int = 30  # per (version, region, horizon) before a MAPE gauge is published
    min_pooled_samples: int = 100  # per (version, horizon) before it can trigger retraining
    degradation_factor: float = 1.5  # online MAPE > max(target, factor x validation MAPE)
    drift_window_seconds: float = 7 * 24 * 3600  # a full weekly cycle (weekends are ~15% lower)
    drift_bucket_seconds: float = 3600
    min_drift_coverage: float = 0.9  # share of the window observed before PSI is published
    min_prediction_samples: int = 1000  # per region per window (2016/week at a 300 s refresh)
    min_feature_samples: int = 5000  # per feature per window, all regions pooled
    version_idle_seconds: float = 900  # a version not served for this long stops collecting inputs
    drift_share_alert: float = 0.30  # share of model inputs with PSI > 0.25
    sustain_cycles: int = 15  # x 20 s = 5 min of continuous breach


# ------------------------------------------------------------------------------------ accuracy
class OnlineAccuracy:
    def __init__(self, horizons: list[int], window_minutes: int = 60, grace_minutes: int = 5):
        self.horizons = horizons
        self.window = window_minutes
        self.grace = grace_minutes
        # (region, product, horizon, target_minute) -> (forecast, model_version)
        self.pending: dict[tuple[str, str, int, int], tuple[float, str]] = {}
        # (model_version, region, horizon) -> deque[(target_minute, ape)]
        self.errors: dict[tuple[str, str, int], deque] = defaultdict(deque)

    def add_forecast(self, rec: ForecastRecord) -> None:
        m = rec.target_minute()
        if m is not None:
            self.pending[(rec.region_id, rec.product_type, rec.horizon_minutes, m)] = (
                rec.demand,
                rec.model_version,
            )

    def add_actual(self, region: str, product: str, minute: int, actual: float) -> int:
        joined = 0
        for h in self.horizons:
            hit = self.pending.pop((region, product, h, minute), None)
            if hit is None:
                continue
            pred, version = hit
            if actual >= MIN_ACTUAL_FOR_MAPE:  # same exclusion rule as offline MAPE
                self.errors[(version, region, h)].append((minute, abs(actual - pred) / actual))
                joined += 1
        return joined

    def expire(self, now_minute: int) -> None:
        cutoff = now_minute - 1 - self.grace
        for k in [k for k in self.pending if k[3] < cutoff]:
            del self.pending[k]
        oldest = now_minute - self.window
        for k, q in list(self.errors.items()):
            while q and q[0][0] < oldest:
                q.popleft()
            if not q:
                del self.errors[k]

    def by_region(self) -> dict[tuple[str, str, int], tuple[float, int]]:
        return {k: (sum(e for _, e in q) / len(q), len(q)) for k, q in self.errors.items() if q}

    def pooled(self) -> dict[tuple[str, int], tuple[float, int]]:
        acc: dict[tuple[str, int], list[float]] = defaultdict(list)
        for (version, _, h), q in self.errors.items():
            acc[(version, h)].extend(e for _, e in q)
        return {k: (sum(v) / len(v), len(v)) for k, v in acc.items() if v}


# ------------------------------------------------------------------------------------ drift
class RollingHistogram:
    """Counts per reference bin, in time buckets, over a rolling window."""

    def __init__(self, ref: FeatureReference, window_seconds: float, bucket_seconds: float):
        self.ref = ref
        self.edges = np.asarray(ref.edges, dtype="float64")
        self.window = window_seconds
        self.bucket = bucket_seconds
        self.buckets: deque[tuple[int, np.ndarray]] = deque()
        self.first_ts: float | None = None

    def add(self, value: float, ts: float) -> None:
        b = int(ts // self.bucket)
        if not self.buckets or b > self.buckets[-1][0]:
            self.buckets.append((b, np.zeros(len(self.ref.proportions), dtype=np.int64)))
        self.buckets[-1][1][np.searchsorted(self.edges, value, side="right")] += 1
        if self.first_ts is None:
            self.first_ts = ts

    def prune(self, now: float) -> None:
        oldest = int((now - self.window) // self.bucket)
        while self.buckets and self.buckets[0][0] < oldest:
            self.buckets.popleft()

    @property
    def n(self) -> int:
        return int(sum(c.sum() for _, c in self.buckets))

    def coverage(self, now: float) -> float:
        if self.first_ts is None or not self.buckets:
            return 0.0
        return min(1.0, (now - self.first_ts) / self.window)

    def psi(self) -> float:
        return psi_from_counts(self.ref, sum(c for _, c in self.buckets))


# ------------------------------------------------------------------------------------ references
@dataclass
class VersionReference:
    predictions: dict[str, FeatureReference] = field(default_factory=dict)  # region | _all
    features: dict[str, FeatureReference] = field(default_factory=dict)
    val_mape: dict[int, float] = field(default_factory=dict)


class ReferenceCache:
    """Per-version drift references + validation MAPE, read from the model registry once."""

    def __init__(self, source):  # src.inference.model_store.ArtifactSource
        self.source = source
        self._cache: dict[str, VersionReference] = {}

    def get(self, version: str) -> VersionReference:
        if version not in self._cache:
            ref = VersionReference()
            try:
                d = Path(self.source.fetch(version))
                ref.predictions = load_profile(d / PREDICTION_REFERENCE)
                ref.features = load_profile(d / FEATURE_REFERENCE)
                manifest = json.loads((d / "manifest.json").read_text("utf-8"))
                ref.val_mape = {
                    int(h): float(v) for h, v in (manifest.get("val_mape") or {}).items()
                }
            except Exception as exc:  # noqa: BLE001 -- accuracy still works without references
                log.warning("model_reference_unavailable", model_version=version, error=str(exc))
            if not ref.predictions or not ref.features:
                log.warning(
                    "drift_reference_missing",
                    model_version=version,
                    prediction=bool(ref.predictions),
                    features=bool(ref.features),
                    hint=f"python -m src.monitoring.reference --version {version}",
                )
            self._cache[version] = ref
        return self._cache[version]


# ------------------------------------------------------------------------------------ monitor
@dataclass
class MonitorReport:
    at: float
    actuals_joined: int = 0
    forecasts_seen: int = 0
    read_errors: int = 0
    champion: str | None = None
    mape: dict[tuple[str, str, int], float] = field(default_factory=dict)  # version, region, h
    pooled_mape: dict[tuple[str, int], float] = field(default_factory=dict)
    pooled_samples: dict[tuple[str, int], int] = field(default_factory=dict)
    prediction_psi: dict[tuple[str, str], float] = field(default_factory=dict)
    feature_drift_share: dict[str, float] = field(default_factory=dict)
    drifted_features: dict[str, list[str]] = field(default_factory=dict)
    breaches: dict[str, dict] = field(default_factory=dict)  # reason -> detail
    retrain: str | None = None  # outcome when a request was attempted this cycle


class ModelMonitor:
    def __init__(
        self,
        feature_store,  # src.features.store.OnlineFeatureStore (sync)
        forecast_store: ForecastStore,
        regions: list[RegionMeta],
        product_types: list[str],
        references: ReferenceCache,
        trigger: RetrainTrigger | None = None,
        cfg: MonitorConfig | None = None,
        horizons: list[int] | None = None,
        clock=time.time,
    ):
        self.features = feature_store
        self.forecasts = forecast_store
        self.keys = [(r, p) for r in regions for p in product_types]
        self.refs = references
        self.trigger = trigger
        self.cfg = cfg or MonitorConfig()
        self.horizons = horizons or list(HORIZONS_MIN)
        self.clock = clock
        self.accuracy = OnlineAccuracy(
            self.horizons, self.cfg.accuracy_window_minutes, self.cfg.pending_grace_minutes
        )
        # (version, region | _all) and (version, feature) -> rolling counts on the reference bins
        self.prediction_hists: dict[tuple[str, str], RollingHistogram] = {}
        self.feature_hists: dict[tuple[str, str], RollingHistogram] = {}
        self._served: dict[str, float] = {}  # model version -> last time a forecast of it was seen
        self._last_window: dict[tuple[str, str], int] = {}
        self._last_forecast: dict[tuple[str, str], int] = {}
        self._streak: Counter[str] = Counter()
        self._published: dict[object, set[tuple]] = defaultdict(set)

    # ---------------------------------------------------------------------------- collection
    async def _collect(
        self, meta: RegionMeta, product: str, now: float, report: MonitorReport, champions: Counter
    ):
        region = meta.region_id
        try:
            vec = await asyncio.to_thread(
                self.features.read, region, product, None, int(now * 1000)
            )
            records = await self.forecasts.get_many(region, product, self.horizons)
        except Exception as exc:  # noqa: BLE001 -- one key failing never blinds the rest
            report.read_errors += 1
            log.error(
                "model_monitor_read_failed", region_id=region, product_type=product, error=str(exc)
            )
            return
        for rec in records:
            report.forecasts_seen += 1
            self.accuracy.add_forecast(rec)
            if rec.variant == "champion":
                champions[rec.model_version] += 1
            self._served[rec.model_version] = now
            if (
                rec.horizon_minutes == REFERENCE_HORIZON
                and self._last_forecast.get((region, product)) != rec.computed_at_ms
            ):
                self._last_forecast[(region, product)] = rec.computed_at_ms
                ref = self.refs.get(rec.model_version).predictions
                for scope in (region, ALL_REGIONS):
                    h = self._hist(
                        self.prediction_hists,
                        (rec.model_version, scope),
                        ref.get(scope) or ref.get(ALL_REGIONS),
                    )
                    if h is not None:
                        h.add(rec.demand, now)

        snap = vec.groups.get(ACTUAL_GROUP)
        if snap is None or snap.window_end_ms is None:
            return
        if self._last_window.get((region, product)) == snap.window_end_ms:
            return  # this minute was already processed by an earlier cycle
        self._last_window[(region, product)] = snap.window_end_ms
        actual = snap.values.get(ACTUAL_FEATURE)
        if actual is not None:
            minute = snap.window_end_ms // 60_000 - 1
            report.actuals_joined += self.accuracy.add_actual(
                region, product, minute, float(actual)
            )
        # One sample of model inputs per closed minute, assembled exactly as the refresher does,
        # binned against the reference of every version currently serving.
        feats = assemble_online_features(vec.flat(), meta, datetime.fromtimestamp(now, UTC))
        versions = [v for v, t in self._served.items() if now - t <= self.cfg.version_idle_seconds]
        for f, v in feats.items():
            if (
                f in DRIFT_EXEMPT
                or v is None
                or not isinstance(v, (int, float))
                or not math.isfinite(v)
            ):
                continue
            for version in versions:
                h = self._hist(
                    self.feature_hists, (version, f), self.refs.get(version).features.get(f)
                )
                if h is not None:
                    h.add(float(v), now)

    def _hist(
        self, store: dict, key: tuple[str, str], ref: FeatureReference | None
    ) -> RollingHistogram | None:
        h = store.get(key)
        if h is None and ref is not None:
            h = store[key] = RollingHistogram(
                ref, self.cfg.drift_window_seconds, self.cfg.drift_bucket_seconds
            )
        return h

    # ---------------------------------------------------------------------------- evaluation
    def _publish(self, report: MonitorReport) -> None:
        live: dict[object, set[tuple]] = defaultdict(set)  # gauge -> label sets set this cycle

        def put(gauge, labels: tuple, value: float) -> None:
            gauge.labels(*labels).set(value)
            live[gauge].add(labels)

        for (version, region, h), (mape, n) in self.accuracy.by_region().items():
            if n >= self.cfg.min_samples:
                report.mape[(version, region, h)] = mape
                put(metrics.MODEL_ONLINE_MAPE, (version, region, str(h)), mape)
                put(metrics.MODEL_ONLINE_SAMPLES, (version, region, str(h)), n)
        for (version, h), (mape, n) in self.accuracy.pooled().items():
            report.pooled_mape[(version, h)] = mape
            report.pooled_samples[(version, h)] = n
            if n >= self.cfg.min_samples:
                put(metrics.MODEL_ONLINE_MAPE, (version, ALL_REGIONS, str(h)), mape)
                put(metrics.MODEL_ONLINE_SAMPLES, (version, ALL_REGIONS, str(h)), n)
                put(metrics.MODEL_MAPE, (version, str(h)), mape)  # feeds ModelAccuracyDegraded

        now = report.at
        for store in (self.prediction_hists, self.feature_hists):
            for key, h in list(store.items()):
                h.prune(now)
                if not h.buckets:  # nothing left in the window: the version / region went away
                    del store[key]

        def ready(h: RollingHistogram, min_n: int) -> bool:
            return h.coverage(now) >= self.cfg.min_drift_coverage and h.n >= min_n

        for (version, scope), h in self.prediction_hists.items():
            if ready(h, self.cfg.min_prediction_samples):
                report.prediction_psi[(version, scope)] = v = h.psi()
                put(metrics.PREDICTION_DRIFT, (version, scope), v)

        scores: dict[str, dict[str, float]] = defaultdict(dict)
        for (version, f), h in self.feature_hists.items():
            if ready(h, self.cfg.min_feature_samples):
                scores[version][f] = h.psi()
        for version, s in scores.items():
            drifted = sorted(f for f, v in s.items() if v > PSI_ALERT)
            report.feature_drift_share[version] = share = len(drifted) / len(s)
            report.drifted_features[version] = drifted
            put(metrics.FEATURE_DRIFT_SHARE, (version,), share)

        # A version that stopped serving must not keep a frozen gauge (alerts would never resolve).
        for gauge in (
            metrics.MODEL_ONLINE_MAPE,
            metrics.MODEL_ONLINE_SAMPLES,
            metrics.MODEL_MAPE,
            metrics.PREDICTION_DRIFT,
            metrics.FEATURE_DRIFT_SHARE,
        ):
            for labels in self._published[gauge] - live[gauge]:
                with contextlib.suppress(KeyError):
                    gauge.remove(*labels)
            self._published[gauge] = live[gauge]

    def _breaches(self, report: MonitorReport) -> dict[str, dict]:
        champ = report.champion
        if champ is None:
            return {}
        out: dict[str, dict] = {}
        val = self.refs.get(champ).val_mape
        bad = {}
        for (version, h), mape in report.pooled_mape.items():
            n = report.pooled_samples[(version, h)]
            limit = max(TARGET_MAPE, self.cfg.degradation_factor * val.get(h, 0.0))
            if version == champ and n >= self.cfg.min_pooled_samples and mape > limit:
                bad[h] = {"online_mape": round(mape, 4), "limit": round(limit, 4), "samples": n}
        if bad:
            out["accuracy"] = {"horizons": bad}
        share = report.feature_drift_share.get(champ)
        if share is not None and share >= self.cfg.drift_share_alert:
            out["feature_drift"] = {
                "share": round(share, 3),
                "features": report.drifted_features[champ][:10],
            }
        p = report.prediction_psi.get((champ, ALL_REGIONS))
        if p is not None and p > PSI_ALERT:
            out["prediction_drift"] = {"psi": round(p, 3)}
        return out

    async def run_cycle(self, now: float | None = None) -> MonitorReport:
        now = now if now is not None else self.clock()
        report = MonitorReport(at=now)
        champions: Counter[str] = Counter()
        await asyncio.gather(*(self._collect(m, p, now, report, champions) for m, p in self.keys))
        self.accuracy.expire(int(now // 60))
        report.champion = champions.most_common(1)[0][0] if champions else None
        self._publish(report)

        report.breaches = self._breaches(report)
        for reason in ("accuracy", "feature_drift", "prediction_drift"):
            self._streak[reason] = self._streak[reason] + 1 if reason in report.breaches else 0
        due = [
            r
            for r in report.breaches
            if self._streak[r] >= self.cfg.sustain_cycles
            and (self._streak[r] - self.cfg.sustain_cycles) % self.cfg.sustain_cycles == 0
        ]
        if due and self.trigger is not None and report.champion:
            reason = due[0]  # accuracy first: it is what the business actually feels
            report.retrain = await self.trigger.fire(
                RetrainRequest(reason, report.champion, {k: report.breaches[k] for k in due}, now)
            )
        for reason, detail in report.breaches.items():
            log.warning(
                "model_degradation",
                reason=reason,
                model_version=report.champion,
                streak=self._streak[reason],
                **detail,
            )
        metrics.MODEL_MONITOR_LAST_RUN.set(now)
        return report
