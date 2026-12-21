"""Step 4 domain model foundation: User/Org/Conversation, 3-tier ACL, workspaces & ledger.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-21
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # -- additive columns on existing tables ---------------------------------
    op.add_column(
        "sessions",
        sa.Column("is_group", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.add_column(
        "devices",
        sa.Column("workspace_path", sa.String(length=512), nullable=True),
    )
    op.add_column(
        "memory_items",
        sa.Column("scope", sa.String(length=16), server_default=sa.text("'org'"), nullable=False),
    )
    op.create_index(
        "ix_memory_items_user_scope_doc",
        "memory_items",
        ["user_id", "scope", "document_key", "is_current"],
    )
    op.add_column(
        "instance_trial_policies",
        sa.Column(
            "allow_user_org_creation",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
    )

    # Backfill sessions.is_group from channel_session_bindings and memory_items.scope.
    op.execute(
        "UPDATE sessions SET is_group = true "
        "WHERE id IN (SELECT session_id FROM channel_session_bindings WHERE is_group = true)"
    )
    op.execute(
        "UPDATE memory_items SET scope = 'personal' "
        "WHERE team_id IN (SELECT id FROM teams WHERE is_personal = true)"
    )

    # -- device_shares -------------------------------------------------------
    op.create_table(
        "device_shares",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("device_id", sa.Uuid(), nullable=False),
        sa.Column("grantee_type", sa.String(length=16), nullable=False),
        sa.Column("grantee_id", sa.Uuid(), nullable=False),
        sa.Column(
            "role", sa.String(length=16), server_default=sa.text("'viewer'"), nullable=False
        ),
        sa.Column("granted_by", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_device_shares")),
        sa.ForeignKeyConstraint(
            ["device_id"],
            ["devices.id"],
            name=op.f("fk_device_shares_device_id_devices"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["granted_by"],
            ["users.id"],
            name=op.f("fk_device_shares_granted_by_users"),
            ondelete="SET NULL",
        ),
    )
    op.create_index(
        "uq_device_shares_device_grantee",
        "device_shares",
        ["device_id", "grantee_type", "grantee_id"],
        unique=True,
    )
    op.create_index(
        "ix_device_shares_grantee", "device_shares", ["grantee_type", "grantee_id"]
    )

    # Backfill legacy device_grants into device_shares (as org editor shares).
    op.execute(
        "INSERT INTO device_shares "
        "(id, device_id, grantee_type, grantee_id, role, granted_by, created_at) "
        "SELECT gen_random_uuid(), device_id, 'org', team_id, 'editor', granted_by, created_at "
        "FROM device_grants "
        "ON CONFLICT (device_id, grantee_type, grantee_id) DO NOTHING"
    )

    # -- cloud_workspaces ----------------------------------------------------
    op.create_table(
        "cloud_workspaces",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("owner_user_id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=True),
        sa.Column("s3_prefix", sa.String(length=128), nullable=False),
        sa.Column(
            "is_default", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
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
        sa.PrimaryKeyConstraint("id", name=op.f("pk_cloud_workspaces")),
        sa.ForeignKeyConstraint(
            ["owner_user_id"],
            ["users.id"],
            name=op.f("fk_cloud_workspaces_owner_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["teams.id"],
            name=op.f("fk_cloud_workspaces_org_id_teams"),
            ondelete="SET NULL",
        ),
    )
    op.create_index(
        "uq_cloud_workspaces_s3_prefix", "cloud_workspaces", ["s3_prefix"], unique=True
    )
    op.create_index(
        "ix_cloud_workspaces_owner_user_id", "cloud_workspaces", ["owner_user_id"]
    )
    op.create_index("ix_cloud_workspaces_org_id", "cloud_workspaces", ["org_id"])

    # -- workspace_shares ----------------------------------------------------
    op.create_table(
        "workspace_shares",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("grantee_type", sa.String(length=16), nullable=False),
        sa.Column("grantee_id", sa.Uuid(), nullable=False),
        sa.Column(
            "role", sa.String(length=16), server_default=sa.text("'viewer'"), nullable=False
        ),
        sa.Column("granted_by", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_workspace_shares")),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["cloud_workspaces.id"],
            name=op.f("fk_workspace_shares_workspace_id_cloud_workspaces"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["granted_by"],
            ["users.id"],
            name=op.f("fk_workspace_shares_granted_by_users"),
            ondelete="SET NULL",
        ),
    )
    op.create_index(
        "uq_workspace_shares_ws_grantee",
        "workspace_shares",
        ["workspace_id", "grantee_type", "grantee_id"],
        unique=True,
    )
    op.create_index(
        "ix_workspace_shares_grantee", "workspace_shares", ["grantee_type", "grantee_id"]
    )

    # -- model_connections ---------------------------------------------------
    op.create_table(
        "model_connections",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("owner_type", sa.String(length=16), nullable=False),
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("api_key", sa.Text(), nullable=True),
        sa.Column("base_url", sa.String(length=512), nullable=True),
        sa.Column("default_model", sa.String(length=128), nullable=True),
        sa.Column("default_variant", sa.String(length=32), nullable=True),
        sa.Column("allowed_models", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "is_default", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column(
            "enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False
        ),
        sa.Column("created_by", sa.Uuid(), nullable=True),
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
        sa.PrimaryKeyConstraint("id", name=op.f("pk_model_connections")),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_model_connections_created_by_users"),
            ondelete="SET NULL",
        ),
    )
    op.create_index("ix_model_connections_owner", "model_connections", ["owner_type", "owner_id"])

    # -- llm_usage_ledger ----------------------------------------------------
    op.create_table(
        "llm_usage_ledger",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("billed_to", sa.String(length=64), nullable=False),
        sa.Column("billed_org_id", sa.Uuid(), nullable=True),
        sa.Column("invoker_user_id", sa.Uuid(), nullable=True),
        sa.Column("session_id", sa.Uuid(), nullable=True),
        sa.Column("connection_id", sa.Uuid(), nullable=True),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("model_name", sa.String(length=128), nullable=False),
        sa.Column("variant", sa.String(length=32), nullable=True),
        sa.Column("input_tokens", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("output_tokens", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "cached_input_tokens", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("reasoning_tokens", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("total_tokens", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "estimated_cost_usd",
            sa.Numeric(precision=12, scale=6),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_llm_usage_ledger")),
        sa.ForeignKeyConstraint(
            ["invoker_user_id"],
            ["users.id"],
            name=op.f("fk_llm_usage_ledger_invoker_user_id_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["sessions.id"],
            name=op.f("fk_llm_usage_ledger_session_id_sessions"),
            ondelete="SET NULL",
        ),
    )
    op.create_index("ix_llm_usage_ledger_billed_org_id", "llm_usage_ledger", ["billed_org_id"])
    op.create_index("ix_llm_usage_ledger_invoker_user_id", "llm_usage_ledger", ["invoker_user_id"])
    op.create_index("ix_llm_usage_ledger_billed_to", "llm_usage_ledger", ["billed_to"])
    op.create_index("ix_llm_usage_ledger_created_at", "llm_usage_ledger", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_llm_usage_ledger_created_at", table_name="llm_usage_ledger")
    op.drop_index("ix_llm_usage_ledger_billed_to", table_name="llm_usage_ledger")
    op.drop_index("ix_llm_usage_ledger_invoker_user_id", table_name="llm_usage_ledger")
    op.drop_index("ix_llm_usage_ledger_billed_org_id", table_name="llm_usage_ledger")
    op.drop_table("llm_usage_ledger")

    op.drop_index("ix_model_connections_owner", table_name="model_connections")
    op.drop_table("model_connections")

    op.drop_index("ix_workspace_shares_grantee", table_name="workspace_shares")
    op.drop_index("uq_workspace_shares_ws_grantee", table_name="workspace_shares")
    op.drop_table("workspace_shares")

    op.drop_index("ix_cloud_workspaces_org_id", table_name="cloud_workspaces")
    op.drop_index("ix_cloud_workspaces_owner_user_id", table_name="cloud_workspaces")
    op.drop_index("uq_cloud_workspaces_s3_prefix", table_name="cloud_workspaces")
    op.drop_table("cloud_workspaces")

    op.drop_index("ix_device_shares_grantee", table_name="device_shares")
    op.drop_index("uq_device_shares_device_grantee", table_name="device_shares")
    op.drop_table("device_shares")

    op.drop_column("instance_trial_policies", "allow_user_org_creation")
    op.drop_index("ix_memory_items_user_scope_doc", table_name="memory_items")
    op.drop_column("memory_items", "scope")
    op.drop_column("devices", "workspace_path")
    op.drop_column("sessions", "is_group")
