"""Compliance (issue #19): GDPR data-subject requests and the tamper-evident audit log.

* privacy_requests      access / erasure requests; contact details stored encrypted
                        (AES-256-GCM envelope, src/security/crypto.py), 30-day deadline
* compliance_audit_log  HMAC hash chain (src/compliance/audit_log.py); append-only by trigger,
                        and UPDATE/DELETE/TRUNCATE revoked from the application role
* role pricing_app      NOLOGIN group role for application users (Vault dynamic credentials)

Revision ID: 0003
Revises: 0002
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

NOW = sa.func.now()


def upgrade() -> None:
    op.create_table(
        "privacy_requests",
        sa.Column("id", pg.UUID, primary_key=True),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("subject_hash", sa.Text, nullable=False),
        sa.Column("requested_by", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False, server_default="received"),
        sa.Column("contact_enc", sa.Text),
        sa.Column("result", pg.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW),
        sa.Column("due_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("completed_at", sa.TIMESTAMP(timezone=True)),
        sa.CheckConstraint("kind IN ('access','erasure')", name="ck_privacy_kind"),
        sa.CheckConstraint(
            "status IN ('received','completed','rejected')", name="ck_privacy_status"
        ),
        sa.CheckConstraint(
            "subject_hash ~ '^[0-9a-f]{32}$'", name="ck_privacy_subject_is_pseudonym"
        ),
        sa.CheckConstraint(
            "contact_enc IS NULL OR contact_enc LIKE 'v1.%'", name="ck_privacy_contact_encrypted"
        ),
        sa.CheckConstraint("due_at > created_at", name="ck_privacy_deadline"),
    )
    op.create_index("ix_privacy_open", "privacy_requests", ["status", "due_at"])

    op.create_table(
        "compliance_audit_log",
        sa.Column("seq", sa.BigInteger, primary_key=True, autoincrement=False),
        sa.Column("ts", sa.Float(precision=53), nullable=False),
        sa.Column("actor", sa.Text, nullable=False),
        sa.Column("action", sa.Text, nullable=False),
        sa.Column("subject", sa.Text, nullable=False),
        sa.Column("details", pg.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("prev_hash", sa.CHAR(64), nullable=False),
        sa.Column("hash", sa.CHAR(64), nullable=False, unique=True),
        sa.Column("recorded_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW),
        sa.CheckConstraint("seq >= 1", name="ck_compliance_seq"),
    )
    op.execute("""
        CREATE FUNCTION compliance_audit_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          RAISE EXCEPTION 'compliance_audit_log is append-only (% blocked)', TG_OP;
        END $$;
        """)
    op.execute(
        "CREATE TRIGGER trg_compliance_audit_immutable BEFORE UPDATE OR DELETE ON compliance_audit_log "
        "FOR EACH ROW EXECUTE FUNCTION compliance_audit_immutable()"
    )
    op.execute(
        "CREATE TRIGGER trg_compliance_audit_no_truncate BEFORE TRUNCATE ON compliance_audit_log "
        "FOR EACH STATEMENT EXECUTE FUNCTION compliance_audit_immutable()"
    )
    # Group role for application logins (Vault dynamic users are created IN ROLE pricing_app):
    # full DML on the schema, but the two audit tables are insert-only for the application.
    op.execute("""
        DO $$ BEGIN
          IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'pricing_app') THEN
            CREATE ROLE pricing_app NOLOGIN;
          END IF;
        END $$;
        """)
    op.execute("GRANT USAGE ON SCHEMA public TO pricing_app")
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO pricing_app")
    op.execute("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO pricing_app")
    op.execute(
        "REVOKE UPDATE, DELETE, TRUNCATE ON compliance_audit_log, config_audit FROM pricing_app"
    )
    op.execute("GRANT SELECT ON privacy_requests, compliance_audit_log TO pricing_readonly")


def downgrade() -> None:
    op.drop_table("compliance_audit_log")
    op.execute("DROP FUNCTION IF EXISTS compliance_audit_immutable()")
    op.drop_table("privacy_requests")
