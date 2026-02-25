"""Experiment configuration storage (PostgreSQL ``ab_test_configs``; in-memory for tests).

Lifecycle: draft -> running <-> paused -> completed. Variants, segment and metrics can only be
edited while draft: changing an arm mid-flight would invalidate the comparison. Two experiments
whose (region x product) targets overlap may not be live at the same time -- a request belongs
to at most one experiment, so effects never mix.
"""

from __future__ import annotations

import json
import secrets
import threading
import time
from dataclasses import asdict

from src.experiments.models import TRANSITIONS, Experiment
from src.pricing.rules import AuditEntry, NotFound, RuleError, VersionConflict

EDITABLE_WHEN_DRAFT = {"name", "variants", "region_ids", "product_types", "traffic_pct", "hypothesis", "metrics", "start_at", "end_at"}  # fmt: skip


class ExperimentError(RuleError):
    pass


def _check_overlap(exp: Experiment, others: list[Experiment]) -> None:
    for o in others:
        if (
            o.experiment_id != exp.experiment_id
            and o.status in ("running", "paused")
            and exp.overlaps(o)
        ):
            raise VersionConflict(
                f"overlaps live experiment '{o.experiment_id}' on the same region/product"
            )


def _completion_time(exp: Experiment, now: float) -> float:
    """Stopping ends the experiment now (or at its planned end if that already passed) -- but
    always strictly after it started, even when stopped within the same clock tick."""
    end = min(exp.end_at or now, now)
    return max(end, (exp.start_at or end) + 0.001)


def _edit(cur: Experiment, changes: dict) -> Experiment:
    bad = set(changes) - EDITABLE_WHEN_DRAFT
    if bad:
        raise ExperimentError(f"cannot change {sorted(bad)}")
    if cur.status != "draft":
        raise ExperimentError("only draft experiments can be edited; create a new one instead")
    try:
        return Experiment.from_dict({**cur.to_dict(), **changes})
    except (TypeError, ValueError, KeyError) as exc:
        raise ExperimentError(str(exc)) from exc


class InMemoryExperimentRepository:
    def __init__(self, clock=time.time):
        self._lock = threading.Lock()
        self._items: dict[str, Experiment] = {}
        self.audit: list[AuditEntry] = []
        self.reports: dict[str, dict] = {}
        self.clock = clock

    def list_experiments(self, statuses: tuple[str, ...] | None = None) -> list[Experiment]:
        with self._lock:
            return [e for e in self._items.values() if statuses is None or e.status in statuses]

    def get(self, experiment_id: str) -> Experiment:
        with self._lock:
            if experiment_id not in self._items:
                raise NotFound(f"experiment {experiment_id} not found")
            return self._items[experiment_id]

    def create(self, exp: Experiment, actor: str) -> Experiment:
        with self._lock:
            if exp.experiment_id in self._items:
                raise VersionConflict(f"experiment {exp.experiment_id} exists")
            exp = exp.with_(status="draft", salt=exp.salt or secrets.token_hex(8), created_by=actor)
            self._items[exp.experiment_id] = exp
            self.audit.append(
                AuditEntry(
                    actor, "create", "experiment", exp.experiment_id, None, exp.to_dict(), None
                )
            )
            return exp

    def update(self, experiment_id: str, changes: dict, actor: str) -> Experiment:
        with self._lock:
            cur = self._items.get(experiment_id)
            if cur is None:
                raise NotFound(f"experiment {experiment_id} not found")
            new = _edit(cur, changes)
            self._items[experiment_id] = new
            self.audit.append(
                AuditEntry(
                    actor, "update", "experiment", experiment_id, cur.to_dict(), new.to_dict(), None
                )
            )
            return new

    def transition(
        self, experiment_id: str, status: str, actor: str, reason: str | None = None
    ) -> Experiment:
        with self._lock:
            cur = self._items.get(experiment_id)
            if cur is None:
                raise NotFound(f"experiment {experiment_id} not found")
            if status not in TRANSITIONS[cur.status]:
                raise ExperimentError(f"cannot go from {cur.status} to {status}")
            new = cur.with_(status=status)
            if status == "running":
                _check_overlap(new, list(self._items.values()))
                if new.start_at is None:
                    new = new.with_(start_at=self.clock())
            if status == "completed":
                new = new.with_(end_at=_completion_time(new, self.clock()))
            self._items[experiment_id] = new
            self.audit.append(
                AuditEntry(
                    actor,
                    "update",
                    "experiment",
                    experiment_id,
                    cur.to_dict(),
                    new.to_dict(),
                    reason,
                )
            )
            return new

    def save_report(self, experiment_id: str, report: dict) -> None:
        with self._lock:
            self.reports[experiment_id] = report


class SqlExperimentRepository:
    """PostgreSQL, SQLAlchemy Core (sync). traffic_split mirrors the variant weights so the
    0001 CHECK (sum = 100) still guards the data; the final report lands in ``metrics.report``."""

    COLS = (
        "experiment_id, name, status, variants, region_ids, product_types, segment, salt, hypothesis,"
        " metrics, extract(epoch FROM start_at) AS start_at, extract(epoch FROM end_at) AS end_at, created_by"
    )

    def __init__(self, engine, clock=time.time):
        self.engine = engine
        self.clock = clock

    @staticmethod
    def _row(row) -> Experiment:
        m = dict(row._mapping)
        seg = m.pop("segment") or {}
        metrics = dict(m.pop("metrics") or {})
        metrics.pop("report", None)
        m["metrics"] = metrics
        m["traffic_pct"] = float(seg.get("traffic_pct", 100.0))
        for k in ("start_at", "end_at"):
            m[k] = float(m[k]) if m[k] is not None else None
        return Experiment.from_dict(m)

    def _values(self, e: Experiment) -> dict:
        return {
            "id": e.experiment_id, "name": e.name, "status": e.status,
            "variants": json.dumps([asdict(v) for v in e.variants]),
            "split": json.dumps({v.name: v.weight for v in e.variants}),
            "regions": list(e.region_ids) if e.region_ids is not None else None,
            "products": list(e.product_types) if e.product_types is not None else None,
            "segment": json.dumps({"traffic_pct": e.traffic_pct}), "salt": e.salt,
            "hypothesis": e.hypothesis, "metrics": json.dumps(e.metrics.to_dict()),
            "start_at": e.start_at, "end_at": e.end_at, "by": e.created_by,
        }  # fmt: skip

    def _audit(self, conn, e: AuditEntry) -> None:
        import sqlalchemy as sa

        conn.execute(
            sa.text(
                "INSERT INTO config_audit (actor, change_type, entity_type, entity_id, before, after, reason)"
                " VALUES (:a, :ct, :et, :eid, CAST(:b AS jsonb), CAST(:af AS jsonb), :r)"
            ),
            {"a": e.actor, "ct": e.change_type, "et": e.entity_type, "eid": e.entity_id,
             "b": json.dumps(e.before) if e.before else None, "af": json.dumps(e.after) if e.after else None,
             "r": e.reason},  # fmt: skip
        )

    def list_experiments(self, statuses: tuple[str, ...] | None = None) -> list[Experiment]:
        import sqlalchemy as sa

        q = f"SELECT {self.COLS} FROM ab_test_configs"  # nosec B608
        params = {}
        if statuses:
            q += " WHERE status = ANY(:st)"
            params["st"] = list(statuses)
        with self.engine.connect() as conn:
            return [self._row(r) for r in conn.execute(sa.text(q + " ORDER BY created_at"), params)]

    def _get(self, conn, experiment_id: str, lock: bool = False) -> Experiment:
        import sqlalchemy as sa

        row = conn.execute(
            sa.text(
                f"SELECT {self.COLS} FROM ab_test_configs WHERE experiment_id = :id"
                + (" FOR UPDATE" if lock else "")
            ),  # nosec B608
            {"id": experiment_id},
        ).first()
        if row is None:
            raise NotFound(f"experiment {experiment_id} not found")
        return self._row(row)

    def get(self, experiment_id: str) -> Experiment:
        with self.engine.connect() as conn:
            return self._get(conn, experiment_id)

    _UPSERT = (
        "INSERT INTO ab_test_configs (experiment_id, name, status, variants, traffic_split, region_ids,"
        " product_types, segment, salt, hypothesis, metrics, start_at, end_at, created_by)"
        " VALUES (:id, :name, :status, CAST(:variants AS jsonb), CAST(:split AS jsonb), :regions, :products,"
        " CAST(:segment AS jsonb), :salt, :hypothesis, CAST(:metrics AS jsonb), to_timestamp(:start_at),"
        " to_timestamp(:end_at), :by)"
    )

    def create(self, exp: Experiment, actor: str) -> Experiment:
        import sqlalchemy as sa

        exp = exp.with_(status="draft", salt=exp.salt or secrets.token_hex(8), created_by=actor)
        try:
            with self.engine.begin() as conn:
                conn.execute(sa.text(self._UPSERT), self._values(exp))
                self._audit(
                    conn,
                    AuditEntry(
                        actor, "create", "experiment", exp.experiment_id, None, exp.to_dict(), None
                    ),
                )
        except sa.exc.IntegrityError as exc:
            raise VersionConflict(f"experiment rejected: {exc.orig}") from exc
        return exp

    def _write(self, conn, e: Experiment) -> None:
        import sqlalchemy as sa

        conn.execute(
            sa.text(
                "UPDATE ab_test_configs SET name=:name, status=:status, variants=CAST(:variants AS jsonb),"
                " traffic_split=CAST(:split AS jsonb), region_ids=:regions, product_types=:products,"
                " segment=CAST(:segment AS jsonb), hypothesis=:hypothesis,"
                " metrics=CAST(:metrics AS jsonb) || jsonb_strip_nulls(jsonb_build_object('report', metrics->'report')),"
                " start_at=to_timestamp(:start_at), end_at=to_timestamp(:end_at), updated_at=now()"
                " WHERE experiment_id=:id"
            ),
            self._values(e),
        )

    def update(self, experiment_id: str, changes: dict, actor: str) -> Experiment:
        with self.engine.begin() as conn:
            cur = self._get(conn, experiment_id, lock=True)
            new = _edit(cur, changes)
            self._write(conn, new)
            self._audit(
                conn,
                AuditEntry(
                    actor, "update", "experiment", experiment_id, cur.to_dict(), new.to_dict(), None
                ),
            )
            return new

    def transition(
        self, experiment_id: str, status: str, actor: str, reason: str | None = None
    ) -> Experiment:
        import sqlalchemy as sa

        with self.engine.begin() as conn:
            # serialise starts: two concurrent starts of overlapping experiments must not both pass
            conn.execute(sa.text("SELECT pg_advisory_xact_lock(hashtext('ab_test_configs.start'))"))
            cur = self._get(conn, experiment_id, lock=True)
            if status not in TRANSITIONS[cur.status]:
                raise ExperimentError(f"cannot go from {cur.status} to {status}")
            new = cur.with_(status=status)
            if status == "running":
                live = [
                    self._row(r)
                    for r in conn.execute(
                        sa.text(
                            f"SELECT {self.COLS} FROM ab_test_configs WHERE status IN ('running','paused')"
                        )  # nosec B608
                    )
                ]
                _check_overlap(new, live)
                if new.start_at is None:
                    new = new.with_(start_at=self.clock())
            if status == "completed":
                new = new.with_(end_at=_completion_time(new, self.clock()))
            self._write(conn, new)
            self._audit(
                conn,
                AuditEntry(
                    actor,
                    "update",
                    "experiment",
                    experiment_id,
                    cur.to_dict(),
                    new.to_dict(),
                    reason,
                ),
            )
            return new

    def save_report(self, experiment_id: str, report: dict) -> None:
        import sqlalchemy as sa

        with self.engine.begin() as conn:
            conn.execute(
                sa.text(
                    "UPDATE ab_test_configs SET metrics = metrics || jsonb_build_object('report', CAST(:r AS jsonb)),"
                    " updated_at = now() WHERE experiment_id = :id"
                ),
                {"r": json.dumps(report, default=str), "id": experiment_id},
            )
