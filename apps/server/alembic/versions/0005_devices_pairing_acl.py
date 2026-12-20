"""devices pairing codes and cross-team grants

Phase 2 device layer:

- ``device_pairing_codes`` — one-time, 10-minute pairing codes. Only the
  SHA-256 hash is stored (same discipline as PATs); ``used_at`` marks the
  single redemption.
- ``device_grants`` — devices are private to their home team by default; a
  grant row lets another team call the device over the NATS Device RPC v4
  bridge. Unique ``(device_id, team_id)`` prevents duplicate grants.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-20

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "device_pairing_codes",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column("code_hash", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_device_pairing_codes")),
        sa.ForeignKeyConstraint(
            ["team_id"],
            ["teams.id"],
            name=op.f("fk_device_pairing_codes_team_id_teams"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_device_pairing_codes_created_by_users"),
            ondelete="CASCADE",
        ),
    )
    op.create_index(
        "uq_device_pairing_codes_code_hash",
        "device_pairing_codes",
        ["code_hash"],
        unique=True,
    )
    op.create_index("ix_device_pairing_codes_team_id", "device_pairing_codes", ["team_id"])

    op.create_table(
        "device_grants",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("device_id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("granted_by", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_device_grants")),
        sa.ForeignKeyConstraint(
            ["device_id"],
            ["devices.id"],
            name=op.f("fk_device_grants_device_id_devices"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["team_id"],
            ["teams.id"],
            name=op.f("fk_device_grants_team_id_teams"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["granted_by"],
            ["users.id"],
            name=op.f("fk_device_grants_granted_by_users"),
            ondelete="CASCADE",
        ),
    )
    op.create_index(
        "uq_device_grants_device_team",
        "device_grants",
        ["device_id", "team_id"],
        unique=True,
    )
    op.create_index("ix_device_grants_team_id", "device_grants", ["team_id"])


def downgrade() -> None:
    op.drop_index("ix_device_grants_team_id", table_name="device_grants")
    op.drop_index("uq_device_grants_device_team", table_name="device_grants")
    op.drop_table("device_grants")

    op.drop_index("ix_device_pairing_codes_team_id", table_name="device_pairing_codes")
    op.drop_index("uq_device_pairing_codes_code_hash", table_name="device_pairing_codes")
    op.drop_table("device_pairing_codes")
