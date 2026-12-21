"""Device pairing codes and persistent credentials.

- ``device_pairing_codes`` — one-time, 10-minute pairing codes. Only the
  SHA-256 hash is stored (same discipline as PATs): the plaintext is shown
  exactly once at creation and never persisted.
- Cross-user and cross-org sharing lives exclusively in ``device_shares``.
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


class DeviceCredential(Base):
    """Persistent device credential bound to ONE ``(device_id, team_id)`` (QA P1-5).

    Minted at pairing time (only the SHA-256 hash is stored — same discipline
    as PATs). The device engine keeps it and reconnects with it, so a restart
    resumes the SAME device record in the SAME team: no Personal-Space drift,
    no duplicate ``devices`` rows. ``--token`` (JWT/PAT) pairing stays fully
    supported for interactive flows.
    """

    __tablename__ = "device_credentials"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    device_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("devices.id", ondelete="CASCADE"), nullable=False
    )
    team_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE"), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("uq_device_credentials_token_hash", "token_hash", unique=True),
        Index("ix_device_credentials_device_id", "device_id"),
        Index("ix_device_credentials_team_id", "team_id"),
    )
