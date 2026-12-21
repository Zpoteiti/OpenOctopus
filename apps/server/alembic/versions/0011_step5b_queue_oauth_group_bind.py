"""Step 5 Wave 5B: pending message queue, MCP OAuth tokens, group bind tokens.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-21
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "session_pending_messages",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("message_id", sa.Uuid(), nullable=True),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("attachments", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("connection_id", sa.Uuid(), nullable=True),
        sa.Column("model_name", sa.String(length=128), nullable=True),
        sa.Column("variant", sa.String(length=32), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="queued"),
        sa.Column("priority", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["message_id"], ["messages.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["session_id"], ["sessions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["team_id"], ["teams.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_session_pending_session_status",
        "session_pending_messages",
        ["session_id", "status", "created_at"],
    )
    op.create_index(
        "ix_session_pending_team_id", "session_pending_messages", ["team_id"]
    )

    op.add_column(
        "channel_identities",
        sa.Column("invite_dm_sent_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_table(
        "channel_bind_tokens",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("identity_id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["identity_id"], ["channel_identities.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["team_id"], ["teams.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_channel_bind_tokens_hash",
        "channel_bind_tokens",
        ["token_hash"],
        unique=True,
    )
    op.create_index(
        "ix_channel_bind_tokens_identity_id", "channel_bind_tokens", ["identity_id"]
    )

    op.add_column(
        "mcp_servers",
        sa.Column(
            "auth_mode",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'static'"),
        ),
    )

    op.create_table(
        "mcp_oauth_tokens",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("server_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("client_info", sa.Text(), nullable=True),
        sa.Column("tokens", sa.Text(), nullable=True),
        sa.Column("pending_state", sa.String(length=128), nullable=True),
        sa.Column("pending_verifier", sa.Text(), nullable=True),
        sa.Column("pending_redirect_uri", sa.String(length=512), nullable=True),
        sa.Column("pending_token_endpoint", sa.String(length=512), nullable=True),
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
        sa.ForeignKeyConstraint(["server_id"], ["mcp_servers.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_mcp_oauth_tokens_server_user",
        "mcp_oauth_tokens",
        ["server_id", "user_id"],
        unique=True,
    )
    op.create_index(
        "ix_mcp_oauth_tokens_pending_state", "mcp_oauth_tokens", ["pending_state"]
    )

    op.create_table(
        "session_turn_leases",
        sa.Column("lock_name", sa.String(length=128), nullable=False),
        sa.Column("holder_id", sa.Uuid(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("lock_name"),
    )


def downgrade() -> None:
    op.drop_table("session_turn_leases")
    op.drop_index("ix_mcp_oauth_tokens_pending_state", table_name="mcp_oauth_tokens")
    op.drop_index("uq_mcp_oauth_tokens_server_user", table_name="mcp_oauth_tokens")
    op.drop_table("mcp_oauth_tokens")
    op.drop_column("mcp_servers", "auth_mode")
    op.drop_index("ix_channel_bind_tokens_identity_id", table_name="channel_bind_tokens")
    op.drop_index("uq_channel_bind_tokens_hash", table_name="channel_bind_tokens")
    op.drop_table("channel_bind_tokens")
    op.drop_column("channel_identities", "invite_dm_sent_at")
    op.drop_index("ix_session_pending_team_id", table_name="session_pending_messages")
    op.drop_index("ix_session_pending_session_status", table_name="session_pending_messages")
    op.drop_table("session_pending_messages")
