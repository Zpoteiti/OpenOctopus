"""channels and three-tier MCP

Phase 2 delivery layer:

- ``channel_connections``    — one IM integration per row (Discord / Telegram /
  Slack / WeCom / WeChat iLink). Provider credentials live in ``credentials``
  as an AES-256-GCM encrypted JSON blob; ``group_policy`` is the group-chat
  gating mode (``mention | all | ai_decides``).
- ``channel_identities``     — platform users observed on a connection, with an
  optional link to an OpenOctopus user (drives per-speaker Personal Remote MCP
  isolation in group chats).
- ``channel_session_bindings`` — platform chat -> OpenOctopus session mapping
  (group chats share one session; DMs bind 1:1).
- ``mcp_servers``            — the three MCP tiers: ``server`` (team-shared,
  Admin-managed), ``personal_remote`` (per user, speaker-isolated), ``device``
  (reached through the NATS Device RPC bridge). Remote credentials are
  AES-256-GCM encrypted; GET surfaces masked/boolean forms only.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-20

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "channel_connections",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("credentials", sa.Text(), nullable=False),
        sa.Column("group_policy", sa.String(length=16), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("last_inbound_at", sa.DateTime(timezone=True), nullable=True),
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
        sa.PrimaryKeyConstraint("id", name=op.f("pk_channel_connections")),
        sa.ForeignKeyConstraint(
            ["team_id"],
            ["teams.id"],
            name=op.f("fk_channel_connections_team_id_teams"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_channel_connections_user_id_users"),
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_channel_connections_team_id", "channel_connections", ["team_id"])

    op.create_table(
        "channel_identities",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("connection_id", sa.Uuid(), nullable=False),
        sa.Column("external_id", sa.String(length=255), nullable=False),
        sa.Column("display_name", sa.String(length=255), nullable=False),
        sa.Column("is_group", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("ovo_user_id", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_channel_identities")),
        sa.ForeignKeyConstraint(
            ["connection_id"],
            ["channel_connections.id"],
            name=op.f("fk_channel_identities_connection_id_channel_connections"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["ovo_user_id"],
            ["users.id"],
            name=op.f("fk_channel_identities_ovo_user_id_users"),
            ondelete="SET NULL",
        ),
    )
    op.create_index(
        "uq_channel_identities_connection_external",
        "channel_identities",
        ["connection_id", "external_id"],
        unique=True,
    )

    op.create_table(
        "channel_session_bindings",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("connection_id", sa.Uuid(), nullable=False),
        sa.Column("external_chat_id", sa.String(length=255), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("is_group", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_channel_session_bindings")),
        sa.ForeignKeyConstraint(
            ["connection_id"],
            ["channel_connections.id"],
            name=op.f("fk_channel_session_bindings_connection_id_channel_connections"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["sessions.id"],
            name=op.f("fk_channel_session_bindings_session_id_sessions"),
            ondelete="CASCADE",
        ),
    )
    op.create_index(
        "uq_channel_session_bindings_connection_chat",
        "channel_session_bindings",
        ["connection_id", "external_chat_id"],
        unique=True,
    )

    op.create_table(
        "mcp_servers",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=True),
        sa.Column("tier", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("transport", sa.String(length=32), nullable=False),
        sa.Column("url", sa.String(length=512), nullable=True),
        sa.Column("device_id", sa.Uuid(), nullable=True),
        sa.Column("credentials", sa.Text(), nullable=True),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=False),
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
        sa.PrimaryKeyConstraint("id", name=op.f("pk_mcp_servers")),
        sa.ForeignKeyConstraint(
            ["team_id"],
            ["teams.id"],
            name=op.f("fk_mcp_servers_team_id_teams"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_mcp_servers_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["device_id"],
            ["devices.id"],
            name=op.f("fk_mcp_servers_device_id_devices"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_mcp_servers_created_by_users"),
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_mcp_servers_team_id", "mcp_servers", ["team_id"])
    op.create_index("ix_mcp_servers_user_id", "mcp_servers", ["user_id"])
    op.create_index(
        "uq_mcp_servers_team_name",
        "mcp_servers",
        ["team_id", "name"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("uq_mcp_servers_team_name", table_name="mcp_servers")
    op.drop_index("ix_mcp_servers_user_id", table_name="mcp_servers")
    op.drop_index("ix_mcp_servers_team_id", table_name="mcp_servers")
    op.drop_table("mcp_servers")

    op.drop_index(
        "uq_channel_session_bindings_connection_chat", table_name="channel_session_bindings"
    )
    op.drop_table("channel_session_bindings")

    op.drop_index(
        "uq_channel_identities_connection_external", table_name="channel_identities"
    )
    op.drop_table("channel_identities")

    op.drop_index("ix_channel_connections_team_id", table_name="channel_connections")
    op.drop_table("channel_connections")
