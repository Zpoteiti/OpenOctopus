"""Zero-orphan account deletion with mandatory resource disposition."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ovo_server.api.schemas import ResourceDisposition
from ovo_server.core.security import verify_password
from ovo_server.models import CloudWorkspace, Device, Team, User, WorkspaceShare
from ovo_server.services.audit import record_audit
from ovo_server.services.device_service import transfer_device_ownership
from ovo_server.services.team_service import get_personal_team
from ovo_server.services.workspace_service import delete_workspace, transfer_workspace_ownership


class UnresolvedResourcesError(Exception):
    """Raised when one or more owned devices/workspaces lack a valid disposition."""

    def __init__(self, devices: list[str], workspaces: list[str]) -> None:
        super().__init__("all owned devices and workspaces must be transferred or deleted")
        self.unresolved_devices = devices
        self.unresolved_workspaces = workspaces


async def _owned_non_auto_workspaces(
    session: AsyncSession, *, user_id: uuid.UUID
) -> list[CloudWorkspace]:
    """Owned workspaces requiring explicit disposition (skips unshared default personal)."""
    rows = (
        await session.execute(
            select(CloudWorkspace).where(CloudWorkspace.owner_user_id == user_id)
        )
    ).scalars().all()
    requiring_disposition: list[CloudWorkspace] = []
    for ws in rows:
        if not ws.is_default:
            requiring_disposition.append(ws)
            continue
        has_share = (
            await session.execute(
                select(WorkspaceShare.id).where(WorkspaceShare.workspace_id == ws.id).limit(1)
            )
        ).scalar_one_or_none()
        if has_share is not None:
            requiring_disposition.append(ws)
    return requiring_disposition


async def list_owned_resources(
    session: AsyncSession, *, user_id: uuid.UUID
) -> dict[str, list[dict[str, Any]]]:
    devices = (
        await session.execute(select(Device).where(Device.user_id == user_id))
    ).scalars().all()
    workspaces = await _owned_non_auto_workspaces(session, user_id=user_id)
    return {
        "devices": [
            {"id": str(d.id), "name": d.name, "platform": d.platform} for d in devices
        ],
        "workspaces": [
            {"id": str(w.id), "name": w.name, "s3_prefix": w.s3_prefix} for w in workspaces
        ],
    }


async def delete_account_with_dispositions(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    password: str,
    device_dispositions: list[ResourceDisposition],
    workspace_dispositions: list[ResourceDisposition],
) -> None:
    user = await session.get(User, user_id)
    if user is None:
        raise LookupError("user not found")
    if not verify_password(user.password_hash, password):
        raise PermissionError("invalid password")

    devices = (
        await session.execute(select(Device).where(Device.user_id == user_id))
    ).scalars().all()
    workspaces = await _owned_non_auto_workspaces(session, user_id=user_id)

    dev_map = {d.id: d for d in device_dispositions}
    ws_map = {w.id: w for w in workspace_dispositions}

    unresolved_devices: list[str] = []
    unresolved_workspaces: list[str] = []

    for dev in devices:
        disp = dev_map.get(dev.id)
        if disp is None:
            unresolved_devices.append(str(dev.id))
            continue
        if disp.action == "transfer":
            if disp.target_user_id is None or disp.target_user_id == user_id:
                unresolved_devices.append(str(dev.id))
                continue
            target = await session.get(User, disp.target_user_id)
            if target is None:
                unresolved_devices.append(str(dev.id))

    for ws in workspaces:
        disp = ws_map.get(ws.id)
        if disp is None:
            unresolved_workspaces.append(str(ws.id))
            continue
        if disp.action == "transfer":
            if disp.target_user_id is None or disp.target_user_id == user_id:
                unresolved_workspaces.append(str(ws.id))
                continue
            target = await session.get(User, disp.target_user_id)
            if target is None:
                unresolved_workspaces.append(str(ws.id))

    if unresolved_devices or unresolved_workspaces:
        raise UnresolvedResourcesError(unresolved_devices, unresolved_workspaces)

    for dev in devices:
        disp = dev_map[dev.id]
        if disp.action == "transfer" and disp.target_user_id is not None:
            await transfer_device_ownership(
                session,
                device=dev,
                new_owner_user_id=disp.target_user_id,
                actor_id=user_id,
            )
        else:
            await record_audit(
                session,
                action="devices.delete",
                resource=f"devices/{dev.id}",
                user_id=user_id,
                team_id=dev.team_id,
                detail={"name": dev.name, "reason": "account_deletion"},
            )
            await session.delete(dev)

    for ws in workspaces:
        disp = ws_map[ws.id]
        if disp.action == "transfer" and disp.target_user_id is not None:
            await transfer_workspace_ownership(
                session,
                workspace=ws,
                new_owner_user_id=disp.target_user_id,
                actor_id=user_id,
            )
        else:
            await delete_workspace(session, workspace=ws, actor_id=user_id)

    await session.flush()
    personal_team: Team | None = await get_personal_team(session, user_id=user_id)
    if personal_team is not None:
        await session.delete(personal_team)
    await record_audit(
        session,
        action="auth.account.delete",
        resource=f"users/{user_id}",
        user_id=None,
        detail={
            "transferred_or_deleted_devices": len(devices),
            "transferred_or_deleted_workspaces": len(workspaces),
        },
    )
    await session.delete(user)
    await session.flush()
