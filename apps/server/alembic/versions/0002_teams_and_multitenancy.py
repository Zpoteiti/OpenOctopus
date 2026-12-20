"""teams and multitenancy

Phase 1 multi-tenancy layer:

- teams (Personal Space = ``is_personal=true`` 1-person team)
- team_members (composite PK ``(team_id, user_id)`` + owner/admin/member role)
- team_invites (redeemable invite codes)
- team_model_configs (team-level model config, AES-GCM encrypted key at rest)
- instance_trial_policies (platform trial pool, tier 3 of the resolver)
- trial_usage_daily (per-user daily rounds/cost against the trial pool)

Tenant isolation: ``team_id`` added to ``sessions``, ``devices``,
``audit_logs``, ``memory_items`` and ``user_model_configs`` with FK + index;
``users.is_platform_admin`` for bootstrap platform administration.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-20

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "teams",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("slug", sa.String(length=64), nullable=False),
        sa.Column(
            "is_personal", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column(
            "allow_member_byok", sa.Boolean(), server_default=sa.text("true"), nullable=False
        ),
        sa.Column("permission_mode", sa.String(length=32), nullable=False),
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
        sa.PrimaryKeyConstraint("id", name=op.f("pk_teams")),
    )
    op.create_index("uq_teams_slug", "teams", ["slug"], unique=True)
    op.create_index("ix_teams_is_personal", "teams", ["is_personal"])

    team_role = sa.Enum("owner", "admin", "member", name="team_role")

    op.create_table(
        "team_members",
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("role", team_role, nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("team_id", "user_id", name=op.f("pk_team_members")),
        sa.ForeignKeyConstraint(
            ["team_id"],
            ["teams.id"],
            name=op.f("fk_team_members_team_id_teams"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_team_members_user_id_users"),
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_team_members_user_id", "team_members", ["user_id"])

    op.create_table(
        "team_invites",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("code", sa.String(length=32), nullable=False),
        sa.Column("role", team_role, nullable=False),
        sa.Column("max_uses", sa.Integer(), nullable=True),
        sa.Column(
            "uses_count", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_team_invites")),
        sa.ForeignKeyConstraint(
            ["team_id"],
            ["teams.id"],
            name=op.f("fk_team_invites_team_id_teams"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_team_invites_created_by_users"),
            ondelete="CASCADE",
        ),
    )
    op.create_index("uq_team_invites_code", "team_invites", ["code"], unique=True)
    op.create_index("ix_team_invites_team_id", "team_invites", ["team_id"])

    op.create_table(
        "team_model_configs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("model_name", sa.String(length=128), nullable=False),
        sa.Column("api_key", sa.Text(), nullable=True),
        sa.Column("base_url", sa.String(length=512), nullable=True),
        sa.Column(
            "is_default", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("daily_budget_usd", sa.Numeric(precision=12, scale=4), nullable=True),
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
        sa.PrimaryKeyConstraint("id", name=op.f("pk_team_model_configs")),
        sa.ForeignKeyConstraint(
            ["team_id"],
            ["teams.id"],
            name=op.f("fk_team_model_configs_team_id_teams"),
            ondelete="CASCADE",
        ),
    )
    op.create_index(
        "uq_team_model_configs_team_provider_model",
        "team_model_configs",
        ["team_id", "provider", "model_name"],
        unique=True,
    )
    op.create_index("ix_team_model_configs_team_id", "team_model_configs", ["team_id"])

    op.create_table(
        "instance_trial_policies",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False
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
    op.create_index(
        "uq_instance_trial_policies_singleton",
        "instance_trial_policies",
        ["id"],
        unique=True,
    )

    op.create_table(
        "trial_usage_daily",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("usage_date", sa.Date(), nullable=False),
        sa.Column(
            "rounds", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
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
        sa.PrimaryKeyConstraint("id", name=op.f("pk_trial_usage_daily")),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_trial_usage_daily_user_id_users"),
            ondelete="CASCADE",
        ),
    )
    op.create_index(
        "uq_trial_usage_daily_user_date",
        "trial_usage_daily",
        ["user_id", "usage_date"],
        unique=True,
    )

    # -- tenant isolation on existing tables ----------------------------------
    op.add_column(
        "users",
        sa.Column(
            "is_platform_admin",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )

    op.add_column(
        "user_model_configs",
        sa.Column("team_id", sa.Uuid(), nullable=True),
    )
    op.create_foreign_key(
        op.f("fk_user_model_configs_team_id_teams"),
        "user_model_configs",
        "teams",
        ["team_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_user_model_configs_team_id", "user_model_configs", ["team_id"]
    )

    op.add_column("sessions", sa.Column("team_id", sa.Uuid(), nullable=False))
    op.create_foreign_key(
        op.f("fk_sessions_team_id_teams"),
        "sessions",
        "teams",
        ["team_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index("ix_sessions_team_id", "sessions", ["team_id"])

    op.add_column("devices", sa.Column("team_id", sa.Uuid(), nullable=False))
    op.create_foreign_key(
        op.f("fk_devices_team_id_teams"),
        "devices",
        "teams",
        ["team_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index("ix_devices_team_id", "devices", ["team_id"])

    op.add_column("audit_logs", sa.Column("team_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_audit_logs_team_id_teams"),
        "audit_logs",
        "teams",
        ["team_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_audit_logs_team_id", "audit_logs", ["team_id"])

    op.add_column("memory_items", sa.Column("team_id", sa.Uuid(), nullable=False))
    op.create_foreign_key(
        op.f("fk_memory_items_team_id_teams"),
        "memory_items",
        "teams",
        ["team_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index("ix_memory_items_team_id", "memory_items", ["team_id"])


def downgrade() -> None:
    # Tenant isolation columns first (batch mode recreates tables safely).
    op.drop_index("ix_memory_items_team_id", table_name="memory_items")
    op.drop_constraint(
        op.f("fk_memory_items_team_id_teams"), "memory_items", type_="foreignkey"
    )
    op.drop_column("memory_items", "team_id")

    op.drop_index("ix_audit_logs_team_id", table_name="audit_logs")
    op.drop_constraint(
        op.f("fk_audit_logs_team_id_teams"), "audit_logs", type_="foreignkey"
    )
    op.drop_column("audit_logs", "team_id")

    op.drop_index("ix_devices_team_id", table_name="devices")
    op.drop_constraint(
        op.f("fk_devices_team_id_teams"), "devices", type_="foreignkey"
    )
    op.drop_column("devices", "team_id")

    op.drop_index("ix_sessions_team_id", table_name="sessions")
    op.drop_constraint(op.f("fk_sessions_team_id_teams"), "sessions", type_="foreignkey")
    op.drop_column("sessions", "team_id")

    op.drop_index("ix_user_model_configs_team_id", table_name="user_model_configs")
    op.drop_constraint(
        op.f("fk_user_model_configs_team_id_teams"), "user_model_configs", type_="foreignkey"
    )
    op.drop_column("user_model_configs", "team_id")

    op.drop_column("users", "is_platform_admin")

    # New tables in reverse dependency order.
    op.drop_table("trial_usage_daily")
    op.drop_table("instance_trial_policies")
    op.drop_table("team_model_configs")
    op.drop_table("team_invites")
    op.drop_table("team_members")
    op.drop_table("teams")

    op.execute("DROP TYPE IF EXISTS team_role")
