"""v2.1 UX upgrade: permission prefs, org groups, custom model metadata.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-21

- ``users.default_permission_mode`` — per-user default HITL policy.
- ``teams.share_org_models`` — whether org model connections are shared with
  regular members (admins always see them).
- ``model_connections`` custom metadata: ``context_window``,
  ``supports_reasoning``, ``cost_input_per_1m``, ``cost_output_per_1m``.
- ``org_groups`` / ``org_group_members`` — per-org permission groups gating
  model connection visibility (plus device/workspace access levels).
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # -- per-user default permission mode ------------------------------------
    op.add_column(
        "users",
        sa.Column(
            "default_permission_mode",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'request_review'"),
        ),
    )

    # -- org-wide model sharing policy ----------------------------------------
    op.add_column(
        "teams",
        sa.Column(
            "share_org_models",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )

    # -- custom model connection metadata --------------------------------------
    op.add_column(
        "model_connections",
        sa.Column("context_window", sa.Integer(), nullable=True),
    )
    op.add_column(
        "model_connections",
        sa.Column("supports_reasoning", sa.Boolean(), nullable=True),
    )
    op.add_column(
        "model_connections",
        sa.Column("cost_input_per_1m", sa.Numeric(12, 6), nullable=True),
    )
    op.add_column(
        "model_connections",
        sa.Column("cost_output_per_1m", sa.Numeric(12, 6), nullable=True),
    )

    # -- org permission groups ---------------------------------------------------
    op.create_table(
        "org_groups",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column(
            "allowed_model_connection_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column(
            "device_access",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'viewer'"),
        ),
        sa.Column(
            "workspace_access",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'viewer'"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["team_id"], ["teams.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_org_groups_team_name",
        "org_groups",
        ["team_id", "name"],
        unique=True,
    )
    op.create_index("ix_org_groups_team_id", "org_groups", ["team_id"])

    op.create_table(
        "org_group_members",
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["group_id"], ["org_groups.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("group_id", "user_id"),
    )
    op.create_index("ix_org_group_members_user_id", "org_group_members", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_org_group_members_user_id", table_name="org_group_members")
    op.drop_table("org_group_members")
    op.drop_index("ix_org_groups_team_id", table_name="org_groups")
    op.drop_index("uq_org_groups_team_name", table_name="org_groups")
    op.drop_table("org_groups")
    op.drop_column("model_connections", "cost_output_per_1m")
    op.drop_column("model_connections", "cost_input_per_1m")
    op.drop_column("model_connections", "supports_reasoning")
    op.drop_column("model_connections", "context_window")
    op.drop_column("teams", "share_org_models")
    op.drop_column("users", "default_permission_mode")
