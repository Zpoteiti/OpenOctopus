"""user_session_prefs_and_favorites

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-22 10:45:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("last_model_connection_id", sa.Uuid(), nullable=True))
    op.add_column("users", sa.Column("last_model_name", sa.String(length=128), nullable=True))
    op.add_column("users", sa.Column("last_model_variant", sa.String(length=32), nullable=True))
    op.add_column(
        "users",
        sa.Column(
            "favorite_models",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    op.add_column("session_members", sa.Column("model_connection_id", sa.Uuid(), nullable=True))
    op.add_column(
        "session_members", sa.Column("model_name", sa.String(length=128), nullable=True)
    )
    op.add_column(
        "session_members", sa.Column("model_variant", sa.String(length=32), nullable=True)
    )
    op.add_column(
        "session_members", sa.Column("permission_mode", sa.String(length=32), nullable=True)
    )
    op.add_column(
        "session_members",
        sa.Column("pending_command", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("session_members", "pending_command")
    op.drop_column("session_members", "permission_mode")
    op.drop_column("session_members", "model_variant")
    op.drop_column("session_members", "model_name")
    op.drop_column("session_members", "model_connection_id")
    op.drop_column("users", "favorite_models")
    op.drop_column("users", "last_model_variant")
    op.drop_column("users", "last_model_name")
    op.drop_column("users", "last_model_connection_id")
