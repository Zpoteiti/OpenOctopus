"""Device pairing and cross-team grants (Phase 2).

- ``device_pairing_codes`` — one-time, 10-minute pairing codes. Only the
  SHA-256 hash is stored (same discipline as PATs): the plaintext is shown
  exactly once at creation and never persisted.
- ``device_grants`` — a device is **private to its home team** by default;
  this table records explicit grants that let another team call it over the
  Device RPC v4 bridge (never the pairing secret, never capabilities).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    String,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from ovo_server.models.core import Base, _uuid4


class DevicePairingCode(Base):
    """Short-lived one-time pairing code (hash only, 10-minute TTL)."""

    __tablename__ = "device_pairing_codes"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE"), nullable=False
    )
    # The user who created the code; the paired device is owned by this user.
    created_by: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("uq_device_pairing_codes_code_hash", "code_hash", unique=True),
        Index("ix_device_pairing_codes_team_id", "team_id"),
    )


class DeviceGrant(Base):
    """Explicit cross-team access grant: ``device_id`` may be called by ``team_id``."""

    __tablename__ = "device_grants"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    device_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("devices.id", ondelete="CASCADE"), nullable=False
    )
    team_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE"), nullable=False
    )
    granted_by: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("uq_device_grants_device_team", "device_id", "team_id", unique=True),
        Index("ix_device_grants_team_id", "team_id"),
    )
