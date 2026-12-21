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
from ovo_server.models import (
    Device,
    DeviceCredential,
    DeviceGrant,
    DevicePairingCode,
    DeviceShare,
    Team,
    TeamMember,
    User,
)
from ovo_server.services.audit import record_audit

RESOURCE_ROLE_RANK: dict[str, int] = {
    "viewer": 1,
    "editor": 2,
    "owner": 3,
}


def _higher_role(current: str | None, candidate: str) -> str:
    if current is None:
        return candidate
    if RESOURCE_ROLE_RANK.get(candidate, 0) > RESOURCE_ROLE_RANK.get(current, 0):
        return candidate
    return current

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
    # Mirror legacy org grant into device_shares as editor.
    existing_share = (
        await session.execute(
            select(DeviceShare).where(
                DeviceShare.device_id == device.id,
                DeviceShare.grantee_type == "org",
                DeviceShare.grantee_id == team_id,
            )
        )
    ).scalar_one_or_none()
    if existing_share is None:
        session.add(
            DeviceShare(
                device_id=device.id,
                grantee_type="org",
                grantee_id=team_id,
                role="editor",
                granted_by=granted_by,
            )
        )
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
    share_res = await session.execute(
        select(DeviceShare).where(
            DeviceShare.device_id == device_id,
            DeviceShare.grantee_type == "org",
            DeviceShare.grantee_id == team_id,
        )
    )
    share = share_res.scalar_one_or_none()
    if share is not None:
        await session.delete(share)
    await record_audit(
        session,
        action="devices.grant.revoke",
        resource=f"devices/{device_id}/grants/{team_id}",
        user_id=actor_id,
        team_id=home_team_id or team_id,
        detail={"revoked_team_id": str(team_id)},
    )
    return True


# -- Step 4: 3-tier device sharing, Invoker Union & ownership transfer --------


async def resolve_device_role(
    session: AsyncSession,
    device: Device,
    *,
    user_id: uuid.UUID,
    active_team_id: uuid.UUID | None = None,
) -> str | None:
    """Effective role = ``max(owner, direct user share, org shares)``.

    Hard privacy invariant: a device homed in a personal space NEVER grants
    implicit access to another user via home-team lookup.
    """
    if device.user_id == user_id:
        return "owner"

    team_rows = (
        await session.execute(
            select(Team.id, Team.is_personal)
            .join(TeamMember, TeamMember.team_id == Team.id)
            .where(TeamMember.user_id == user_id)
        )
    ).all()
    all_member_team_ids = {row.id for row in team_rows}
    member_org_ids = {row.id for row in team_rows if not row.is_personal}

    best: str | None = None
    shares = (
        await session.execute(select(DeviceShare).where(DeviceShare.device_id == device.id))
    ).scalars().all()
    for share in shares:
        if (share.grantee_type == "user" and share.grantee_id == user_id) or (
            share.grantee_type == "org" and share.grantee_id in all_member_team_ids
        ):
            best = _higher_role(best, share.role)

    # Backward compat: active non-personal org home, OR explicit legacy device_grant
    # on any team (including personal space) the user is a member of.
    if active_team_id is not None and active_team_id in all_member_team_ids:
        if active_team_id in member_org_ids and device.team_id == active_team_id:
            home_team = await session.get(Team, device.team_id)
            if home_team is None or not home_team.is_personal:
                best = _higher_role(best, "editor")
        legacy_grant = (
            await session.execute(
                select(DeviceGrant.id).where(
                    DeviceGrant.device_id == device.id,
                    DeviceGrant.team_id == active_team_id,
                )
            )
        ).scalar_one_or_none()
        if legacy_grant is not None:
            best = _higher_role(best, "editor")

    return best


async def list_devices_for_invoker(
    session: AsyncSession, *, user_id: uuid.UUID, team_id: uuid.UUID
) -> list[tuple[Device, str]]:
    """Invoker Union: own ∪ direct shares ∪ org shares ∪ active org devices."""
    team_rows = (
        await session.execute(
            select(Team.id, Team.is_personal)
            .join(TeamMember, TeamMember.team_id == Team.id)
            .where(TeamMember.user_id == user_id)
        )
    ).all()
    all_member_team_ids = {row.id for row in team_rows}
    member_org_ids = {row.id for row in team_rows if not row.is_personal}

    roles_by_id: dict[uuid.UUID, str] = {}
    devices_by_id: dict[uuid.UUID, Device] = {}

    def _add(dev: Device, role: str) -> None:
        devices_by_id[dev.id] = dev
        roles_by_id[dev.id] = _higher_role(roles_by_id.get(dev.id), role)

    # 1) Devices owned directly by user.
    owned = (
        await session.execute(select(Device).where(Device.user_id == user_id))
    ).scalars().all()
    for dev in owned:
        _add(dev, "owner")

    # 2) Direct user shares.
    user_shares = (
        await session.execute(
            select(Device, DeviceShare.role)
            .join(DeviceShare, DeviceShare.device_id == Device.id)
            .where(DeviceShare.grantee_type == "user", DeviceShare.grantee_id == user_id)
        )
    ).all()
    for dev, role in user_shares:
        _add(dev, str(role))

    # 3) Explicit org/team shares across all teams the user belongs to.
    if all_member_team_ids:
        org_shares = (
            await session.execute(
                select(Device, DeviceShare.role)
                .join(DeviceShare, DeviceShare.device_id == Device.id)
                .where(
                    DeviceShare.grantee_type == "org",
                    DeviceShare.grantee_id.in_(all_member_team_ids),
                )
            )
        ).all()
        for dev, role in org_shares:
            _add(dev, str(role))

    # 4) Active non-personal org home devices & explicit legacy grants on active team.
    if team_id in member_org_ids:
        org_devices = (
            await session.execute(select(Device).where(Device.team_id == team_id))
        ).scalars().all()
        for dev in org_devices:
            _add(dev, "editor")
    if team_id in all_member_team_ids:
        legacy_granted = (
            await session.execute(
                select(Device)
                .join(DeviceGrant, DeviceGrant.device_id == Device.id)
                .where(DeviceGrant.team_id == team_id)
            )
        ).scalars().all()
        for dev in legacy_granted:
            _add(dev, "editor")

    ordered = sorted(devices_by_id.values(), key=lambda d: d.created_at)
    return [(dev, roles_by_id[dev.id]) for dev in ordered]


async def list_devices_for_invoker_all_orgs(
    session: AsyncSession, *, user_id: uuid.UUID
) -> list[tuple[Device, str]]:
    """v2.1 FULL invoker union for the global device popover.

    Same discipline as :func:`list_devices_for_invoker`, but the org-home and
    legacy-grant tiers span EVERY team the user belongs to (no single active
    team): owned devices ∪ direct user shares ∪ org shares across all member
    teams ∪ home devices of every non-personal org ∪ legacy grants on every
    member team. Results are deduplicated by device id with the highest
    effective role.
    """
    base_pairs = await list_devices_for_invoker(
        session, user_id=user_id, team_id=uuid.UUID(int=0)
    )
    devices_by_id: dict[uuid.UUID, Device] = {dev.id: dev for dev, _role in base_pairs}
    roles_by_id: dict[uuid.UUID, str] = {dev.id: role for dev, role in base_pairs}

    def _add(dev: Device, role: str) -> None:
        devices_by_id[dev.id] = dev
        roles_by_id[dev.id] = _higher_role(roles_by_id.get(dev.id), role)

    team_rows = (
        await session.execute(
            select(Team.id, Team.is_personal)
            .join(TeamMember, TeamMember.team_id == Team.id)
            .where(TeamMember.user_id == user_id)
        )
    ).all()
    all_member_team_ids = {row.id for row in team_rows}
    member_org_ids = {row.id for row in team_rows if not row.is_personal}

    if member_org_ids:
        org_devices = (
            await session.execute(select(Device).where(Device.team_id.in_(member_org_ids)))
        ).scalars().all()
        for dev in org_devices:
            _add(dev, "editor")

    if all_member_team_ids:
        legacy_granted = (
            await session.execute(
                select(Device)
                .join(DeviceGrant, DeviceGrant.device_id == Device.id)
                .where(DeviceGrant.team_id.in_(all_member_team_ids))
            )
        ).scalars().all()
        for dev in legacy_granted:
            _add(dev, "editor")

    ordered = sorted(devices_by_id.values(), key=lambda d: d.created_at)
    return [(dev, roles_by_id[dev.id]) for dev in ordered]


async def list_device_shares(
    session: AsyncSession, *, device_id: uuid.UUID
) -> list[DeviceShare]:
    result = await session.execute(
        select(DeviceShare)
        .where(DeviceShare.device_id == device_id)
        .order_by(DeviceShare.created_at.asc())
    )
    return list(result.scalars().all())


async def share_device(
    session: AsyncSession,
    *,
    device: Device,
    grantee_type: str,
    grantee_id: uuid.UUID,
    role: str,
    granted_by: uuid.UUID,
) -> DeviceShare:
    if grantee_type not in ("user", "org"):
        raise ValueError("grantee_type must be 'user' or 'org'")
    if role not in RESOURCE_ROLE_RANK:
        raise ValueError("role must be viewer, editor, or owner")

    existing = (
        await session.execute(
            select(DeviceShare).where(
                DeviceShare.device_id == device.id,
                DeviceShare.grantee_type == grantee_type,
                DeviceShare.grantee_id == grantee_id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        existing.role = role
        existing.granted_by = granted_by
        share = existing
    else:
        share = DeviceShare(
            device_id=device.id,
            grantee_type=grantee_type,
            grantee_id=grantee_id,
            role=role,
            granted_by=granted_by,
        )
        session.add(share)

    if grantee_type == "org" and grantee_id != device.team_id:
        legacy = (
            await session.execute(
                select(DeviceGrant).where(
                    DeviceGrant.device_id == device.id,
                    DeviceGrant.team_id == grantee_id,
                )
            )
        ).scalar_one_or_none()
        if legacy is None:
            session.add(
                DeviceGrant(device_id=device.id, team_id=grantee_id, granted_by=granted_by)
            )

    await session.flush()
    await record_audit(
        session,
        action="devices.share.upsert",
        resource=f"devices/{device.id}/shares/{share.id}",
        user_id=granted_by,
        team_id=device.team_id,
        detail={"grantee_type": grantee_type, "grantee_id": str(grantee_id), "role": role},
    )
    return share


async def revoke_device_share(
    session: AsyncSession, *, device: Device, share_id: uuid.UUID, actor_id: uuid.UUID
) -> bool:
    share = await session.get(DeviceShare, share_id)
    if share is None or share.device_id != device.id:
        return False
    if share.grantee_type == "org":
        legacy = (
            await session.execute(
                select(DeviceGrant).where(
                    DeviceGrant.device_id == device.id,
                    DeviceGrant.team_id == share.grantee_id,
                )
            )
        ).scalar_one_or_none()
        if legacy is not None:
            await session.delete(legacy)
    await session.delete(share)
    await record_audit(
        session,
        action="devices.share.revoke",
        resource=f"devices/{device.id}/shares/{share_id}",
        user_id=actor_id,
        team_id=device.team_id,
        detail={"grantee_type": share.grantee_type, "grantee_id": str(share.grantee_id)},
    )
    return True


async def transfer_device_ownership(
    session: AsyncSession,
    *,
    device: Device,
    new_owner_user_id: uuid.UUID,
    actor_id: uuid.UUID,
) -> Device:
    """Transfer device ownership immediately (no recipient consent required)."""
    target_user = await session.get(User, new_owner_user_id)
    if target_user is None:
        raise LookupError("target user not found")

    old_owner_id = device.user_id
    home_team = await session.get(Team, device.team_id)
    device.user_id = new_owner_user_id

    if home_team is not None and home_team.is_personal:
        from ovo_server.services.team_service import get_personal_team

        new_personal = await get_personal_team(session, user_id=new_owner_user_id)
        if new_personal is not None:
            device.team_id = new_personal.id
            creds = (
                await session.execute(
                    select(DeviceCredential).where(DeviceCredential.device_id == device.id)
                )
            ).scalars().all()
            for cred in creds:
                cred.team_id = new_personal.id

    await session.flush()
    await record_audit(
        session,
        action="devices.ownership.transfer",
        resource=f"devices/{device.id}",
        user_id=actor_id,
        team_id=device.team_id,
        detail={
            "from_user_id": str(old_owner_id),
            "to_user_id": str(new_owner_user_id),
        },
    )
    return device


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
