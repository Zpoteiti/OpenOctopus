"""Add main-thread kind, active_thread_id, side quests, and message rewind columns.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-22
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "sessions",
        sa.Column(
            "kind",
            sa.String(16),
            nullable=False,
            server_default=sa.text("'session'"),
        ),
    )
    op.add_column(
        "sessions",
        sa.Column("active_thread_id", sa.Uuid(), nullable=True),
    )
    op.add_column(
        "sessions",
        sa.Column(
            "parent_session_id",
            sa.Uuid(),
            sa.ForeignKey("sessions.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index("ix_sessions_team_kind", "sessions", ["team_id", "kind"])

    op.add_column("messages", sa.Column("thread_id", sa.Uuid(), nullable=True))
    op.add_column("messages", sa.Column("checkpoint_id", sa.String(128), nullable=True))

    # Data hygiene: mark channel-bound sessions explicitly and drop throwaway
    # personal Web sessions from pre-launch testing (0 real users).
    op.execute(
        "UPDATE sessions SET kind = 'channel' "
        "WHERE id IN (SELECT session_id FROM channel_session_bindings)"
    )
    op.execute(
        "DELETE FROM sessions "
        "WHERE kind = 'session' AND is_group = false "
        "AND team_id IN (SELECT id FROM teams WHERE is_personal = true)"
    )


def downgrade() -> None:
    op.drop_column("messages", "checkpoint_id")
    op.drop_column("messages", "thread_id")
    op.drop_index("ix_sessions_team_kind", table_name="sessions")
    op.drop_column("sessions", "parent_session_id")
    op.drop_column("sessions", "active_thread_id")
    op.drop_column("sessions", "kind")
