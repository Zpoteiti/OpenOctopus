"""Device pairing, grants and access policy (Phase 2 device layer).

Pairing discipline mirrors PATs: the pairing code plaintext is shown exactly
once (at creation) and only its SHA-256 hash is persisted; codes are
one-time (``used_at``) and expire after 10 minutes.

Access rule enforced everywhere (REST gates, Device RPC, CompositeBackend
routing): a device is reachable by its **home team** by default, plus any
team holding an explicit ``device_grants`` row. Nothing else.

Online semantics (Phase 3 P3-PR0): a device is ONLINE iff its
``last_seen_at`` is fresher than :data:`DEVICE_ONLINE_WINDOW_SECONDS`. The
WS gateway clears ``last_seen_at`` on clean disconnect, so every replica
observes the transition immediately; the window covers unclean crashes.
``is_device_online`` is the single source of truth for REST + agent routing.
"""

from __future__ import annotations

import secrets
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ovo_server.core.config import Settings
from ovo_server.core.security import generate_pat, hash_token
from ovo_server.models import Device, DeviceCredential, DeviceGrant, DevicePairingCode
from ovo_server.services.audit import record_audit

#: Pairing codes are short-lived and single-use (blueprint: 10 minutes).
PAIRING_CODE_TTL_SECONDS = 600

#: A device counts as online when its ``last_seen_at`` is fresher than this.
DEVICE_ONLINE_WINDOW_SECONDS = 30.0


def is_device_online(device: Device) -> bool:
    """Single source of truth for device liveness (REST + agent routing).

    ``last_seen_at is None`` (never seen / cleared on disconnect) is offline.
    Naive timestamps are assumed UTC; PG ``DateTime(timezone=True)`` yields
    tz-aware values in production.
    """
    last_seen = device.last_seen_at
    if last_seen is None:
        return False
    if last_seen.tzinfo is None:
        last_seen = last_seen.replace(tzinfo=UTC)
    return (datetime.now(UTC) - last_seen).total_seconds() <= DEVICE_ONLINE_WINDOW_SECONDS


class PairingCodeError(Exception):
    """Raised when a pairing code is unknown, expired or already used."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def generate_pairing_code() -> str:
    """Create a one-time pairing code plaintext (8 uppercase hex chars)."""
    return secrets.token_hex(4).upper()


async def create_pairing_code(
    session: AsyncSession,
    *,
    team_id: uuid.UUID,
    user_id: uuid.UUID,
) -> tuple[str, DevicePairingCode]:
    """Issue a pairing code; returns ``(plaintext_shown_once, row)``."""
    now = datetime.now(UTC)
    plaintext = generate_pairing_code()
    row = DevicePairingCode(
        team_id=team_id,
        created_by=user_id,
        code_hash=hash_token(plaintext),
        expires_at=now + timedelta(seconds=PAIRING_CODE_TTL_SECONDS),
    )
    session.add(row)
    await session.flush()

    await record_audit(
        session,
        action="devices.pairing_code.create",
        resource=f"devices/pairing-codes/{row.id}",
        user_id=user_id,
        team_id=team_id,
        detail={"ttl_seconds": PAIRING_CODE_TTL_SECONDS, "one_time": True},
    )
    return plaintext, row


async def redeem_pairing_code(
    session: AsyncSession, code: str
) -> DevicePairingCode:
    """Atomically redeem a one-time code; raises :class:`PairingCodeError`."""
    result = await session.execute(
        select(DevicePairingCode)
        .where(DevicePairingCode.code_hash == hash_token(code.strip()))
        .with_for_update()
    )
    row = result.scalar_one_or_none()
    if row is None:
        raise PairingCodeError("unknown code")

    if row.used_at is not None:
        raise PairingCodeError("code already used")

    expires_at = row.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    if expires_at < datetime.now(UTC):
        raise PairingCodeError("code expired")

    row.used_at = datetime.now(UTC)
    return row


async def can_access_device(
    session: AsyncSession, device: Device, team_id: uuid.UUID
) -> bool:
    """Home team, or an explicit grant row — nothing else."""
    if device.team_id == team_id:
        return True
    result = await session.execute(
        select(DeviceGrant.id)
        .where(DeviceGrant.device_id == device.id, DeviceGrant.team_id == team_id)
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


async def list_accessible_devices(
    session: AsyncSession, team_id: uuid.UUID
) -> list[Device]:
    """Devices whose home team is ``team_id``, plus every granted device."""
    home = await session.execute(select(Device).where(Device.team_id == team_id))
    devices = list(home.scalars().all())

    granted = await session.execute(
        select(Device)
        .join(DeviceGrant, DeviceGrant.device_id == Device.id)
        .where(DeviceGrant.team_id == team_id)
    )
    known = {device.id for device in devices}
    for device in granted.scalars().all():
        if device.id not in known:
            devices.append(device)
    devices.sort(key=lambda d: d.created_at)
    return devices


async def grant_device_to_team(
    session: AsyncSession,
    *,
    device: Device,
    team_id: uuid.UUID,
    granted_by: uuid.UUID,
) -> DeviceGrant:
    """Idempotently grant ``team_id`` access to ``device``."""
    existing = await session.execute(
        select(DeviceGrant).where(
            DeviceGrant.device_id == device.id, DeviceGrant.team_id == team_id
        )
    )
    row = existing.scalar_one_or_none()
    if row is not None:
        return row

    row = DeviceGrant(device_id=device.id, team_id=team_id, granted_by=granted_by)
    session.add(row)
    await session.flush()
    await record_audit(
        session,
        action="devices.grant.create",
        resource=f"devices/{device.id}/grants/{team_id}",
        user_id=granted_by,
        team_id=device.team_id,
        detail={"granted_team_id": str(team_id)},
    )
    return row


async def revoke_device_grant(
    session: AsyncSession,
    *,
    device_id: uuid.UUID,
    team_id: uuid.UUID,
    actor_id: uuid.UUID | None = None,
    home_team_id: uuid.UUID | None = None,
) -> bool:
    """Remove a grant; returns False when none existed."""
    result = await session.execute(
        select(DeviceGrant).where(
            DeviceGrant.device_id == device_id, DeviceGrant.team_id == team_id
        )
    )
    row = result.scalar_one_or_none()
    if row is None:
        return False
    await session.delete(row)
    await record_audit(
        session,
        action="devices.grant.revoke",
        resource=f"devices/{device_id}/grants/{team_id}",
        user_id=actor_id,
        team_id=home_team_id or team_id,
        detail={"revoked_team_id": str(team_id)},
    )
    return True


# -- persistent device credentials (QA P1-5) --------------------------------------


async def issue_device_credential(
    session: AsyncSession,
    settings: Settings,
    *,
    device: Device,
) -> tuple[str, DeviceCredential]:
    """Mint the persistent device credential bound to ``(device.id, device.team_id)``.

    Returns ``(plaintext_shown_once, row)``; only the SHA-256 hash is persisted
    (same discipline as PATs). Idempotent per device: an existing credential is
    reused, never duplicated.
    """
    existing = await session.execute(
        select(DeviceCredential).where(DeviceCredential.device_id == device.id)
    )
    row = existing.scalar_one_or_none()
    if row is not None:
        return "", row  # already minted: the plaintext is unrecoverable by design

    plaintext, token_hash = generate_pat(settings.device_credential_prefix)
    row = DeviceCredential(
        device_id=device.id,
        team_id=device.team_id,
        token_hash=token_hash,
    )
    session.add(row)
    await session.flush()

    await record_audit(
        session,
        action="devices.credential.issue",
        resource=f"devices/{device.id}/credentials/{row.id}",
        user_id=device.user_id,
        team_id=device.team_id,
        detail={"device_id": str(device.id), "prefix": settings.device_credential_prefix},
    )
    return plaintext, row


async def resolve_device_credential(
    session: AsyncSession, settings: Settings, plaintext: str
) -> Device | None:
    """Resolve a device credential to its device; None when unknown.

    Bumps ``last_used_at`` so presence/audit trails reflect real connections.
    """
    token_hash = hash_token(plaintext.strip())
    result = await session.execute(
        select(DeviceCredential).where(DeviceCredential.token_hash == token_hash)
    )
    row = result.scalar_one_or_none()
    if row is None:
        return None
    row.last_used_at = datetime.now(UTC)
    return await session.get(Device, row.device_id)
