"""Feature quality monitor (issue #7).

Every cycle, for each (region, product):
  * staleness  -- age of each feature group vs its max_staleness (and 'missing' = no row at all)
  * null rate  -- share of expected features that are absent/empty
  * outliers   -- hard range violations (registry min/max) + robust z-score vs the reference
  * drift      -- PSI of the recent value distribution vs the training reference
and publishes everything as Prometheus gauges. Alert rules + the Grafana dashboard consume
those gauges (deployments/observability).
"""

from __future__ import annotations

import time
from collections import defaultdict, deque
from dataclasses import dataclass, field

import numpy as np

from src.common import metrics
from src.common.logging import get_logger
from src.features.quality.drift import PSI_ALERT, FeatureReference, psi
from src.features.registry import FeatureRegistry
from src.features.store import OnlineFeatureStore

log = get_logger(__name__)
ROBUST_Z_LIMIT = 6.0  # |x - median| / (1.4826 * MAD) -- ~6 sigma for normal data
MIN_DRIFT_SAMPLES = 200
BUFFER_SIZE = 5000


@dataclass
class GroupStatus:
    region_id: str
    product_type: str
    group: str
    status: str  # ok | stale | missing
    lag_seconds: float | None


@dataclass
class CycleReport:
    at: float
    groups: list[GroupStatus] = field(default_factory=list)
    null_rates: dict[str, float] = field(default_factory=dict)
    outlier_rates: dict[str, float] = field(default_factory=dict)
    psi: dict[str, float] = field(default_factory=dict)

    @property
    def stale(self) -> list[GroupStatus]:
        return [g for g in self.groups if g.status == "stale"]

    @property
    def missing(self) -> list[GroupStatus]:
        return [g for g in self.groups if g.status == "missing"]

    @property
    def drifted(self) -> list[str]:
        return [f for f, v in self.psi.items() if v > PSI_ALERT]


class FeatureQualityMonitor:
    def __init__(
        self,
        store: OnlineFeatureStore,
        registry: FeatureRegistry,
        keys: list[tuple[str, str]],  # (region_id, product_type)
        reference: dict[str, FeatureReference] | None = None,
        clock=time.time,
        groups: list[str] | None = None,
    ):
        self.store, self.registry, self.keys = store, registry, keys
        self.reference = reference or {}
        self.clock = clock
        self.groups = groups or list(registry.groups)
        self._buffers: dict[str, deque] = defaultdict(lambda: deque(maxlen=BUFFER_SIZE))
        self._seen_labels: set[tuple[str, str, str]] = set()

    def run_cycle(self) -> CycleReport:
        now = self.clock()
        report = CycleReport(at=now)
        values: dict[str, list] = defaultdict(list)  # per feature, this cycle, None = null

        for region, product in self.keys:
            try:
                vec = self.store.read(region, product, self.groups, now_ms=int(now * 1000))
            except Exception as exc:  # noqa: BLE001  Redis unreachable: say so loudly, keep running
                metrics.FEATURE_CHECK_RUNS.labels("redis_error").inc()
                log.error(
                    "feature_read_failed", region_id=region, product_type=product, error=str(exc)
                )
                continue
            missing_all = len(vec.missing_groups) == len(self.groups)
            metrics.FEATURE_MISSING.labels(region, product).set(1 if missing_all else 0)
            for g in self.groups:
                spec = self.registry.groups[g]
                snap = vec.groups.get(g)
                if snap is None:
                    status, lag = "missing", None
                    for f in spec.features:
                        values[f].append(None)
                else:
                    lag = snap.age_seconds or 0.0
                    status = "stale" if lag > spec.max_staleness_seconds else "ok"
                    for f in spec.features:
                        values[f].append(snap.values.get(f))
                report.groups.append(GroupStatus(region, product, g, status, lag))
                labels = (region, product, g)
                self._seen_labels.add(labels)
                # Missing rows are reported as lag = max_staleness+ so panels show red, not a gap.
                metrics.FEATURE_LAG.labels(*labels).set(lag if lag is not None else float("nan"))
                metrics.FEATURE_STALE.labels(*labels).set(0 if status == "ok" else 1)

        self._value_checks(values, report)
        metrics.FEATURE_MONITOR_LAST_RUN.set(now)
        metrics.FEATURE_CHECK_RUNS.labels("ok").inc()
        if report.stale or report.missing:
            log.warning(
                "feature_quality_issue",
                stale=len(report.stale),
                missing=len(report.missing),
                sample=[f"{g.region_id}/{g.group}" for g in (report.stale + report.missing)[:5]],
            )
        return report

    def _value_checks(self, values: dict[str, list], report: CycleReport) -> None:
        for fname, vals in values.items():
            spec = self.registry.feature(fname)
            n = len(vals)
            if not n:
                continue
            present = [v for v in vals if v is not None and np.isfinite(v)]
            null_rate = 1 - len(present) / n
            report.null_rates[fname] = null_rate
            metrics.FEATURE_NULL_RATE.labels(fname).set(null_rate)

            if present:
                arr = np.asarray(present, dtype="float64")
                bad = np.zeros(arr.shape, dtype=bool)
                if spec.min is not None:
                    bad |= arr < spec.min
                if spec.max is not None:
                    bad |= arr > spec.max
                ref = self.reference.get(fname)
                if ref is not None and ref.mad > 0:
                    bad |= np.abs(arr - ref.median) / (1.4826 * ref.mad) > ROBUST_Z_LIMIT
                rate = float(bad.mean())
                self._buffers[fname].extend(present)
            else:
                rate = 0.0
            report.outlier_rates[fname] = rate
            metrics.FEATURE_OUTLIER_RATE.labels(fname).set(rate)

            ref = self.reference.get(fname)
            buf = self._buffers[fname]
            if ref is not None and len(buf) >= MIN_DRIFT_SAMPLES:
                score = psi(ref, buf)
                report.psi[fname] = score
                metrics.FEATURE_DRIFT_PSI.labels(fname).set(score)

    def forget_removed_keys(self, live_keys: set[tuple[str, str]]) -> None:
        """Drop gauge children for regions that no longer exist (avoids ghost 'stale' alerts)."""
        for region, product, group in list(self._seen_labels):
            if (region, product) not in live_keys:
                metrics.FEATURE_LAG.remove(region, product, group)
                metrics.FEATURE_STALE.remove(region, product, group)
                self._seen_labels.discard((region, product, group))
        self.keys = [k for k in self.keys if k in live_keys]
