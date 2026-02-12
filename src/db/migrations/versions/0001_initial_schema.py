"""Initial OLTP schema: regions, products, pricing rules, config audit, A/B tests, model deployments.

Design notes
* PostgreSQL stays small by design (rules/configs/metadata). Per-decision audit
  (up to 432M rows/day) lives in ClickHouse -- see db/clickhouse.
* config_audit is append-only, enforced by a trigger (audit integrity beats
  convenience; corrections are new rows).
* Constraints live in the database, not just the app: a bad deploy must not be
  able to write min_multiplier > max_multiplier.

Revision ID: 0001
Revises:
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "regions",
        sa.Column("region_id", sa.Text, primary_key=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("country_code", sa.CHAR(2), nullable=False),
        sa.Column("timezone", sa.Text, nullable=False),
        sa.Column("latitude", sa.Numeric(9, 6), nullable=False),
        sa.Column("longitude", sa.Numeric(9, 6), nullable=False),
        sa.Column("tier", sa.Text, nullable=False, server_default="standard"),
        sa.Column("forecast_refresh_seconds", sa.Integer, nullable=False, server_default="300"),
        sa.Column("active", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column(
            "created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint("tier IN ('hot','standard','low')", name="ck_regions_tier"),
        sa.CheckConstraint("region_id ~ '^[a-z0-9][a-z0-9_-]{1,62}$'", name="ck_regions_id_format"),
        sa.CheckConstraint(
            "latitude BETWEEN -90 AND 90 AND longitude BETWEEN -180 AND 180", name="ck_regions_geo"
        ),
        sa.CheckConstraint(
            "forecast_refresh_seconds BETWEEN 10 AND 3600", name="ck_regions_refresh"
        ),
    )

    op.create_table(
        "products",
        sa.Column("product_type", sa.Text, primary_key=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("active", sa.Boolean, nullable=False, server_default=sa.true()),
    )

    op.create_table(
        "pricing_rules",
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        sa.Column("region_id", sa.Text, sa.ForeignKey("regions.region_id"), nullable=False),
        sa.Column("product_type", sa.Text, sa.ForeignKey("products.product_type"), nullable=False),
        sa.Column("base_price", sa.Numeric(10, 2), nullable=False),
        sa.Column("min_multiplier", sa.Numeric(4, 2), nullable=False, server_default="0.80"),
        sa.Column("max_multiplier", sa.Numeric(4, 2), nullable=False, server_default="3.00"),
        sa.Column(
            "weights",
            pg.JSONB,
            nullable=False,
            # jsonb_build_object, not a JSON literal: text() would read `":0.8"` as a bind parameter `:0`.
            server_default=sa.text(
                "jsonb_build_object('demand', 0.8, 'supply', 0.5, 'time', 0.2, 'event', 0.3)"
            ),
        ),
        sa.Column("effective_date", sa.Date, nullable=False),
        sa.Column("expires_date", sa.Date),
        sa.Column("created_by", sa.Text, nullable=False),
        sa.Column(
            "created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint("base_price > 0", name="ck_rules_base_price"),
        sa.CheckConstraint(
            "min_multiplier > 0 AND min_multiplier <= max_multiplier",
            name="ck_rules_multiplier_order",
        ),
        sa.CheckConstraint("max_multiplier <= 10", name="ck_rules_multiplier_cap"),
        sa.CheckConstraint(
            "expires_date IS NULL OR expires_date > effective_date", name="ck_rules_dates"
        ),
        sa.UniqueConstraint(
            "region_id", "product_type", "effective_date", name="uq_rules_region_product_effective"
        ),
    )
    # Rule lookup is "latest rule effective on/before today for (region, product)".
    op.create_index(
        "ix_pricing_rules_lookup",
        "pricing_rules",
        ["region_id", "product_type", sa.text("effective_date DESC")],
    )

    op.create_table(
        "config_audit",
        sa.Column(
            "change_id", pg.UUID, primary_key=True, server_default=sa.text("gen_random_uuid()")
        ),
        sa.Column("actor", sa.Text, nullable=False),
        sa.Column("change_type", sa.Text, nullable=False),
        sa.Column("entity_type", sa.Text, nullable=False),
        sa.Column("entity_id", sa.Text, nullable=False),
        sa.Column("approver", sa.Text),
        sa.Column("before", pg.JSONB),
        sa.Column("after", pg.JSONB),
        sa.Column("reason", sa.Text),
        sa.Column(
            "created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "change_type IN ('create','update','delete','override','rollback')",
            name="ck_audit_type",
        ),
        sa.CheckConstraint("actor <> ''", name="ck_audit_actor"),
    )
    op.create_index(
        "ix_config_audit_entity",
        "config_audit",
        ["entity_type", "entity_id", sa.text("created_at DESC")],
    )
    op.create_index("ix_config_audit_created", "config_audit", [sa.text("created_at DESC")])
    op.execute("""
        CREATE FUNCTION config_audit_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          RAISE EXCEPTION 'config_audit is append-only (% blocked)', TG_OP;
        END $$;
        """)
    op.execute(
        "CREATE TRIGGER trg_config_audit_immutable BEFORE UPDATE OR DELETE ON config_audit "
        "FOR EACH ROW EXECUTE FUNCTION config_audit_immutable()"
    )
    op.execute(
        "CREATE TRIGGER trg_config_audit_no_truncate BEFORE TRUNCATE ON config_audit "
        "FOR EACH STATEMENT EXECUTE FUNCTION config_audit_immutable()"
    )

    op.create_table(
        "ab_test_configs",
        sa.Column("experiment_id", sa.Text, primary_key=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False, server_default="draft"),
        sa.Column("variants", pg.JSONB, nullable=False),
        sa.Column("traffic_split", pg.JSONB, nullable=False),
        sa.Column("region_ids", pg.ARRAY(sa.Text)),
        sa.Column("start_at", sa.TIMESTAMP(timezone=True)),
        sa.Column("end_at", sa.TIMESTAMP(timezone=True)),
        sa.Column("created_by", sa.Text, nullable=False),
        sa.Column(
            "created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "status IN ('draft','running','paused','completed')", name="ck_ab_status"
        ),
        sa.CheckConstraint(
            "jsonb_typeof(variants) = 'array' AND jsonb_array_length(variants) >= 2",
            name="ck_ab_variants",
        ),
        sa.CheckConstraint("jsonb_typeof(traffic_split) = 'object'", name="ck_ab_split_shape"),
        sa.CheckConstraint(
            "end_at IS NULL OR start_at IS NULL OR end_at > start_at", name="ck_ab_window"
        ),
    )
    # traffic_split must sum to 100 -- a CHECK can't hold a subquery, so use a function.
    op.execute("""
        CREATE FUNCTION traffic_split_valid(split jsonb) RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
          SELECT COALESCE(SUM(value::numeric), 0) = 100
             AND bool_and(value::numeric >= 0)
          FROM jsonb_each_text(split)
        $$;
        """)
    op.execute(
        "ALTER TABLE ab_test_configs ADD CONSTRAINT ck_ab_split_sum CHECK (traffic_split_valid(traffic_split))"
    )

    op.create_table(
        "model_deployments",
        sa.Column("id", pg.UUID, primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("model_name", sa.Text, nullable=False),
        sa.Column("model_version", sa.Text, nullable=False),
        sa.Column("mlflow_run_id", sa.Text),
        sa.Column("artifact_uri", sa.Text, nullable=False),
        sa.Column("stage", sa.Text, nullable=False, server_default="candidate"),
        sa.Column("traffic_pct", sa.SmallInteger, nullable=False, server_default="0"),
        sa.Column("metrics", pg.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("deployed_by", sa.Text, nullable=False),
        sa.Column(
            "deployed_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "stage IN ('candidate','shadow','canary','champion','retired')", name="ck_model_stage"
        ),
        sa.CheckConstraint("traffic_pct BETWEEN 0 AND 100", name="ck_model_traffic"),
        sa.UniqueConstraint("model_name", "model_version", name="uq_model_version"),
    )
    # At most one champion per model -- a race between two promotions fails at the DB.
    op.create_index(
        "uq_model_single_champion",
        "model_deployments",
        ["model_name"],
        unique=True,
        postgresql_where=sa.text("stage = 'champion'"),
    )
    op.create_index("ix_model_deployments_stage", "model_deployments", ["model_name", "stage"])

    # Read-only role for dashboards / analysts hitting the replica.
    op.execute("""
        DO $$ BEGIN
          IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'pricing_readonly') THEN
            CREATE ROLE pricing_readonly NOLOGIN;
          END IF;
        END $$;
        """)
    op.execute("GRANT SELECT ON ALL TABLES IN SCHEMA public TO pricing_readonly")
    op.execute(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO pricing_readonly"
    )


def downgrade() -> None:
    op.drop_table("model_deployments")
    op.drop_table("ab_test_configs")
    op.execute("DROP FUNCTION IF EXISTS traffic_split_valid(jsonb)")
    op.execute("DROP TRIGGER IF EXISTS trg_config_audit_no_truncate ON config_audit")
    op.execute("DROP TRIGGER IF EXISTS trg_config_audit_immutable ON config_audit")
    op.drop_table("config_audit")
    op.execute("DROP FUNCTION IF EXISTS config_audit_immutable()")
    op.drop_table("pricing_rules")
    op.drop_table("products")
    op.drop_table("regions")
