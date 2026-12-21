"""Step 5 Wave 5A: native search toggles and custom SearXNG URL.

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-21
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "enable_native_search",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
    )
    op.add_column(
        "teams",
        sa.Column(
            "enable_native_search",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
    )
    op.add_column(
        "teams",
        sa.Column("searxng_url", sa.String(length=512), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("teams", "searxng_url")
    op.drop_column("teams", "enable_native_search")
    op.drop_column("users", "enable_native_search")
