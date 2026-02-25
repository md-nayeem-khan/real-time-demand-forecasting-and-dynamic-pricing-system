"""Pricing rule storage and the in-pod rule cache (issue #13, FR-9).

* ``RuleRepository`` -- CRUD with optimistic concurrency (``expected_version``), full version
  history and an audit row per change. Two implementations with one contract (tested against
  both): ``SqlRuleRepository`` (PostgreSQL, migration 0002) and ``InMemoryRuleRepository``
  (tests, local runs without a database).
* ``RuleCache`` -- what the pricing hot path reads. Rules change rarely, so every pod keeps them
  in memory and the request path never touches PostgreSQL. Freshness:
    - full reload every ``refresh_seconds`` (30 s), guarded by the ``database`` breaker;
    - a shared change counter (Redis ``pricing:config_version``) polled every second, bumped by
      every admin change: overrides / kill switches reach every pod in ~1 s (FR-9: < 5 s);
    - on a failed reload the last good snapshot keeps serving (degradation policy); a pod that
      never loaded anything serves ``config/pricing/default_rules.yaml``, flagged degraded.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import json
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Protocol

import yaml

from src.common import metrics
from src.common.logging import get_logger
from src.pricing.models import AlgorithmParams, Override, PricingRule, SeasonalAdjustment

log = get_logger(__name__)
DEFAULT_RULES_FILE = (
    Path(__file__).resolve().parents[2] / "config" / "pricing" / "default_rules.yaml"
)
CONFIG_VERSION_KEY = "pricing:config_version"
OVERRIDE_TTL_SECONDS = 24 * 3600


class RuleError(Exception):
    status = 400


class NotFound(RuleError):
    status = 404


class VersionConflict(RuleError):
    status = 409


class Forbidden(RuleError):
    status = 403


@dataclass(frozen=True)
class AuditEntry:
    actor: str
    change_type: str  # create | update | delete | override | rollback
    entity_type: str
    entity_id: str
    before: dict | None
    after: dict | None
    reason: str | None
    approver: str | None = None
    at: float = field(default_factory=time.time)


class RuleRepository(Protocol):
    def list_rules(self, include_deleted: bool = False) -> list[PricingRule]: ...
    def get_rule(self, rule_id: int) -> PricingRule: ...
    def create_rule(
        self, rule: PricingRule, actor: str, reason: str | None = None
    ) -> PricingRule: ...
    def update_rule(
        self,
        rule_id: int,
        changes: dict,
        expected_version: int,
        actor: str,
        reason: str | None = None,
    ) -> PricingRule: ...
    def delete_rule(
        self, rule_id: int, expected_version: int, actor: str, reason: str | None = None
    ) -> None: ...
    def rule_history(self, rule_id: int) -> list[dict]: ...
    def list_seasonal(self) -> list[SeasonalAdjustment]: ...
    def create_seasonal(self, adj: SeasonalAdjustment, actor: str) -> SeasonalAdjustment: ...
    def delete_seasonal(self, adj_id: int, actor: str) -> None: ...
    def list_overrides(
        self, live_only: bool = True, now: float | None = None
    ) -> list[Override]: ...
    def create_override(self, ov: Override) -> Override: ...
    def approve_override(self, override_id: str, approver: str) -> Override: ...
    def revoke_override(self, override_id: str, actor: str, reason: str) -> Override: ...


def _apply_changes(rule: PricingRule, changes: dict) -> PricingRule:
    forbidden = set(changes) & {"id", "version", "region_id", "product_type", "created_by"}
    if forbidden:
        raise RuleError(f"cannot change {sorted(forbidden)}")
    d = rule.to_dict()
    for k, v in changes.items():
        if k == "params":
            merged = {**d["params"], **(v or {})}
            d["params"] = merged
        else:
            d[k] = v
    try:
        return PricingRule.from_dict(d)
    except (TypeError, ValueError) as exc:
        raise RuleError(str(exc)) from exc


def new_override(
    scope: str,
    kind: str,
    reason: str,
    requested_by: str,
    *,
    region_id: str | None = None,
    product_type: str | None = None,
    multiplier: float | None = None,
    ttl_seconds: float = OVERRIDE_TTL_SECONDS,
    now: float | None = None,
) -> Override:
    """Global overrides start ``pending``: a second person must approve (two-person rule)."""
    now = now or time.time()
    if not 60 <= ttl_seconds <= 7 * 24 * 3600:
        raise RuleError("override TTL must be between 1 minute and 7 days")
    try:
        return Override(
            id=str(uuid.uuid4()),
            scope=scope,
            kind=kind,
            reason=reason,
            requested_by=requested_by,
            expires_at=now + ttl_seconds,
            region_id=region_id,
            product_type=product_type,
            multiplier=multiplier,
            status="pending" if scope == "global" else "active",
            created_at=now,
        )
    except ValueError as exc:
        raise RuleError(str(exc)) from exc


# ------------------------------------------------------------------------------------ in memory
class InMemoryRuleRepository:
    def __init__(
        self, rules: list[PricingRule] | None = None, clock: Callable[[], float] = time.time
    ):
        self._lock = threading.Lock()
        self._rules: dict[int, PricingRule] = {}
        self._deleted: set[int] = set()
        self._history: dict[int, list[dict]] = {}
        self._seasonal: dict[int, SeasonalAdjustment] = {}
        self._overrides: dict[str, Override] = {}
        self._next = 1
        self.audit: list[AuditEntry] = []
        self.clock = clock
        for r in rules or []:
            self.create_rule(r, r.created_by)

    def _version(self, rule: PricingRule, change: str, actor: str, reason: str | None) -> None:
        self._history.setdefault(rule.id, []).append(
            {"version": rule.version, "snapshot": rule.to_dict(), "change_type": change,
             "changed_by": actor, "reason": reason, "changed_at": self.clock()}  # fmt: skip
        )

    def list_rules(self, include_deleted: bool = False) -> list[PricingRule]:
        with self._lock:
            return [r for i, r in self._rules.items() if include_deleted or i not in self._deleted]

    def get_rule(self, rule_id: int) -> PricingRule:
        with self._lock:
            if rule_id not in self._rules or rule_id in self._deleted:
                raise NotFound(f"rule {rule_id} not found")
            return self._rules[rule_id]

    def create_rule(self, rule: PricingRule, actor: str, reason: str | None = None) -> PricingRule:
        with self._lock:
            for i, r in self._rules.items():
                if i not in self._deleted and (r.region_id, r.product_type, r.effective_date) == (
                    rule.region_id, rule.product_type, rule.effective_date,
                ):  # fmt: skip
                    raise VersionConflict("a rule for this region/product/effective_date exists")
            rule = replace(rule, id=self._next, version=1, created_by=actor, updated_by=actor)
            self._next += 1
            self._rules[rule.id] = rule
            self._version(rule, "create", actor, reason)
            self.audit.append(
                AuditEntry(
                    actor, "create", "pricing_rule", str(rule.id), None, rule.to_dict(), reason
                )
            )
            return rule

    def update_rule(self, rule_id, changes, expected_version, actor, reason=None) -> PricingRule:
        with self._lock:
            cur = self._rules.get(rule_id)
            if cur is None or rule_id in self._deleted:
                raise NotFound(f"rule {rule_id} not found")
            if cur.version != expected_version:
                raise VersionConflict(
                    f"rule {rule_id} is at version {cur.version}, not {expected_version}"
                )
            new = replace(
                _apply_changes(cur, changes), id=rule_id, version=cur.version + 1, updated_by=actor
            )
            self._rules[rule_id] = new
            self._version(new, "update", actor, reason)
            self.audit.append(
                AuditEntry(
                    actor,
                    "update",
                    "pricing_rule",
                    str(rule_id),
                    cur.to_dict(),
                    new.to_dict(),
                    reason,
                )
            )
            return new

    def delete_rule(self, rule_id, expected_version, actor, reason=None) -> None:
        with self._lock:
            cur = self._rules.get(rule_id)
            if cur is None or rule_id in self._deleted:
                raise NotFound(f"rule {rule_id} not found")
            if cur.version != expected_version:
                raise VersionConflict(
                    f"rule {rule_id} is at version {cur.version}, not {expected_version}"
                )
            self._deleted.add(rule_id)
            gone = replace(cur, version=cur.version + 1, updated_by=actor)
            self._rules[rule_id] = gone
            self._version(gone, "delete", actor, reason)
            self.audit.append(
                AuditEntry(
                    actor, "delete", "pricing_rule", str(rule_id), cur.to_dict(), None, reason
                )
            )

    def rule_history(self, rule_id: int) -> list[dict]:
        with self._lock:
            if rule_id not in self._history:
                raise NotFound(f"rule {rule_id} not found")
            return copy.deepcopy(self._history[rule_id])

    def list_seasonal(self) -> list[SeasonalAdjustment]:
        with self._lock:
            return [a for a in self._seasonal.values() if a.active]

    def create_seasonal(self, adj: SeasonalAdjustment, actor: str) -> SeasonalAdjustment:
        with self._lock:
            adj = replace(adj, id=self._next)
            self._next += 1
            self._seasonal[adj.id] = adj
            self.audit.append(
                AuditEntry(
                    actor,
                    "create",
                    "seasonal_adjustment",
                    str(adj.id),
                    None,
                    _seasonal_dict(adj),
                    None,
                )
            )
            return adj

    def delete_seasonal(self, adj_id: int, actor: str) -> None:
        with self._lock:
            adj = self._seasonal.get(adj_id)
            if adj is None or not adj.active:
                raise NotFound(f"seasonal adjustment {adj_id} not found")
            self._seasonal[adj_id] = replace(adj, active=False, version=adj.version + 1)
            self.audit.append(
                AuditEntry(
                    actor,
                    "delete",
                    "seasonal_adjustment",
                    str(adj_id),
                    _seasonal_dict(adj),
                    None,
                    None,
                )
            )

    def list_overrides(self, live_only: bool = True, now: float | None = None) -> list[Override]:
        now = now if now is not None else self.clock()
        with self._lock:
            return [o for o in self._overrides.values() if not live_only or o.live(now)]

    def create_override(self, ov: Override) -> Override:
        with self._lock:
            self._overrides[ov.id] = ov
            self.audit.append(
                AuditEntry(
                    ov.requested_by,
                    "override",
                    "pricing_override",
                    ov.id,
                    None,
                    _ov_dict(ov),
                    ov.reason,
                )
            )
            return ov

    def approve_override(self, override_id: str, approver: str) -> Override:
        with self._lock:
            ov = self._overrides.get(override_id)
            if ov is None:
                raise NotFound(f"override {override_id} not found")
            if ov.status != "pending":
                raise RuleError(f"override is {ov.status}, not pending")
            if approver == ov.requested_by:
                raise Forbidden("two-person rule: the requester cannot approve their own override")
            new = replace(ov, status="active", approved_by=approver)
            self._overrides[override_id] = new
            self.audit.append(
                AuditEntry(
                    approver,
                    "override",
                    "pricing_override",
                    ov.id,
                    _ov_dict(ov),
                    _ov_dict(new),
                    "approved",
                    approver,
                )
            )
            return new

    def revoke_override(self, override_id: str, actor: str, reason: str) -> Override:
        with self._lock:
            ov = self._overrides.get(override_id)
            if ov is None:
                raise NotFound(f"override {override_id} not found")
            new = replace(ov, status="revoked")
            self._overrides[override_id] = new
            self.audit.append(
                AuditEntry(
                    actor,
                    "rollback",
                    "pricing_override",
                    ov.id,
                    _ov_dict(ov),
                    _ov_dict(new),
                    reason,
                )
            )
            return new


def _seasonal_dict(a: SeasonalAdjustment) -> dict:
    d = {k: getattr(a, k) for k in a.__dataclass_fields__}
    d["start_date"], d["end_date"] = a.start_date.isoformat(), a.end_date.isoformat()
    d["days_of_week"] = list(a.days_of_week) if a.days_of_week is not None else None
    return d


def _ov_dict(o: Override) -> dict:
    return {k: getattr(o, k) for k in o.__dataclass_fields__}


# ------------------------------------------------------------------------------------ PostgreSQL
_RULE_COLS = (
    "id, region_id, product_type, base_price, min_multiplier, max_multiplier, regulatory_cap,"
    " min_price, max_price, rounding_increment, currency, params, weights, effective_date,"
    " expires_date, version, created_by, updated_by"
)


class SqlRuleRepository:
    """PostgreSQL (SQLAlchemy Core, sync: call from a worker thread). Every write is one
    transaction: row change + version snapshot + config_audit row, or nothing."""

    def __init__(self, engine):
        self.engine = engine

    @staticmethod
    def _rule(row) -> PricingRule:
        m = dict(row._mapping)
        params = dict(m.pop("params") or {})
        weights = m.pop("weights") or {}
        if weights and "weights" not in params:
            params["weights"] = weights  # 0001 kept weights in their own column
        m["params"] = params
        return PricingRule.from_dict(m)

    def _audit(self, conn, e: AuditEntry) -> None:
        import sqlalchemy as sa

        conn.execute(
            sa.text(
                "INSERT INTO config_audit (actor, change_type, entity_type, entity_id, approver,"
                " before, after, reason) VALUES (:actor, :ct, :et, :eid, :approver,"
                " CAST(:before AS jsonb), CAST(:after AS jsonb), :reason)"
            ),
            {
                "actor": e.actor, "ct": e.change_type, "et": e.entity_type, "eid": e.entity_id,
                "approver": e.approver, "before": json.dumps(e.before, default=str) if e.before else None,
                "after": json.dumps(e.after, default=str) if e.after else None, "reason": e.reason,
            },  # fmt: skip
        )

    def _snapshot(
        self, conn, rule: PricingRule, change: str, actor: str, reason: str | None
    ) -> None:
        import sqlalchemy as sa

        conn.execute(
            sa.text(
                "INSERT INTO pricing_rule_versions (rule_id, version, snapshot, change_type, changed_by, reason)"
                " VALUES (:id, :v, CAST(:s AS jsonb), :ct, :by, :reason)"
            ),
            {
                "id": rule.id,
                "v": rule.version,
                "s": json.dumps(rule.to_dict()),
                "ct": change,
                "by": actor,
                "reason": reason,
            },
        )

    def list_rules(self, include_deleted: bool = False) -> list[PricingRule]:
        import sqlalchemy as sa

        where = "" if include_deleted else " WHERE deleted_at IS NULL"
        with self.engine.connect() as conn:
            rows = conn.execute(
                sa.text(f"SELECT {_RULE_COLS} FROM pricing_rules{where} ORDER BY id")
            )  # nosec B608
            return [self._rule(r) for r in rows]

    def get_rule(self, rule_id: int) -> PricingRule:
        import sqlalchemy as sa

        with self.engine.connect() as conn:
            row = conn.execute(
                sa.text(
                    f"SELECT {_RULE_COLS} FROM pricing_rules WHERE id = :id AND deleted_at IS NULL"
                ),  # nosec B608
                {"id": rule_id},
            ).first()
        if row is None:
            raise NotFound(f"rule {rule_id} not found")
        return self._rule(row)

    def _write_values(self, r: PricingRule) -> dict:
        return {
            "region_id": r.region_id, "product_type": r.product_type, "base_price": r.base_price,
            "min_multiplier": r.min_multiplier, "max_multiplier": r.max_multiplier,
            "regulatory_cap": r.regulatory_cap, "min_price": r.min_price, "max_price": r.max_price,
            "rounding_increment": r.rounding_increment, "currency": r.currency,
            "params": json.dumps(r.params.to_dict()), "weights": json.dumps(r.params.weights),
            "effective_date": r.effective_date, "expires_date": r.expires_date,
        }  # fmt: skip

    def create_rule(self, rule: PricingRule, actor: str, reason: str | None = None) -> PricingRule:
        import sqlalchemy as sa

        v = self._write_values(rule) | {"by": actor}
        try:
            with self.engine.begin() as conn:
                rid = conn.execute(
                    sa.text(
                        "INSERT INTO pricing_rules (region_id, product_type, base_price, min_multiplier,"
                        " max_multiplier, regulatory_cap, min_price, max_price, rounding_increment, currency,"
                        " params, weights, effective_date, expires_date, version, created_by, updated_by)"
                        " VALUES (:region_id, :product_type, :base_price, :min_multiplier, :max_multiplier,"
                        " :regulatory_cap, :min_price, :max_price, :rounding_increment, :currency,"
                        " CAST(:params AS jsonb), CAST(:weights AS jsonb), :effective_date, :expires_date, 1, :by, :by)"
                        " RETURNING id"
                    ),
                    v,
                ).scalar_one()
                new = replace(rule, id=rid, version=1, created_by=actor, updated_by=actor)
                self._snapshot(conn, new, "create", actor, reason)
                self._audit(
                    conn,
                    AuditEntry(
                        actor, "create", "pricing_rule", str(rid), None, new.to_dict(), reason
                    ),
                )
                return new
        except sa.exc.IntegrityError as exc:
            raise VersionConflict(f"rule rejected by the database: {exc.orig}") from exc

    def update_rule(self, rule_id, changes, expected_version, actor, reason=None) -> PricingRule:
        import sqlalchemy as sa

        with self.engine.begin() as conn:
            row = conn.execute(
                sa.text(
                    f"SELECT {_RULE_COLS} FROM pricing_rules WHERE id = :id AND deleted_at IS NULL FOR UPDATE"
                ),  # nosec B608
                {"id": rule_id},
            ).first()
            if row is None:
                raise NotFound(f"rule {rule_id} not found")
            cur = self._rule(row)
            if cur.version != expected_version:
                raise VersionConflict(
                    f"rule {rule_id} is at version {cur.version}, not {expected_version}"
                )
            new = replace(
                _apply_changes(cur, changes), id=rule_id, version=cur.version + 1, updated_by=actor
            )
            conn.execute(
                sa.text(
                    "UPDATE pricing_rules SET base_price=:base_price, min_multiplier=:min_multiplier,"
                    " max_multiplier=:max_multiplier, regulatory_cap=:regulatory_cap, min_price=:min_price,"
                    " max_price=:max_price, rounding_increment=:rounding_increment, currency=:currency,"
                    " params=CAST(:params AS jsonb), weights=CAST(:weights AS jsonb),"
                    " effective_date=:effective_date, expires_date=:expires_date, version=:version,"
                    " updated_by=:by, updated_at=now() WHERE id=:id"
                ),
                self._write_values(new) | {"version": new.version, "by": actor, "id": rule_id},
            )
            self._snapshot(conn, new, "update", actor, reason)
            self._audit(
                conn,
                AuditEntry(
                    actor,
                    "update",
                    "pricing_rule",
                    str(rule_id),
                    cur.to_dict(),
                    new.to_dict(),
                    reason,
                ),
            )
            return new

    def delete_rule(self, rule_id, expected_version, actor, reason=None) -> None:
        import sqlalchemy as sa

        with self.engine.begin() as conn:
            row = conn.execute(
                sa.text(
                    f"SELECT {_RULE_COLS} FROM pricing_rules WHERE id = :id AND deleted_at IS NULL FOR UPDATE"
                ),  # nosec B608
                {"id": rule_id},
            ).first()
            if row is None:
                raise NotFound(f"rule {rule_id} not found")
            cur = self._rule(row)
            if cur.version != expected_version:
                raise VersionConflict(
                    f"rule {rule_id} is at version {cur.version}, not {expected_version}"
                )
            gone = replace(cur, version=cur.version + 1, updated_by=actor)
            conn.execute(
                sa.text(
                    "UPDATE pricing_rules SET deleted_at=now(), version=:v, updated_by=:by WHERE id=:id"
                ),
                {"v": gone.version, "by": actor, "id": rule_id},
            )
            self._snapshot(conn, gone, "delete", actor, reason)
            self._audit(
                conn,
                AuditEntry(
                    actor, "delete", "pricing_rule", str(rule_id), cur.to_dict(), None, reason
                ),
            )

    def rule_history(self, rule_id: int) -> list[dict]:
        import sqlalchemy as sa

        with self.engine.connect() as conn:
            rows = conn.execute(
                sa.text(
                    "SELECT version, snapshot, change_type, changed_by, reason,"
                    " extract(epoch FROM changed_at) AS changed_at"
                    " FROM pricing_rule_versions WHERE rule_id = :id ORDER BY version"
                ),
                {"id": rule_id},
            ).all()
        if not rows:
            raise NotFound(f"rule {rule_id} not found")
        return [dict(r._mapping) | {"changed_at": float(r.changed_at)} for r in rows]

    def list_seasonal(self) -> list[SeasonalAdjustment]:
        import sqlalchemy as sa

        with self.engine.connect() as conn:
            rows = conn.execute(
                sa.text(
                    "SELECT id, name, region_id, product_type, start_date, end_date, recurring_yearly,"
                    " days_of_week, start_hour, end_hour, base_price_factor, version, active"
                    " FROM seasonal_adjustments WHERE active"
                )
            )
            out = []
            for r in rows:
                m = dict(r._mapping)
                m["base_price_factor"] = float(m["base_price_factor"])
                m["days_of_week"] = (
                    tuple(m["days_of_week"]) if m["days_of_week"] is not None else None
                )
                out.append(SeasonalAdjustment(**m))
            return out

    def create_seasonal(self, adj: SeasonalAdjustment, actor: str) -> SeasonalAdjustment:
        import sqlalchemy as sa

        d = _seasonal_dict(adj)
        with self.engine.begin() as conn:
            new_id = conn.execute(
                sa.text(
                    "INSERT INTO seasonal_adjustments (name, region_id, product_type, start_date, end_date,"
                    " recurring_yearly, days_of_week, start_hour, end_hour, base_price_factor, created_by)"
                    " VALUES (:name, :region_id, :product_type, :start_date, :end_date, :recurring_yearly,"
                    " :days_of_week, :start_hour, :end_hour, :base_price_factor, :by) RETURNING id"
                ),
                {**d, "start_date": adj.start_date, "end_date": adj.end_date, "by": actor},
            ).scalar_one()
            new = replace(adj, id=new_id)
            self._audit(
                conn,
                AuditEntry(
                    actor,
                    "create",
                    "seasonal_adjustment",
                    str(new_id),
                    None,
                    _seasonal_dict(new),
                    None,
                ),
            )
            return new

    def delete_seasonal(self, adj_id: int, actor: str) -> None:
        import sqlalchemy as sa

        with self.engine.begin() as conn:
            n = conn.execute(
                sa.text(
                    "UPDATE seasonal_adjustments SET active=false, version=version+1 WHERE id=:id AND active"
                ),
                {"id": adj_id},
            ).rowcount
            if not n:
                raise NotFound(f"seasonal adjustment {adj_id} not found")
            self._audit(
                conn,
                AuditEntry(
                    actor, "delete", "seasonal_adjustment", str(adj_id), {"id": adj_id}, None, None
                ),
            )

    _OV_COLS = (
        "id::text AS id, scope, kind, reason, requested_by, extract(epoch FROM expires_at) AS expires_at,"
        " region_id, product_type, multiplier, approved_by, status, extract(epoch FROM created_at) AS created_at"
    )

    @staticmethod
    def _ov(row) -> Override:
        m = dict(row._mapping)
        m["expires_at"], m["created_at"] = float(m["expires_at"]), float(m["created_at"])
        m["multiplier"] = float(m["multiplier"]) if m["multiplier"] is not None else None
        return Override(**m)

    def list_overrides(self, live_only: bool = True, now: float | None = None) -> list[Override]:
        import sqlalchemy as sa

        where = " WHERE status = 'active' AND expires_at > now()" if live_only else ""
        with self.engine.connect() as conn:
            return [
                self._ov(r)
                for r in conn.execute(
                    sa.text(f"SELECT {self._OV_COLS} FROM pricing_overrides{where}")
                )
            ]  # nosec B608

    def create_override(self, ov: Override) -> Override:
        import sqlalchemy as sa

        with self.engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO pricing_overrides (id, scope, region_id, product_type, kind, multiplier, reason,"
                    " requested_by, status, created_at, expires_at) VALUES (CAST(:id AS uuid), :scope, :region_id,"
                    " :product_type, :kind, :multiplier, :reason, :requested_by, :status, to_timestamp(:created_at),"
                    " to_timestamp(:expires_at))"
                ),
                _ov_dict(ov),
            )
            self._audit(
                conn,
                AuditEntry(
                    ov.requested_by,
                    "override",
                    "pricing_override",
                    ov.id,
                    None,
                    _ov_dict(ov),
                    ov.reason,
                ),
            )
        return ov

    def approve_override(self, override_id: str, approver: str) -> Override:
        import sqlalchemy as sa

        with self.engine.begin() as conn:
            row = conn.execute(
                sa.text(
                    f"SELECT {self._OV_COLS} FROM pricing_overrides WHERE id = CAST(:id AS uuid) FOR UPDATE"
                ),  # nosec B608
                {"id": override_id},
            ).first()
            if row is None:
                raise NotFound(f"override {override_id} not found")
            ov = self._ov(row)
            if ov.status != "pending":
                raise RuleError(f"override is {ov.status}, not pending")
            if approver == ov.requested_by:
                raise Forbidden("two-person rule: the requester cannot approve their own override")
            conn.execute(
                sa.text(
                    "UPDATE pricing_overrides SET status='active', approved_by=:a WHERE id = CAST(:id AS uuid)"
                ),
                {"a": approver, "id": override_id},
            )
            new = replace(ov, status="active", approved_by=approver)
            self._audit(
                conn,
                AuditEntry(
                    approver,
                    "override",
                    "pricing_override",
                    ov.id,
                    _ov_dict(ov),
                    _ov_dict(new),
                    "approved",
                    approver,
                ),
            )
            return new

    def revoke_override(self, override_id: str, actor: str, reason: str) -> Override:
        import sqlalchemy as sa

        with self.engine.begin() as conn:
            row = conn.execute(
                sa.text(
                    f"SELECT {self._OV_COLS} FROM pricing_overrides WHERE id = CAST(:id AS uuid) FOR UPDATE"
                ),  # nosec B608
                {"id": override_id},
            ).first()
            if row is None:
                raise NotFound(f"override {override_id} not found")
            ov = self._ov(row)
            conn.execute(
                sa.text(
                    "UPDATE pricing_overrides SET status='revoked', revoked_by=:a, revoked_at=now()"
                    " WHERE id = CAST(:id AS uuid)"
                ),
                {"a": actor, "id": override_id},
            )
            new = replace(ov, status="revoked")
            self._audit(
                conn,
                AuditEntry(
                    actor,
                    "rollback",
                    "pricing_override",
                    ov.id,
                    _ov_dict(ov),
                    _ov_dict(new),
                    reason,
                ),
            )
            return new


# ------------------------------------------------------------------------------------ defaults
def load_default_rules(path: Path | str = DEFAULT_RULES_FILE) -> tuple[dict, dict[str, dict]]:
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    return raw["default"], raw.get("regions") or {}


def default_rule(
    region_id: str, product_type: str, path: Path | str = DEFAULT_RULES_FILE
) -> PricingRule:
    base, regions = load_default_rules(path)
    d = {**base, **regions.get(region_id, {})}
    d["params"] = {**(base.get("params") or {}), **(regions.get(region_id, {}).get("params") or {})}
    return PricingRule.from_dict(
        {**d, "region_id": region_id, "product_type": product_type, "id": None, "version": 0}
    )


# ------------------------------------------------------------------------------------ cache
@dataclass
class RuleSnapshot:
    rules: dict[tuple[str, str], list[PricingRule]]  # newest effective_date first
    seasonal: list[SeasonalAdjustment]
    overrides: list[Override]
    loaded_at: float
    source: str  # database | defaults
    fingerprint: str = ""  # changes whenever any rule / override / seasonal row changes


@dataclass(frozen=True)
class ResolvedRules:
    rule: PricingRule
    override: Override | None
    seasonal: list[SeasonalAdjustment]
    base_price: float  # after seasonal factors
    degraded: bool  # served from the defaults file, or from a snapshot older than 5 minutes


class RuleCache:
    def __init__(
        self,
        repo: RuleRepository,
        *,
        guard=None,  # src.resilience Guard for the database
        redis=None,  # redis.asyncio client holding CONFIG_VERSION_KEY (cross-pod invalidation)
        refresh_seconds: float = 30.0,
        stale_after_seconds: float = 300.0,
        defaults_file: Path | str = DEFAULT_RULES_FILE,
        clock: Callable[[], float] = time.time,
    ):
        self.repo = repo
        self.guard = guard
        self.redis = redis
        self.refresh_seconds = refresh_seconds
        self.stale_after = stale_after_seconds
        self.defaults_file = defaults_file
        self.clock = clock
        self.snapshot: RuleSnapshot | None = None
        self._seen_version: int | None = None
        self._refresh_lock = asyncio.Lock()

    def _load(self) -> RuleSnapshot:
        by_key: dict[tuple[str, str], list[PricingRule]] = {}
        for r in self.repo.list_rules():
            by_key.setdefault((r.region_id, r.product_type), []).append(r)
        for rules in by_key.values():
            rules.sort(key=lambda r: r.effective_date, reverse=True)
        seasonal, overrides = self.repo.list_seasonal(), self.repo.list_overrides(now=self.clock())
        h = hashlib.sha256()
        for r in sorted((r.id or 0, r.version) for rs in by_key.values() for r in rs):
            h.update(f"r{r}".encode())
        for a in sorted((a.id or 0, a.version) for a in seasonal):
            h.update(f"s{a}".encode())
        for o in sorted((o.id, o.status) for o in overrides):
            h.update(f"o{o}".encode())
        return RuleSnapshot(
            by_key, seasonal, overrides, self.clock(), "database", h.hexdigest()[:12]
        )

    async def refresh(self) -> bool:
        async with self._refresh_lock:
            try:
                if self.guard is not None:
                    snap = await self.guard.call(lambda: asyncio.to_thread(self._load))
                else:
                    snap = await asyncio.to_thread(self._load)
            except Exception as exc:  # noqa: BLE001 -- keep the last good snapshot
                log.warning(
                    "rule_cache_refresh_failed",
                    error=str(exc)[:200],
                    have_snapshot=self.snapshot is not None,
                )
                return False
            self.snapshot = snap
            metrics.RULE_CACHE_AGE.set(0)
            return True

    @property
    def fingerprint(self) -> str:
        return self.snapshot.fingerprint if self.snapshot is not None else "defaults"

    async def ensure_loaded(self) -> None:
        if self.snapshot is None:
            await self.refresh()

    async def invalidate(self) -> None:
        """After an admin change in this process: reload now and tell the other pods."""
        await self.refresh()
        try:
            await self.bump(self.redis)
        except Exception as exc:  # noqa: BLE001 -- other pods still reload within refresh_seconds
            log.warning("rule_cache_bump_failed", error=str(exc)[:200])

    async def _remote_version(self) -> int | None:
        if self.redis is None:
            return None
        try:
            raw = await self.redis.get(CONFIG_VERSION_KEY)
            return int(raw) if raw is not None else 0
        except Exception:  # noqa: BLE001 -- Redis down: the periodic reload still runs
            return None

    async def maybe_refresh(self) -> None:
        """Cheap: reload when the shared change counter moved or the snapshot is old."""
        version = await self._remote_version()
        changed = version is not None and version != self._seen_version
        old = (
            self.snapshot is None or self.clock() - self.snapshot.loaded_at >= self.refresh_seconds
        )
        if (changed or old) and await self.refresh() and version is not None:
            self._seen_version = version
        if self.snapshot is not None:
            metrics.RULE_CACHE_AGE.set(self.clock() - self.snapshot.loaded_at)

    async def run_forever(self, stop: asyncio.Event, poll_seconds: float = 1.0) -> None:
        while not stop.is_set():
            await self.maybe_refresh()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), poll_seconds)

    @staticmethod
    async def bump(redis) -> None:
        """Called after every admin change: every pod reloads within its poll interval."""
        if redis is not None:
            await redis.incr(CONFIG_VERSION_KEY)

    def resolve(
        self, region_id: str, product_type: str, local: datetime, now: float | None = None
    ) -> ResolvedRules:
        now = now if now is not None else self.clock()
        snap = self.snapshot
        degraded = snap is None or now - snap.loaded_at > self.stale_after
        rule = None
        if snap is not None:
            day = local.date()
            rule = next(
                (r for r in snap.rules.get((region_id, product_type), []) if r.active_on(day)), None
            )
        if rule is None:
            rule = default_rule(region_id, product_type, self.defaults_file)
            degraded = True
        overrides = [
            o
            for o in (snap.overrides if snap else [])
            if o.live(now) and o.matches(region_id, product_type)
        ]
        override = (
            max(overrides, key=lambda o: (o.specificity, o.created_at)) if overrides else None
        )
        seasonal = [
            a for a in (snap.seasonal if snap else []) if a.applies(region_id, product_type, local)
        ]
        factor = 1.0
        for a in seasonal:
            factor *= a.base_price_factor
        factor = max(0.5, min(3.0, factor))
        return ResolvedRules(rule, override, seasonal, round(rule.base_price * factor, 4), degraded)


def utc_now() -> datetime:
    return datetime.now(UTC)


def today() -> date:
    return utc_now().date()


__all__ = [
    "AlgorithmParams",
    "AuditEntry",
    "Forbidden",
    "InMemoryRuleRepository",
    "NotFound",
    "ResolvedRules",
    "RuleCache",
    "RuleError",
    "RuleRepository",
    "SqlRuleRepository",
    "VersionConflict",
    "default_rule",
    "new_override",
]
