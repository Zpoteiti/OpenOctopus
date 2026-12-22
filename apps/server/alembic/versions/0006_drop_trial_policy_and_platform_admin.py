"""Drop trial pool tables and users.is_platform_admin.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-22
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index("uq_trial_usage_daily_user_date", table_name="trial_usage_daily")
    op.drop_table("trial_usage_daily")
    op.drop_index("uq_instance_trial_policies_singleton", table_name="instance_trial_policies")
    op.drop_table("instance_trial_policies")
    op.drop_column("users", "is_platform_admin")


def downgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "is_platform_admin",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.create_table(
        "instance_trial_policies",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column(
            "allow_user_org_creation", sa.Boolean(), server_default=sa.text("true"), nullable=False
        ),
        sa.Column(
            "max_rounds_per_user_per_day",
            sa.Integer(),
            server_default=sa.text("20"),
            nullable=False,
        ),
        sa.Column(
            "max_cost_usd_per_user_per_day",
            sa.Numeric(precision=12, scale=4),
            server_default=sa.text("1.0"),
            nullable=False,
        ),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("model_name", sa.String(length=128), nullable=False),
        sa.Column("api_key", sa.Text(), nullable=True),
        sa.Column("base_url", sa.String(length=512), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_instance_trial_policies")),
    )
    with op.batch_alter_table("instance_trial_policies", schema=None) as batch_op:
        batch_op.create_index("uq_instance_trial_policies_singleton", ["id"], unique=True)

    op.create_table(
        "trial_usage_daily",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("usage_date", sa.Date(), nullable=False),
        sa.Column("rounds", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "cost_usd",
            sa.Numeric(precision=12, scale=6),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_trial_usage_daily_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_trial_usage_daily")),
    )
    with op.batch_alter_table("trial_usage_daily", schema=None) as batch_op:
        batch_op.create_index(
            "uq_trial_usage_daily_user_date", ["user_id", "usage_date"], unique=True
        )
