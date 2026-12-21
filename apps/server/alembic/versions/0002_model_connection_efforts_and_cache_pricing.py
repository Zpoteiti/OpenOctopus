"""model_connection_efforts_and_cache_pricing

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-21 23:20:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "model_connections",
        sa.Column(
            "reasoning_effort_levels",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )
    op.add_column(
        "model_connections",
        sa.Column("cost_cache_read_per_1m", sa.Numeric(12, 6), nullable=True),
    )
    op.add_column(
        "model_connections",
        sa.Column("cost_cache_write_per_1m", sa.Numeric(12, 6), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("model_connections", "cost_cache_write_per_1m")
    op.drop_column("model_connections", "cost_cache_read_per_1m")
    op.drop_column("model_connections", "reasoning_effort_levels")
