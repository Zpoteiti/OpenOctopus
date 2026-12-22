"""Drop share_org_models, add fine-grained org ACL columns & per-job automation models.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-22
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_column("teams", "share_org_models")
    op.add_column(
        "org_groups",
        sa.Column("allowed_device_ids", postgresql.JSONB(), nullable=True),
    )
    op.add_column(
        "org_groups",
        sa.Column("allowed_workspace_ids", postgresql.JSONB(), nullable=True),
    )
    op.add_column(
        "automation_jobs",
        sa.Column(
            "model_connection_id",
            sa.Uuid(),
            sa.ForeignKey("model_connections.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "automation_jobs",
        sa.Column("model_name", sa.String(128), nullable=True),
    )
    op.add_column(
        "automation_jobs",
        sa.Column("model_variant", sa.String(32), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("automation_jobs", "model_variant")
    op.drop_column("automation_jobs", "model_name")
    op.drop_column("automation_jobs", "model_connection_id")
    op.drop_column("org_groups", "allowed_workspace_ids")
    op.drop_column("org_groups", "allowed_device_ids")
    op.add_column(
        "teams",
        sa.Column(
            "share_org_models",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )
