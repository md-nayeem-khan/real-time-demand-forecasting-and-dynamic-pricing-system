"""Tamper-evident compliance audit log (issue #19).

Each entry is chained to the previous one:

    hash_n = HMAC-SHA256(key, canonical(seq_n, ts_n, actor, action, subject, details, hash_{n-1}))

Changing, deleting or re-ordering any past entry breaks every later hash, and without the HMAC
key (Vault: ``compliance_audit_hmac_key``) nobody can recompute a valid chain after editing it --
a plain hash chain could simply be rebuilt by whoever rewrote the table. The PostgreSQL table is
additionally append-only (trigger + REVOKE, migration 0003); ``verify`` re-walks the chain and
reports the first broken entry. Subjects are pseudonymous (hashed user ids), never raw PII.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
from dataclasses import asdict, dataclass

GENESIS = "0" * 64


@dataclass(frozen=True)
class Entry:
    seq: int
    ts: float
    actor: str
    action: str
    subject: str
    details: dict
    prev_hash: str
    hash: str


def canonical(
    seq: int, ts: float, actor: str, action: str, subject: str, details: dict, prev: str
) -> bytes:
    return json.dumps(
        [seq, round(ts, 6), actor, action, subject, details, prev],
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode()


def entry_hash(key: bytes, seq, ts, actor, action, subject, details, prev) -> str:
    return hmac.new(
        key, canonical(seq, ts, actor, action, subject, details, prev), hashlib.sha256
    ).hexdigest()


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    entries: int
    first_bad_seq: int | None = None
    reason: str | None = None


def verify(entries: list[Entry], key: bytes) -> VerifyResult:
    prev, expected_seq = GENESIS, 1
    for e in entries:
        if e.seq != expected_seq:
            return VerifyResult(False, len(entries), e.seq, f"gap: expected seq {expected_seq}")
        if e.prev_hash != prev:
            return VerifyResult(
                False, len(entries), e.seq, "prev_hash does not match previous entry"
            )
        if not hmac.compare_digest(
            e.hash,
            entry_hash(key, e.seq, e.ts, e.actor, e.action, e.subject, e.details, e.prev_hash),
        ):
            return VerifyResult(False, len(entries), e.seq, "entry content was modified")
        prev, expected_seq = e.hash, expected_seq + 1
    return VerifyResult(True, len(entries))


class InMemoryAuditLog:
    def __init__(self, key: str, clock=time.time):
        self.key = key.encode()
        self.clock = clock
        self.entries: list[Entry] = []
        self._lock = threading.Lock()

    def append(self, actor: str, action: str, subject: str, details: dict | None = None) -> Entry:
        with self._lock:
            prev = self.entries[-1] if self.entries else None
            seq, prev_hash = (prev.seq + 1, prev.hash) if prev else (1, GENESIS)
            ts, details = self.clock(), dict(details or {})
            e = Entry(
                seq,
                ts,
                actor,
                action,
                subject,
                details,
                prev_hash,
                entry_hash(self.key, seq, ts, actor, action, subject, details, prev_hash),
            )
            self.entries.append(e)
            return e

    def all(self) -> list[Entry]:
        return list(self.entries)

    def verify(self) -> VerifyResult:
        return verify(self.all(), self.key)


class SqlAuditLog:
    """PostgreSQL ``compliance_audit_log``. Appends are serialised with a transaction-scoped
    advisory lock so two writers can never fork the chain."""

    LOCK = 7_281_019  # arbitrary constant: the advisory-lock id of the chain head

    def __init__(self, engine, key: str, clock=time.time):
        self.engine = engine
        self.key = key.encode()
        self.clock = clock

    def append(self, actor: str, action: str, subject: str, details: dict | None = None) -> Entry:
        import sqlalchemy as sa

        details = dict(details or {})
        with self.engine.begin() as conn:
            conn.execute(sa.text("SELECT pg_advisory_xact_lock(:k)"), {"k": self.LOCK})
            row = conn.execute(
                sa.text("SELECT seq, hash FROM compliance_audit_log ORDER BY seq DESC LIMIT 1")
            ).first()
            seq, prev_hash = (row.seq + 1, row.hash) if row else (1, GENESIS)
            ts = self.clock()
            h = entry_hash(self.key, seq, ts, actor, action, subject, details, prev_hash)
            conn.execute(
                sa.text(
                    "INSERT INTO compliance_audit_log (seq, ts, actor, action, subject, details, prev_hash, hash)"
                    " VALUES (:seq, :ts, :actor, :action, :subject, CAST(:details AS jsonb), :prev, :hash)"
                ),
                {"seq": seq, "ts": ts, "actor": actor, "action": action, "subject": subject,
                 "details": json.dumps(details, default=str), "prev": prev_hash, "hash": h},  # fmt: skip
            )
        return Entry(seq, ts, actor, action, subject, details, prev_hash, h)

    def all(self) -> list[Entry]:
        import sqlalchemy as sa

        with self.engine.connect() as conn:
            rows = conn.execute(
                sa.text(
                    "SELECT seq, ts, actor, action, subject, details, prev_hash, hash FROM compliance_audit_log ORDER BY seq"
                )
            )
            return [
                Entry(
                    r.seq,
                    float(r.ts),
                    r.actor,
                    r.action,
                    r.subject,
                    dict(r.details),
                    r.prev_hash,
                    r.hash,
                )
                for r in rows
            ]

    def verify(self) -> VerifyResult:
        return verify(self.all(), self.key)


def to_dict(e: Entry) -> dict:
    return asdict(e)
