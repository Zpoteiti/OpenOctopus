"""memory versioning (SOUL.md / MEMORY.md documents)

Phase 1 semantic memory upgrades on ``memory_items``:

- ``version``       — monotonically increasing per document key.
- ``document_key``  — "SOUL.md" / "MEMORY.md" for versioned documents; NULL
  for plain notes.
- ``is_current``    — only one row per (team, document_key) is current.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-20

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "memory_items",
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
    )
    op.add_column("memory_items", sa.Column("document_key", sa.String(length=64), nullable=True))
    op.add_column(
        "memory_items",
        sa.Column("is_current", sa.Boolean(), server_default=sa.text("true"), nullable=False),
    )
    op.create_index(
        "ix_memory_items_team_document",
        "memory_items",
        ["team_id", "document_key", "is_current"],
    )


def downgrade() -> None:
    op.drop_index("ix_memory_items_team_document", table_name="memory_items")
    op.drop_column("memory_items", "is_current")
    op.drop_column("memory_items", "document_key")
    op.drop_column("memory_items", "version")
