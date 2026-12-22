"""Org permission groups REST API (v2.1).

A group is a named ACL bundle inside one organization:

- ``allowed_model_connection_ids`` — list of org model-connection UUIDs the
  members may use; ``NULL`` means EVERY org model is allowed.
- ``device_access`` / ``workspace_access`` — ``none`` | ``viewer`` | ``editor``.

Members can list the org's groups; Admin/Owner manages them and membership.
Org membership checks run against ``team_members`` so a group member is always
also a team member.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import delete, select

from ovo_server.api.deps import Ctx, require_team_member
from ovo_server.api.schemas import (
    OrgGroupCreateRequest,
    OrgGroupOut,
    OrgGroupUpdateRequest,
)
from ovo_server.models import OrgGroup, OrgGroupMember, TeamMember, TeamRole
from ovo_server.services.audit import record_audit

router = APIRouter(prefix="/teams", tags=["org-groups"])

MemberGate = Annotated[None, Depends(require_team_member(None))]
AdminGate = Annotated[None, Depends(require_team_member(TeamRole.ADMIN))]


async def _group_out(session: object, group: OrgGroup) -> OrgGroupOut:
    """Serialize a group with its member user ids (typed session kept loose
    because only ``execute`` is used)."""
    from sqlalchemy.ext.asyncio import AsyncSession

    db: AsyncSession = session  # type: ignore[assignment]
    members = (
        await db.execute(
            select(OrgGroupMember.user_id)
            .where(OrgGroupMember.group_id == group.id)
            .order_by(OrgGroupMember.created_at.asc(), OrgGroupMember.user_id.asc())
        )
    ).scalars().all()
    allowed = group.allowed_model_connection_ids
    allowed_devices = group.allowed_device_ids
    allowed_workspaces = group.allowed_workspace_ids
    return OrgGroupOut(
        id=group.id,
        team_id=group.team_id,
        name=group.name,
        allowed_model_connection_ids=(
            [uuid.UUID(str(item)) for item in allowed] if allowed is not None else None
        ),
        device_access=group.device_access,
        allowed_device_ids=(
            [uuid.UUID(str(item)) for item in allowed_devices]
            if allowed_devices is not None
            else None
        ),
        workspace_access=group.workspace_access,
        allowed_workspace_ids=(
            [uuid.UUID(str(item)) for item in allowed_workspaces]
            if allowed_workspaces is not None
            else None
        ),
        member_user_ids=list(members),
        created_at=group.created_at,
        updated_at=group.updated_at,
    )


async def _require_group(ctx: Ctx, team_id: uuid.UUID, group_id: uuid.UUID) -> OrgGroup:
    """Load a group scoped to the team; 404 when missing."""
    async with ctx.database.session() as db:
        group = await db.get(OrgGroup, group_id)
        if group is None or group.team_id != team_id:
            raise HTTPException(status_code=404, detail="group not found")
        return group


@router.get("/{team_id}/groups", response_model=list[OrgGroupOut])
async def list_org_groups(
    ctx: Ctx, team_id: uuid.UUID, _gate: MemberGate
) -> list[OrgGroupOut]:
    """Every permission group of the organization (member-visible read)."""
    async with ctx.database.session() as db:
        rows = (
            await db.execute(
                select(OrgGroup)
                .where(OrgGroup.team_id == team_id)
                .order_by(OrgGroup.name.asc())
            )
        ).scalars().all()
        out = [await _group_out(db, group) for group in rows]
        await db.commit()
    return out


@router.post("/{team_id}/groups", response_model=OrgGroupOut, status_code=201)
async def create_org_group(
    ctx: Ctx, team_id: uuid.UUID, payload: OrgGroupCreateRequest, _gate: AdminGate
) -> OrgGroupOut:
    """Create a group (admin/owner). Duplicate names in one org -> 409."""
    name = payload.name.strip()
    async with ctx.database.session() as db:
        clash = (
            await db.execute(
                select(OrgGroup.id).where(OrgGroup.team_id == team_id, OrgGroup.name == name)
            )
        ).scalar_one_or_none()
        if clash is not None:
            raise HTTPException(status_code=409, detail="group name already exists")
        group = OrgGroup(
            team_id=team_id,
            name=name,
            allowed_model_connection_ids=(
                [str(item) for item in payload.allowed_model_connection_ids]
                if payload.allowed_model_connection_ids is not None
                else None
            ),
            device_access=payload.device_access,
            allowed_device_ids=(
                [str(item) for item in payload.allowed_device_ids]
                if payload.allowed_device_ids is not None
                else None
            ),
            workspace_access=payload.workspace_access,
            allowed_workspace_ids=(
                [str(item) for item in payload.allowed_workspace_ids]
                if payload.allowed_workspace_ids is not None
                else None
            ),
        )
        db.add(group)
        await db.flush()
        await record_audit(
            db,
            action="org_groups.create",
            resource=f"org_groups/{group.id}",
            user_id=ctx.user.user_id,
            team_id=team_id,
            detail={"name": group.name, "device_access": group.device_access},
        )
        await db.commit()
        out = await _group_out(db, group)
    return out


@router.patch("/{team_id}/groups/{group_id}", response_model=OrgGroupOut)
async def update_org_group(
    ctx: Ctx,
    team_id: uuid.UUID,
    group_id: uuid.UUID,
    payload: OrgGroupUpdateRequest,
    _gate: AdminGate,
) -> OrgGroupOut:
    """Update name / model whitelist / access levels (admin/owner)."""
    async with ctx.database.session() as db:
        group = await db.get(OrgGroup, group_id)
        if group is None or group.team_id != team_id:
            raise HTTPException(status_code=404, detail="group not found")
        if payload.name is not None:
            name = payload.name.strip()
            clash = (
                await db.execute(
                    select(OrgGroup.id).where(
                        OrgGroup.team_id == team_id,
                        OrgGroup.name == name,
                        OrgGroup.id != group.id,
                    )
                )
            ).scalar_one_or_none()
            if clash is not None:
                raise HTTPException(status_code=409, detail="group name already exists")
            group.name = name
        if "allowed_model_connection_ids" in payload.model_fields_set:
            group.allowed_model_connection_ids = (
                [str(item) for item in payload.allowed_model_connection_ids]
                if payload.allowed_model_connection_ids is not None
                else None
            )
        if payload.device_access is not None:
            group.device_access = payload.device_access
        if "allowed_device_ids" in payload.model_fields_set:
            group.allowed_device_ids = (
                [str(item) for item in payload.allowed_device_ids]
                if payload.allowed_device_ids is not None
                else None
            )
        if payload.workspace_access is not None:
            group.workspace_access = payload.workspace_access
        if "allowed_workspace_ids" in payload.model_fields_set:
            group.allowed_workspace_ids = (
                [str(item) for item in payload.allowed_workspace_ids]
                if payload.allowed_workspace_ids is not None
                else None
            )
        await record_audit(
            db,
            action="org_groups.update",
            resource=f"org_groups/{group.id}",
            user_id=ctx.user.user_id,
            team_id=team_id,
            detail={"name": group.name},
        )
        await db.commit()
        # Fresh SELECT: the UPDATE's ``onupdate`` column is expired after flush
        # (same discipline as sessions.rename_session) — lazy refresh in async
        # context would cross the greenlet boundary.
        fresh = (
            await db.execute(select(OrgGroup).where(OrgGroup.id == group.id))
        ).scalar_one()
        out = await _group_out(db, fresh)
    return out


@router.delete("/{team_id}/groups/{group_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_org_group(
    ctx: Ctx, team_id: uuid.UUID, group_id: uuid.UUID, _gate: AdminGate
) -> None:
    """Delete a group (admin/owner); membership cascades."""
    async with ctx.database.session() as db:
        group = await db.get(OrgGroup, group_id)
        if group is None or group.team_id != team_id:
            raise HTTPException(status_code=404, detail="group not found")
        await record_audit(
            db,
            action="org_groups.delete",
            resource=f"org_groups/{group.id}",
            user_id=ctx.user.user_id,
            team_id=team_id,
            detail={"name": group.name},
        )
        await db.delete(group)
        await db.commit()


@router.put(
    "/{team_id}/groups/{group_id}/members/{user_id}", response_model=OrgGroupOut
)
async def add_group_member(
    ctx: Ctx,
    team_id: uuid.UUID,
    group_id: uuid.UUID,
    user_id: uuid.UUID,
    _gate: AdminGate,
) -> OrgGroupOut:
    """Idempotently add a team member to a group (admin/owner).

    The target must already be a team member of ``team_id`` (404 otherwise).
    """
    async with ctx.database.session() as db:
        group = await db.get(OrgGroup, group_id)
        if group is None or group.team_id != team_id:
            raise HTTPException(status_code=404, detail="group not found")
        is_member = (
            await db.execute(
                select(TeamMember.user_id).where(
                    TeamMember.team_id == team_id, TeamMember.user_id == user_id
                )
            )
        ).scalar_one_or_none()
        if is_member is None:
            raise HTTPException(status_code=404, detail="user is not a team member")
        existing = (
            await db.execute(
                select(OrgGroupMember).where(
                    OrgGroupMember.group_id == group.id, OrgGroupMember.user_id == user_id
                )
            )
        ).scalar_one_or_none()
        if existing is None:
            db.add(OrgGroupMember(group_id=group.id, user_id=user_id))
        await record_audit(
            db,
            action="org_groups.member.add",
            resource=f"org_groups/{group.id}/members/{user_id}",
            user_id=ctx.user.user_id,
            team_id=team_id,
        )
        await db.commit()
        out = await _group_out(db, group)
    return out


@router.delete(
    "/{team_id}/groups/{group_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT
)
async def remove_group_member(
    ctx: Ctx,
    team_id: uuid.UUID,
    group_id: uuid.UUID,
    user_id: uuid.UUID,
    _gate: AdminGate,
) -> None:
    """Remove a user from a group (admin/owner); 404 when not a member."""
    async with ctx.database.session() as db:
        group = await db.get(OrgGroup, group_id)
        if group is None or group.team_id != team_id:
            raise HTTPException(status_code=404, detail="group not found")
        removed = await db.execute(
            delete(OrgGroupMember).where(
                OrgGroupMember.group_id == group.id, OrgGroupMember.user_id == user_id
            )
        )
        if int(getattr(removed, "rowcount", 0) or 0) == 0:
            raise HTTPException(status_code=404, detail="group membership not found")
        await record_audit(
            db,
            action="org_groups.member.remove",
            resource=f"org_groups/{group.id}/members/{user_id}",
            user_id=ctx.user.user_id,
            team_id=team_id,
        )
        await db.commit()
