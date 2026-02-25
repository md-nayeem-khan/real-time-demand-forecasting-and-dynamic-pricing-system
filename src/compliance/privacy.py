"""GDPR data-subject requests (issue #19): access / export (Art. 15, 20) and erasure (Art. 17).

Workflow::

    received --process--> completed | rejected          (deadline: 30 days, Art. 12(3))

* the subject is identified by the SAME keyed pseudonym the platform stores
  (``hash_identifier(user_id, INGESTION_HASH_SALT)``); the raw user id is used only to compute it
* contact details needed to send the result are stored AES-256-GCM encrypted (envelope
  encryption, AAD-bound to this table) and erased with the request
* every step is written to the tamper-evident compliance audit log
* data sources are pluggable: each knows how to export and erase one subject's rows

What holds personal data (see config/compliance/retention.yaml): ClickHouse events_raw.user_hash
(+ metadata) and user_segments. Pricing decisions and experiment aggregates hold no subject id
by design; Redis holds none beyond short-lived dedup keys. Aggregates (demand_hourly HLL
sketches) are not personal data and are kept.
"""

from __future__ import annotations

import asyncio
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field, replace
from typing import Protocol

from src.common import metrics
from src.common.logging import get_logger
from src.security.crypto import EnvelopeCipher
from src.security.pii import hash_identifier

log = get_logger(__name__)
DEADLINE_S = 30 * 24 * 3600
KINDS = ("access", "erasure")
CONTACT_AAD = "privacy_requests.contact"


class PrivacyError(ValueError):
    pass


class RequestNotFound(PrivacyError):
    pass


class AlreadyProcessed(PrivacyError):
    pass


class SourcesFailed(PrivacyError):
    """At least one data source failed; the request stays open and can be retried."""


@dataclass(frozen=True)
class PrivacyRequest:
    id: str
    kind: str
    subject_hash: str
    requested_by: str
    created_at: float
    due_at: float
    status: str = "received"  # received | completed | rejected
    contact_enc: str | None = None
    completed_at: float | None = None
    result: dict = field(default_factory=dict)

    def public(self) -> dict:
        d = asdict(self)
        d.pop("contact_enc")
        d["has_contact"] = self.contact_enc is not None
        return d


class DataSource(Protocol):
    name: str

    def export(self, subject_hash: str) -> list[dict]: ...
    def erase(self, subject_hash: str) -> int: ...


class ClickHouseSubjectSource:
    """events_raw + user_segments. Erasure uses ALTER ... DELETE mutations (applied in the
    background; ``mutations_sync=1`` waits so the request completes only once rows are gone)."""

    name = "clickhouse"
    TABLES = {"events_raw": "user_hash", "user_segments": "user_hash"}

    def __init__(self, client_factory):
        self._factory = client_factory
        self._client = None

    @property
    def client(self):
        if self._client is None:
            self._client = self._factory()
        return self._client

    def export(self, subject_hash: str) -> list[dict]:
        out = []
        for table, col in self.TABLES.items():
            res = self.client.query(
                f"SELECT * FROM {table} WHERE {col} = {{h:String}} LIMIT 100000",  # nosec B608 -- fixed names
                parameters={"h": subject_hash},
            )
            out += [
                {"table": table, **dict(zip(res.column_names, row, strict=True))}
                for row in res.result_rows
            ]
        return out

    def erase(self, subject_hash: str) -> int:
        n = 0
        for table, col in self.TABLES.items():
            n += int(
                self.client.query(
                    f"SELECT count() FROM {table} WHERE {col} = {{h:String}}",
                    parameters={"h": subject_hash},  # nosec B608
                ).result_rows[0][0]
            )
            self.client.command(
                f"ALTER TABLE {table} DELETE WHERE {col} = {{h:String}}",  # nosec B608
                parameters={"h": subject_hash},
                settings={"mutations_sync": 1},
            )
        return n


class InMemorySource:
    def __init__(self, name: str, rows: list[dict] | None = None, key: str = "user_hash"):
        self.name, self.rows, self.key = name, list(rows or []), key

    def export(self, subject_hash: str) -> list[dict]:
        return [dict(r) for r in self.rows if r.get(self.key) == subject_hash]

    def erase(self, subject_hash: str) -> int:
        before = len(self.rows)
        self.rows = [r for r in self.rows if r.get(self.key) != subject_hash]
        return before - len(self.rows)


class InMemoryRequestStore:
    def __init__(self):
        self.items: dict[str, PrivacyRequest] = {}
        self._lock = threading.Lock()

    def save(self, r: PrivacyRequest) -> None:
        with self._lock:
            self.items[r.id] = r

    def get(self, request_id: str) -> PrivacyRequest | None:
        return self.items.get(request_id)

    def list(self, status: str | None = None) -> list[PrivacyRequest]:
        return [r for r in self.items.values() if status is None or r.status == status]


class SqlRequestStore:
    COLS = (
        "id::text AS id, kind, subject_hash, requested_by, extract(epoch FROM created_at) AS created_at,"
        " extract(epoch FROM due_at) AS due_at, status, contact_enc,"
        " extract(epoch FROM completed_at) AS completed_at, result"
    )

    def __init__(self, engine):
        self.engine = engine

    @staticmethod
    def _row(r) -> PrivacyRequest:
        m = dict(r._mapping)
        for k in ("created_at", "due_at", "completed_at"):
            m[k] = float(m[k]) if m[k] is not None else None
        m["result"] = dict(m["result"] or {})
        return PrivacyRequest(**m)

    def save(self, r: PrivacyRequest) -> None:
        import json

        import sqlalchemy as sa

        with self.engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO privacy_requests (id, kind, subject_hash, requested_by, created_at, due_at, status,"
                    " contact_enc, completed_at, result) VALUES (CAST(:id AS uuid), :kind, :subject_hash,"
                    " :requested_by, to_timestamp(:created_at), to_timestamp(:due_at), :status, :contact_enc,"
                    " to_timestamp(:completed_at), CAST(:result AS jsonb))"
                    " ON CONFLICT (id) DO UPDATE SET status = EXCLUDED.status, contact_enc = EXCLUDED.contact_enc,"
                    " completed_at = EXCLUDED.completed_at, result = EXCLUDED.result"
                ),
                {**asdict(r), "result": json.dumps(r.result, default=str)},
            )

    def get(self, request_id: str) -> PrivacyRequest | None:
        import sqlalchemy as sa

        try:
            uuid.UUID(request_id)
        except ValueError:
            return None
        with self.engine.connect() as conn:
            row = conn.execute(
                sa.text(f"SELECT {self.COLS} FROM privacy_requests WHERE id = CAST(:id AS uuid)"),
                {"id": request_id},  # nosec B608
            ).first()
        return self._row(row) if row else None

    def list(self, status: str | None = None) -> list[PrivacyRequest]:
        import sqlalchemy as sa

        q, p = f"SELECT {self.COLS} FROM privacy_requests", {}  # nosec B608
        if status:
            q, p = q + " WHERE status = :s", {"s": status}
        with self.engine.connect() as conn:
            return [self._row(r) for r in conn.execute(sa.text(q + " ORDER BY created_at"), p)]


class PrivacyService:
    def __init__(
        self,
        store,
        sources: list[DataSource],
        audit,
        cipher: EnvelopeCipher,
        hash_key: str,
        clock=time.time,
    ):
        self.store = store
        self.sources = sources
        self.audit = audit  # InMemoryAuditLog | SqlAuditLog
        self.cipher = cipher
        self.hash_key = hash_key
        self.clock = clock

    def create(
        self, kind: str, user_id: str, requested_by: str, contact: str | None = None
    ) -> PrivacyRequest:
        if kind not in KINDS:
            raise PrivacyError(f"kind must be one of {KINDS}")
        now = self.clock()
        subject = hash_identifier(user_id, self.hash_key)
        r = PrivacyRequest(
            id=str(uuid.uuid4()), kind=kind, subject_hash=subject, requested_by=requested_by, created_at=now,
            due_at=now + DEADLINE_S, contact_enc=self.cipher.encrypt(contact, CONTACT_AAD) if contact else None,
        )  # fmt: skip
        self.store.save(r)
        self.audit.append(requested_by, f"privacy.{kind}.received", subject, {"request_id": r.id})
        metrics.PRIVACY_REQUESTS.labels(kind, "received").inc()
        return r

    def contact(self, r: PrivacyRequest) -> str | None:
        return self.cipher.decrypt(r.contact_enc, CONTACT_AAD) if r.contact_enc else None

    def process(self, request_id: str, actor: str) -> tuple[PrivacyRequest, list[dict] | None]:
        """Run the request against every source. Returns (request, export rows for access)."""
        r = self.store.get(request_id)
        if r is None:
            raise RequestNotFound("unknown request")
        if r.status != "received":
            raise AlreadyProcessed(f"request already {r.status}")
        export: list[dict] | None = None
        counts: dict[str, int] = {}
        failures: dict[str, str] = {}
        if r.kind == "access":
            export = []
            for s in self.sources:
                try:
                    rows = s.export(r.subject_hash)
                    counts[s.name] = len(rows)
                    export += [{"source": s.name, **row} for row in rows]
                except Exception as exc:  # noqa: BLE001
                    failures[s.name] = type(exc).__name__
        else:
            for s in self.sources:
                try:
                    counts[s.name] = s.erase(r.subject_hash)
                except Exception as exc:  # noqa: BLE001
                    failures[s.name] = type(exc).__name__
        if failures:
            # stays 'received' so it is retried; the deadline keeps running and is alerted on
            self.audit.append(
                actor,
                f"privacy.{r.kind}.failed",
                r.subject_hash,
                {"request_id": r.id, "failed": failures},
            )
            metrics.PRIVACY_REQUESTS.labels(r.kind, "failed").inc()
            raise SourcesFailed(f"sources failed: {sorted(failures)}; request left open for retry")
        done = replace(
            r, status="completed", completed_at=self.clock(), result={"rows": counts},
            # an erased subject's contact details go too: nothing personal outlives the request
            contact_enc=None if r.kind == "erasure" else r.contact_enc,
        )  # fmt: skip
        self.store.save(done)
        self.audit.append(
            actor,
            f"privacy.{r.kind}.completed",
            r.subject_hash,
            {"request_id": r.id, "rows": counts},
        )
        metrics.PRIVACY_REQUESTS.labels(r.kind, "completed").inc()
        return done, export

    def overdue(self) -> list[PrivacyRequest]:
        now = self.clock()
        return [r for r in self.store.list("received") if r.due_at < now]

    async def aprocess(self, request_id: str, actor: str):
        return await asyncio.to_thread(self.process, request_id, actor)


def build_privacy_service(s, db_engine, redis=None) -> PrivacyService:  # pragma: no cover -- wiring
    from src.compliance.audit_log import SqlAuditLog

    def ch():
        import clickhouse_connect

        return clickhouse_connect.get_client(
            host=s.clickhouse_host, port=s.clickhouse_port, username=s.clickhouse_user,
            password=s.clickhouse_password, database=s.clickhouse_database,
        )  # fmt: skip

    return PrivacyService(
        SqlRequestStore(db_engine),
        [ClickHouseSubjectSource(ch)],
        SqlAuditLog(db_engine, s.compliance_audit_hmac_key),
        EnvelopeCipher.from_setting(s.data_encryption_key),
        s.ingestion_hash_salt,
    )
