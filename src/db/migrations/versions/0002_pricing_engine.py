"""Pricing engine schema (issues #13, #14, #15): versioned rules, seasonal adjustments, overrides.

* pricing_rules gains absolute price bounds, a regulatory surge cap, algorithm parameters
  (surge curve, supply target, time-of-day map, elasticity) and an optimistic-concurrency
  ``version``. Every change is ALSO written to pricing_rule_versions (full snapshot), so any
  decision can be reproduced with the exact rule it used (decisions record rule_version).
* seasonal_adjustments scale the base price for date ranges / weekdays / hours.
* pricing_overrides implement FR-9 (freeze / pin), auto-expiring, with two-person approval for
  global scope enforced by a CHECK (requested_by <> approved_by).
* ab_test_configs gains segmentation, metrics and a salt for experiment bucketing (#15).

Revision ID: 0002
Revises: 0001
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

NOW = sa.func.now()


def upgrade() -> None:
    # ------------------------------------------------------------------ rules
    op.add_column(
        "pricing_rules", sa.Column("currency", sa.CHAR(3), nullable=False, server_default="USD")
    )
    op.add_column("pricing_rules", sa.Column("min_price", sa.Numeric(10, 2)))
    op.add_column("pricing_rules", sa.Column("max_price", sa.Numeric(10, 2)))
    op.add_column("pricing_rules", sa.Column("regulatory_cap", sa.Numeric(4, 2)))
    op.add_column(
        "pricing_rules",
        sa.Column("rounding_increment", sa.Numeric(6, 2), nullable=False, server_default="0.25"),
    )
    op.add_column(
        "pricing_rules",
        sa.Column("params", pg.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    op.add_column(
        "pricing_rules", sa.Column("version", sa.Integer, nullable=False, server_default="1")
    )
    op.add_column("pricing_rules", sa.Column("updated_by", sa.Text))
    op.add_column(
        "pricing_rules", sa.Column("updated_at", sa.TIMESTAMP(timezone=True), server_default=NOW)
    )
    op.add_column("pricing_rules", sa.Column("deleted_at", sa.TIMESTAMP(timezone=True)))
    op.create_check_constraint(
        "ck_rules_price_bounds",
        "pricing_rules",
        "(min_price IS NULL OR min_price > 0) AND (max_price IS NULL OR max_price > 0)"
        " AND (min_price IS NULL OR max_price IS NULL OR min_price <= max_price)",
    )
    op.create_check_constraint(
        "ck_rules_regulatory_cap", "pricing_rules", "regulatory_cap IS NULL OR regulatory_cap >= 1"
    )
    op.create_check_constraint("ck_rules_rounding", "pricing_rules", "rounding_increment > 0")
    op.create_check_constraint(
        "ck_rules_params_shape", "pricing_rules", "jsonb_typeof(params) = 'object'"
    )

    op.create_table(
        "pricing_rule_versions",
        sa.Column("rule_id", sa.BigInteger, sa.ForeignKey("pricing_rules.id"), nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("snapshot", pg.JSONB, nullable=False),
        sa.Column("change_type", sa.Text, nullable=False),
        sa.Column("changed_by", sa.Text, nullable=False),
        sa.Column("reason", sa.Text),
        sa.Column("changed_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW),
        sa.PrimaryKeyConstraint("rule_id", "version", name="pk_rule_versions"),
        sa.CheckConstraint(
            "change_type IN ('create','update','delete')", name="ck_rule_versions_type"
        ),
    )

    # ------------------------------------------------------------------ seasonal adjustments
    op.create_table(
        "seasonal_adjustments",
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("region_id", sa.Text, sa.ForeignKey("regions.region_id")),  # NULL = every region
        sa.Column("product_type", sa.Text, sa.ForeignKey("products.product_type")),
        sa.Column("start_date", sa.Date, nullable=False),
        sa.Column("end_date", sa.Date, nullable=False),
        sa.Column("recurring_yearly", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("days_of_week", pg.ARRAY(sa.SmallInteger)),  # 0 = Monday; NULL = every day
        sa.Column("start_hour", sa.SmallInteger),
        sa.Column("end_hour", sa.SmallInteger),  # exclusive; may wrap midnight (22 -> 2)
        sa.Column("base_price_factor", sa.Numeric(4, 2), nullable=False),
        sa.Column("version", sa.Integer, nullable=False, server_default="1"),
        sa.Column("active", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("created_by", sa.Text, nullable=False),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW),
        sa.CheckConstraint("end_date >= start_date", name="ck_seasonal_dates"),
        sa.CheckConstraint("base_price_factor BETWEEN 0.5 AND 3", name="ck_seasonal_factor"),
        sa.CheckConstraint(
            "(start_hour IS NULL) = (end_hour IS NULL) AND (start_hour IS NULL OR "
            "(start_hour BETWEEN 0 AND 23 AND end_hour BETWEEN 0 AND 24))",
            name="ck_seasonal_hours",
        ),
    )
    op.create_index("ix_seasonal_window", "seasonal_adjustments", ["start_date", "end_date"])

    # ------------------------------------------------------------------ overrides (FR-9)
    op.create_table(
        "pricing_overrides",
        sa.Column("id", pg.UUID, primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("scope", sa.Text, nullable=False),
        sa.Column("region_id", sa.Text, sa.ForeignKey("regions.region_id")),
        sa.Column("product_type", sa.Text, sa.ForeignKey("products.product_type")),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("multiplier", sa.Numeric(4, 2)),
        sa.Column("reason", sa.Text, nullable=False),
        sa.Column("requested_by", sa.Text, nullable=False),
        sa.Column("approved_by", sa.Text),
        sa.Column("status", sa.Text, nullable=False, server_default="active"),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW),
        sa.Column(
            "expires_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now() + interval '24 hours'"),
        ),
        sa.Column("revoked_by", sa.Text),
        sa.Column("revoked_at", sa.TIMESTAMP(timezone=True)),
        sa.CheckConstraint(
            "scope IN ('global','region','region_product')", name="ck_override_scope"
        ),
        sa.CheckConstraint("kind IN ('freeze','pin')", name="ck_override_kind"),
        sa.CheckConstraint("status IN ('pending','active','revoked')", name="ck_override_status"),
        sa.CheckConstraint(
            "(kind = 'pin') = (multiplier IS NOT NULL) AND (multiplier IS NULL OR multiplier BETWEEN 0.5 AND 10)",
            name="ck_override_multiplier",
        ),
        sa.CheckConstraint(
            "(scope = 'global' AND region_id IS NULL AND product_type IS NULL)"
            " OR (scope = 'region' AND region_id IS NOT NULL AND product_type IS NULL)"
            " OR (scope = 'region_product' AND region_id IS NOT NULL AND product_type IS NOT NULL)",
            name="ck_override_target",
        ),
        # Two-person rule: an ACTIVE global override needs an approver who is not the requester.
        sa.CheckConstraint(
            "NOT (scope = 'global' AND status = 'active')"
            " OR (approved_by IS NOT NULL AND approved_by <> requested_by)",
            name="ck_override_two_person",
        ),
        sa.CheckConstraint("expires_at > created_at", name="ck_override_expiry"),
    )
    op.create_index("ix_overrides_live", "pricing_overrides", ["status", "expires_at"])

    # ------------------------------------------------------------------ experiments (#15)
    op.add_column(
        "ab_test_configs",
        sa.Column("segment", pg.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    op.add_column(
        "ab_test_configs",
        sa.Column("metrics", pg.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    op.add_column("ab_test_configs", sa.Column("salt", sa.Text, nullable=False, server_default=""))
    op.add_column("ab_test_configs", sa.Column("product_types", pg.ARRAY(sa.Text)))
    op.add_column("ab_test_configs", sa.Column("hypothesis", sa.Text))
    op.add_column(
        "ab_test_configs", sa.Column("updated_at", sa.TIMESTAMP(timezone=True), server_default=NOW)
    )

    op.execute("GRANT SELECT ON ALL TABLES IN SCHEMA public TO pricing_readonly")


def downgrade() -> None:
    for col in ("updated_at", "hypothesis", "product_types", "salt", "metrics", "segment"):
        op.drop_column("ab_test_configs", col)
    op.drop_table("pricing_overrides")
    op.drop_table("seasonal_adjustments")
    op.drop_table("pricing_rule_versions")
    for ck in (
        "ck_rules_params_shape",
        "ck_rules_rounding",
        "ck_rules_regulatory_cap",
        "ck_rules_price_bounds",
    ):
        op.drop_constraint(ck, "pricing_rules", type_="check")
    for col in (
        "deleted_at", "updated_at", "updated_by", "version", "params",
        "rounding_increment", "regulatory_cap", "max_price", "min_price", "currency",
    ):  # fmt: skip
        op.drop_column("pricing_rules", col)
