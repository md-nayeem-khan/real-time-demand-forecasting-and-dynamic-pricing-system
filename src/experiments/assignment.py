"""Deterministic experiment assignment (issue #15).

``bucket = sha256(salt : experiment : purpose : subject_hash) mod 10_000``

* deterministic: the same subject always lands in the same arm (no flip-flopping prices)
* independent per experiment: different salts give uncorrelated buckets, so one experiment's
  arms are not systematically the same users as another's
* enrolment and variant use DIFFERENT hashes: raising traffic_pct from 10% to 50% only adds
  users -- nobody already enrolled changes arm
* the subject id arrives already hashed (the API hashes user ids with a keyed HMAC); the raw id
  never reaches this module or the audit trail
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable

from src.common.logging import get_logger
from src.experiments.models import Assignment, Experiment

log = get_logger(__name__)
BUCKETS = 10_000


def bucket(subject_hash: str, salt: str, experiment_id: str, purpose: str) -> int:
    digest = hashlib.sha256(f"{salt}:{experiment_id}:{purpose}:{subject_hash}".encode()).digest()
    return int.from_bytes(digest[:8], "big") % BUCKETS


def choose_variant(exp: Experiment, subject_hash: str) -> str | None:
    """None = not enrolled (outside traffic_pct): the subject gets standard pricing."""
    if (
        bucket(subject_hash, exp.salt, exp.experiment_id, "enrol")
        >= exp.traffic_pct / 100 * BUCKETS
    ):
        return None
    b = bucket(subject_hash, exp.salt, exp.experiment_id, "variant")
    edge = 0.0
    for v in exp.variants:
        edge += v.weight / 100 * BUCKETS
        if b < edge:
            return v.name
    return exp.variants[-1].name  # float rounding at the top edge


class ExperimentAssigner:
    """Holds the running experiments in memory (refreshed from the repository every few
    seconds); ``assign`` is pure CPU on the request path."""

    def __init__(
        self, repo=None, refresh_seconds: float = 5.0, clock: Callable[[], float] = time.time
    ):
        self.repo = repo
        self.refresh_seconds = refresh_seconds
        self.clock = clock
        self.experiments: list[Experiment] = []
        self.loaded_at: float | None = None

    def load(self, experiments: list[Experiment]) -> None:
        self.experiments = [e for e in experiments if e.status == "running"]
        self.loaded_at = self.clock()

    def refresh(self) -> bool:
        if self.repo is None:
            return False
        try:
            self.load(self.repo.list_experiments(statuses=("running",)))
            return True
        except Exception as exc:  # noqa: BLE001 -- keep the last good set
            log.warning("experiment_refresh_failed", error=str(exc)[:200])
            return False

    def maybe_refresh(self) -> None:
        if self.loaded_at is None or self.clock() - self.loaded_at >= self.refresh_seconds:
            self.refresh()

    def assign(
        self, region_id: str, product_type: str, subject_hash: str, now: float
    ) -> Assignment | None:
        for exp in self.experiments:
            if not exp.live(now) or not exp.targets(region_id, product_type):
                continue
            name = choose_variant(exp, subject_hash)
            if name is None:
                return None
            return Assignment(exp.experiment_id, name, dict(exp.variant(name).params))
        return None
