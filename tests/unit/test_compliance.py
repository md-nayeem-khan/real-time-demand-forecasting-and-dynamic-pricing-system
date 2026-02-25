"""Privacy & compliance (issue #19)."""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from src.compliance.audit_log import InMemoryAuditLog
from src.compliance.privacy import (
    InMemoryRequestStore,
    InMemorySource,
    PrivacyError,
    PrivacyService,
)
from src.security.crypto import EnvelopeCipher
from src.security.pii import hash_identifier

ROOT = Path(__file__).resolve().parents[2]
KEY = "salt"


def test_audit_chain_detects_edit_delete_and_reorder():
    log = InMemoryAuditLog("hmac-key")
    for i in range(5):
        log.append("alice", "privacy.erasure.completed", f"subj{i}", {"rows": i})
    assert log.verify().ok
    good = list(log.entries)
    log.entries[2] = replace(good[2], details={"rows": 999})
    assert log.verify().first_bad_seq == 3
    log.entries = good[:2] + good[3:]
    assert not log.verify().ok and log.verify().first_bad_seq == 4
    log.entries = [good[1], good[0], *good[2:]]
    assert not log.verify().ok
    # rebuilding a "valid-looking" chain needs the key
    forged = InMemoryAuditLog("attacker-key")
    for e in good:
        forged.append(e.actor, e.action, e.subject, e.details)
    from src.compliance.audit_log import verify

    assert not verify(forged.entries, b"hmac-key").ok


def service(rows=None, fail=False):
    src = InMemorySource("events", rows or [])
    if fail:
        src.erase = lambda h: (_ for _ in ()).throw(ConnectionError("down"))
    cipher = EnvelopeCipher.from_b64("ZGV2LW9ubHktZGF0YS1rZXktY2hhbmdlLW1lLTAwMDA=")
    return PrivacyService(InMemoryRequestStore(), [src], InMemoryAuditLog("k"), cipher, KEY), src


def test_access_request_exports_only_the_subjects_rows():
    h = hash_identifier("rider-1", KEY)
    svc, _ = service(
        [{"user_hash": h, "event_type": "booking"}, {"user_hash": "other", "event_type": "search"}]
    )
    r = svc.create("access", "rider-1", "dpo", contact="rider1@example.com")
    assert (
        r.subject_hash == h
        and "rider1" not in (r.contact_enc or "")
        and svc.contact(r) == "rider1@example.com"
    )
    done, export = svc.process(r.id, "dpo")
    assert done.status == "completed" and export == [
        {"source": "events", "user_hash": h, "event_type": "booking"}
    ]
    assert done.due_at - done.created_at == 30 * 24 * 3600
    assert [e.action for e in svc.audit.entries] == [
        "privacy.access.received",
        "privacy.access.completed",
    ]
    assert svc.audit.verify().ok
    with pytest.raises(PrivacyError):
        svc.process(r.id, "dpo")  # already completed


def test_erasure_deletes_rows_and_contact_and_retries_on_failure():
    h = hash_identifier("rider-2", KEY)
    svc, src = service([{"user_hash": h}, {"user_hash": h}, {"user_hash": "x"}])
    r = svc.create("erasure", "rider-2", "dpo", contact="r2@example.com")
    done, export = svc.process(r.id, "dpo")
    assert export is None and done.result == {"rows": {"events": 2}} and done.contact_enc is None
    assert src.rows == [{"user_hash": "x"}]
    failing, _ = service([{"user_hash": h}], fail=True)
    r = failing.create("erasure", "rider-2", "dpo")
    with pytest.raises(PrivacyError, match="left open"):
        failing.process(r.id, "dpo")
    assert (
        failing.store.get(r.id).status == "received"
        and failing.audit.entries[-1].action == "privacy.erasure.failed"
    )


def test_overdue_requests_are_reported():
    t = [1000.0]
    svc, _ = service()
    svc.clock = lambda: t[0]
    r = svc.create("access", "u", "dpo")
    t[0] += 31 * 24 * 3600
    assert [x.id for x in svc.overdue()] == [r.id]


def _clickhouse_ttls() -> dict[str, int]:
    """'table' or 'table.column' -> retention days, parsed from the ClickHouse migrations."""
    out = {}
    for sql in sorted((ROOT / "db/clickhouse/migrations").glob("*.sql")):
        text = re.sub(r"--[^\n]*", "", sql.read_text(encoding="utf-8"))
        for m in re.finditer(r"CREATE TABLE IF NOT EXISTS (\w+).*?\n\)(.*?);", text, re.S):
            ttl = re.search(r"TTL [^\n]*?INTERVAL (\d+) (DAY|YEAR)", m.group(2))
            if ttl:
                out[m.group(1)] = int(ttl.group(1)) * (365 if ttl.group(2) == "YEAR" else 1)
        for m in re.finditer(r"ALTER TABLE (\w+) MODIFY COLUMN (\w+) .*?INTERVAL (\d+) DAY", text):
            out[f"{m.group(1)}.{m.group(2)}"] = int(m.group(3))
        for m in re.finditer(r"ALTER TABLE (\w+) MODIFY TTL .*?INTERVAL (\d+) YEAR", text):
            out[m.group(1)] = int(m.group(2)) * 365
    return out


def test_retention_policy_matches_storage_ttls():
    policy = yaml.safe_load((ROOT / "config/compliance/retention.yaml").read_text(encoding="utf-8"))
    ttls = _clickhouse_ttls()
    for store, spec in policy["stores"].items():
        if not store.startswith("clickhouse."):
            continue
        key = store.removeprefix("clickhouse.")
        assert key in ttls, f"{store}: no TTL in db/clickhouse/migrations"
        assert (
            abs(ttls[key] - spec["days"]) <= 1
        ), f"{store}: policy {spec['days']}d vs TTL {ttls[key]}d"
    assert policy["hot_days"] == 7 and policy["cold_days"] == 730
    from src.common.config import Settings

    s = Settings(_env_file=None)
    assert (s.privacy_hot_retention_days, s.privacy_cold_retention_days) == (
        policy["hot_days"],
        policy["cold_days"],
    )
