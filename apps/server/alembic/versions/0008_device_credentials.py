"""persistent device credentials (QA P1-5 fix)

``device_credentials`` — the persistent ``ovo_dev_...`` credential minted at
pairing time, bound to ONE ``(device_id, team_id)``. Only the SHA-256 hash is
stored (same discipline as PATs). The device engine keeps the plaintext and
reconnects with it, so a restart resumes the SAME device record in the SAME
team — no Personal-Space drift, no duplicate ``devices`` rows.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-20

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "device_credentials",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("device_id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_device_credentials")),
        sa.ForeignKeyConstraint(
            ["device_id"],
            ["devices.id"],
            name=op.f("fk_device_credentials_device_id_devices"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["team_id"],
            ["teams.id"],
            name=op.f("fk_device_credentials_team_id_teams"),
            ondelete="CASCADE",
        ),
    )
    op.create_index(
        "uq_device_credentials_token_hash",
        "device_credentials",
        ["token_hash"],
        unique=True,
    )
    op.create_index("ix_device_credentials_device_id", "device_credentials", ["device_id"])
    op.create_index("ix_device_credentials_team_id", "device_credentials", ["team_id"])


def downgrade() -> None:
    op.drop_index("ix_device_credentials_team_id", table_name="device_credentials")
    op.drop_index("ix_device_credentials_device_id", table_name="device_credentials")
    op.drop_index("uq_device_credentials_token_hash", table_name="device_credentials")
    op.drop_table("device_credentials")
