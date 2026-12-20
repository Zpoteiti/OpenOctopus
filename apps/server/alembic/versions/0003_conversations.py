"""conversations (messages table)

Phase 1 conversation persistence:

- ``messages`` — every user/assistant/tool turn plus approval request and
  decision records, tenant-scoped, indexed for unread counting.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-20

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    message_role = sa.Enum("user", "assistant", "tool", "system", name="message_role")
    message_kind = sa.Enum(
        "message", "approval_request", "approval_decision", "system", name="message_kind"
    )

    op.create_table(
        "messages",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("author_id", sa.Uuid(), nullable=True),
        sa.Column("role", message_role, nullable=False),
        sa.Column("kind", message_kind, nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("tool_name", sa.String(length=128), nullable=True),
        sa.Column("tool_call_id", sa.String(length=128), nullable=True),
        sa.Column("detail", sa.dialects.postgresql.JSONB(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_messages")),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["sessions.id"],
            name=op.f("fk_messages_session_id_sessions"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["team_id"],
            ["teams.id"],
            name=op.f("fk_messages_team_id_teams"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["author_id"],
            ["users.id"],
            name=op.f("fk_messages_author_id_users"),
            ondelete="SET NULL",
        ),
    )
    op.create_index(
        "ix_messages_session_created", "messages", ["session_id", "created_at"]
    )
    op.create_index("ix_messages_team_id", "messages", ["team_id"])
    op.create_index("ix_messages_author_id", "messages", ["author_id"])


def downgrade() -> None:
    op.drop_table("messages")
    op.execute("DROP TYPE IF EXISTS message_role")
    op.execute("DROP TYPE IF EXISTS message_kind")
