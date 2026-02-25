# Privacy and compliance

How the platform handles personal data, GDPR requests, retention and audit trails (issue #19).
Code: `src/security/pii.py`, `src/compliance/`, `config/compliance/retention.yaml`, migrations
`src/db/migrations/versions/0003_compliance.py` and `db/clickhouse/migrations/006_privacy_retention.sql`.

## What personal data exists

The platform prices **areas, not people**. The only personal data is the rider or driver id
attached to raw events. It never reaches storage in clear:

* **Pseudonymised at ingestion:** `hash_identifier(id, INGESTION_HASH_SALT)`, keyed
  HMAC-SHA256, truncated to 32 hex chars. The same function is used for ingestion, experiment
  bucketing and GDPR lookups, and a unit test checks that they match. Without the salt
  (held in Vault) the pseudonyms cannot be reversed or brute-forced.
* **Not in pricing decisions:** decisions and experiment aggregates hold no subject id. A
  `user_id` in a price request is used only to pick the experiment arm.
* **Kept out of logs:** the logging pipeline (`src/common/logging.py`) replaces PII-named fields
  (`user_id`, `email`, `phone`, `ip`, `token`, `authorization`, …) with `[REDACTED]`. For payloads
  and free text, `src.security.pii.scrub` redacts PII keys recursively and `redact_text` replaces
  e-mail addresses and phone numbers.
* **Generalised in analytics:** `generalise_coordinates` rounds to 2 decimals (about 1 km) and
  `generalise_timestamp` buckets to 15 minutes.

## Retention

`config/compliance/retention.yaml` is the policy. `tests/unit/test_compliance.py` asserts it
against the actual ClickHouse TTLs, so the policy and storage cannot drift apart.

| Data | Kept | Mechanism |
|---|---|---|
| `events_raw.user_hash`, `metadata` (pseudonymous) | 7 days | Column TTL: the values are cleared, the anonymous event stays |
| `supply_events_raw.driver_hash`, `metadata` | 7 days | Column TTL |
| `events_raw` rows (anonymous after day 7) | 90 days | Table TTL |
| `user_segments` (pseudonymous) | 2 years | Table TTL + GDPR erasure |
| `demand_hourly`, `pricing_decisions`, `model_performance` | 2 years | Table TTL (aggregate / non-personal) |
| Kafka `user-events` | 7 days | Topic `retention.ms` |
| Redis quotes, decisions, price cache | ≤ 15 min | Key TTL |
| `privacy_requests`, `compliance_audit_log` | 2 years | Proof of compliance; archived to MinIO `compliance-archive` (versioned, SSE, 2-year lifecycle) before pruning |

## GDPR data-subject requests

```
POST /api/v1/privacy/requests          {"kind": "access" | "erasure", "user_id": "...", "contact": "..."}
GET  /api/v1/privacy/requests?overdue=true
POST /api/v1/privacy/requests/{id}/process
```

These need the `privacy_officer` role (`privacy:write`).

* **Identification:** the raw `user_id` is used only to compute the pseudonym. The request
  stores the pseudonym (a CHECK constraint enforces 32 hex chars) and never the id itself.
* **Contact details:** stored envelope-encrypted (AES-256-GCM, AAD-bound to the column; a CHECK
  constraint rejects plaintext) and never returned by the API (`has_contact` only).
  - Erasure: the contact is removed when the request completes.
  - Access: the contact is kept so the export can be delivered, and stays until the request row is pruned.
* **Access (Art. 15/20):** `process` returns every row held about the subject as JSON, tagged by source.
* **Erasure (Art. 17):** `process` runs ClickHouse `ALTER TABLE … DELETE` with `mutations_sync = 1`
  against `events_raw` and `user_segments`. Aggregates are not personal data and are kept.
* **Deadline:** 30 days (Art. 12(3)).
  - `?overdue=true` lists open requests past it.
  - If a source fails, the request stays `received`, the API returns 503 with `Retry-After`, and alert
    `PrivacyRequestFailing` fires.
  - Processing a completed request returns 409.
* **Audit:** every step is written to the compliance audit log below.

## Tamper-evident audit log

`compliance_audit_log` (PostgreSQL) records who did what to whose data: privacy requests,
overrides and other sensitive actions. Each entry is chained to the previous one:

```
hash_n = HMAC-SHA256(COMPLIANCE_AUDIT_HMAC_KEY, canonical(seq, ts, actor, action, subject, details, hash_{n-1}))
```

* **Edits break the chain:** editing, deleting or re-ordering an entry breaks every later hash.
  Because the hash is keyed, someone with database access but without the key (in Vault) cannot
  rebuild a valid chain.
* **Append-only in the database:** triggers block UPDATE and DELETE, and the application role
  `pricing_app` has UPDATE, DELETE and TRUNCATE revoked. Pricing-rule changes go to `config_audit`
  under the same restrictions.
* **Verification:** `GET /api/v1/privacy/audit/verify` (`audit:read`) re-walks the chain and
  reports the first broken entry.
* **Key rotation:** see [security/key-management.md](security/key-management.md#audit-hmac-key).

## Security controls (summary)

| Control | Where |
|---|---|
| Encryption at rest: object storage (SSE), sensitive columns (envelope) | [security/key-management.md](security/key-management.md) |
| Encryption in transit: TLS 1.3 at the edge, gRPC mTLS option | [security/api-security.md](security/api-security.md) |
| Least privilege: RBAC scopes, `pricing_app` DB role, Vault policy per service | [security/api-security.md](security/api-security.md) |
| Dependency and code scanning: Bandit, pip-audit, Snyk (when configured), Trivy | `.github/workflows/ci.yml` |
| Secrets out of code and Git: Vault / env, production refuses dev defaults | `src/common/config.py` |

## Not covered locally

* **DPIA, records of processing (Art. 30), DPA contracts:** organisational, not code.
* **Production key custody:** cloud KMS auto-unseal, HSM-backed keys.
* **Cold-storage pruning job:** MinIO lifecycle expires objects after 2 years, but there is no
  scheduled export of `compliance_audit_log` / `privacy_requests` to MinIO yet.
