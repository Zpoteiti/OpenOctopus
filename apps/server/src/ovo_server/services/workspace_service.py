"""First-class cloud workspaces with 3-tier sharing and ownership transfer."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ovo_server.models import CloudWorkspace, Team, TeamMember, User, WorkspaceShare
from ovo_server.services.audit import record_audit
from ovo_server.services.device_service import RESOURCE_ROLE_RANK, _higher_role
from ovo_server.services.org_acl import resolve_org_resource_role


async def ensure_default_workspace(
    session: AsyncSession,
    *,
    owner_user_id: uuid.UUID,
    org_id: uuid.UUID | None,
    s3_prefix: str,
    name: str,
) -> CloudWorkspace:
    existing = (
        await session.execute(select(CloudWorkspace).where(CloudWorkspace.s3_prefix == s3_prefix))
    ).scalar_one_or_none()
    if existing is not None:
        return existing
    ws = CloudWorkspace(
        name=name[:128],
        owner_user_id=owner_user_id,
        org_id=org_id,
        s3_prefix=s3_prefix,
        is_default=True,
    )
    session.add(ws)
    await session.flush()
    return ws


async def create_workspace(
    session: AsyncSession,
    *,
    owner_user_id: uuid.UUID,
    name: str,
    org_id: uuid.UUID | None = None,
) -> CloudWorkspace:
    ws_id = uuid.uuid4()
    ws = CloudWorkspace(
        id=ws_id,
        name=name.strip()[:128],
        owner_user_id=owner_user_id,
        org_id=org_id,
        s3_prefix=f"ws/{ws_id}",
        is_default=False,
    )
    session.add(ws)
    await session.flush()
    await record_audit(
        session,
        action="workspaces.create",
        resource=f"workspaces/{ws.id}",
        user_id=owner_user_id,
        team_id=org_id,
        detail={"name": ws.name, "s3_prefix": ws.s3_prefix},
    )
    return ws


async def resolve_workspace_role(
    session: AsyncSession, workspace: CloudWorkspace, *, user_id: uuid.UUID
) -> str | None:
    if workspace.owner_user_id == user_id:
        return "owner"

    team_rows = (
        await session.execute(
            select(Team.id, Team.is_personal)
            .join(TeamMember, TeamMember.team_id == Team.id)
            .where(TeamMember.user_id == user_id)
        )
    ).all()
    member_org_ids = {row.id for row in team_rows if not row.is_personal}

    best: str | None = None
    if workspace.org_id is not None and workspace.org_id in member_org_ids:
        capped = await resolve_org_resource_role(
            session,
            org_id=workspace.org_id,
            user_id=user_id,
            kind="workspace",
            resource_id=workspace.id,
            max_role="editor",
        )
        if capped is not None:
            best = _higher_role(best, capped)

    shares = (
        await session.execute(
            select(WorkspaceShare).where(WorkspaceShare.workspace_id == workspace.id)
        )
    ).scalars().all()
    for share in shares:
        if share.grantee_type == "user" and share.grantee_id == user_id:
            best = _higher_role(best, share.role)
        elif share.grantee_type == "org" and share.grantee_id in member_org_ids:
            capped = await resolve_org_resource_role(
                session,
                org_id=share.grantee_id,
                user_id=user_id,
                kind="workspace",
                resource_id=workspace.id,
                max_role=share.role,
            )
            if capped is not None:
                best = _higher_role(best, capped)
    return best


async def list_workspaces_for_user(
    session: AsyncSession, *, user_id: uuid.UUID
) -> list[tuple[CloudWorkspace, str]]:
    team_rows = (
        await session.execute(
            select(Team.id, Team.is_personal)
            .join(TeamMember, TeamMember.team_id == Team.id)
            .where(TeamMember.user_id == user_id)
        )
    ).all()
    member_org_ids = {row.id for row in team_rows if not row.is_personal}

    by_id: dict[uuid.UUID, CloudWorkspace] = {}
    roles: dict[uuid.UUID, str] = {}

    def _add(ws: CloudWorkspace, role: str) -> None:
        by_id[ws.id] = ws
        roles[ws.id] = _higher_role(roles.get(ws.id), role)

    owned = (
        await session.execute(
            select(CloudWorkspace).where(CloudWorkspace.owner_user_id == user_id)
        )
    ).scalars().all()
    for ws in owned:
        _add(ws, "owner")

    if member_org_ids:
        org_ws = (
            await session.execute(
                select(CloudWorkspace).where(CloudWorkspace.org_id.in_(member_org_ids))
            )
        ).scalars().all()
        for ws in org_ws:
            if ws.org_id is None:
                continue
            capped = await resolve_org_resource_role(
                session,
                org_id=ws.org_id,
                user_id=user_id,
                kind="workspace",
                resource_id=ws.id,
                max_role="editor",
            )
            if capped is not None:
                _add(ws, capped)

    user_shares = (
        await session.execute(
            select(CloudWorkspace, WorkspaceShare.role)
            .join(WorkspaceShare, WorkspaceShare.workspace_id == CloudWorkspace.id)
            .where(WorkspaceShare.grantee_type == "user", WorkspaceShare.grantee_id == user_id)
        )
    ).all()
    for ws, role in user_shares:
        _add(ws, str(role))

    if member_org_ids:
        org_shares = (
            await session.execute(
                select(CloudWorkspace, WorkspaceShare.role, WorkspaceShare.grantee_id)
                .join(WorkspaceShare, WorkspaceShare.workspace_id == CloudWorkspace.id)
                .where(
                    WorkspaceShare.grantee_type == "org",
                    WorkspaceShare.grantee_id.in_(member_org_ids),
                )
            )
        ).all()
        for ws, role, grantee_org_id in org_shares:
            capped = await resolve_org_resource_role(
                session,
                org_id=grantee_org_id,
                user_id=user_id,
                kind="workspace",
                resource_id=ws.id,
                max_role=str(role),
            )
            if capped is not None:
                _add(ws, capped)

    ordered = sorted(by_id.values(), key=lambda w: w.created_at)
    return [(ws, roles[ws.id]) for ws in ordered]


async def list_workspace_shares(
    session: AsyncSession, *, workspace_id: uuid.UUID
) -> list[WorkspaceShare]:
    result = await session.execute(
        select(WorkspaceShare)
        .where(WorkspaceShare.workspace_id == workspace_id)
        .order_by(WorkspaceShare.created_at.asc())
    )
    return list(result.scalars().all())


async def share_workspace(
    session: AsyncSession,
    *,
    workspace: CloudWorkspace,
    grantee_type: str,
    grantee_id: uuid.UUID,
    role: str,
    granted_by: uuid.UUID,
) -> WorkspaceShare:
    if grantee_type not in ("user", "org"):
        raise ValueError("grantee_type must be 'user' or 'org'")
    if role not in RESOURCE_ROLE_RANK:
        raise ValueError("role must be viewer, editor, or owner")

    existing = (
        await session.execute(
            select(WorkspaceShare).where(
                WorkspaceShare.workspace_id == workspace.id,
                WorkspaceShare.grantee_type == grantee_type,
                WorkspaceShare.grantee_id == grantee_id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        existing.role = role
        existing.granted_by = granted_by
        share = existing
    else:
        share = WorkspaceShare(
            workspace_id=workspace.id,
            grantee_type=grantee_type,
            grantee_id=grantee_id,
            role=role,
            granted_by=granted_by,
        )
        session.add(share)
    await session.flush()
    await record_audit(
        session,
        action="workspaces.share.upsert",
        resource=f"workspaces/{workspace.id}/shares/{share.id}",
        user_id=granted_by,
        team_id=workspace.org_id,
        detail={"grantee_type": grantee_type, "grantee_id": str(grantee_id), "role": role},
    )
    return share


async def revoke_workspace_share(
    session: AsyncSession,
    *,
    workspace: CloudWorkspace,
    share_id: uuid.UUID,
    actor_id: uuid.UUID,
) -> bool:
    share = await session.get(WorkspaceShare, share_id)
    if share is None or share.workspace_id != workspace.id:
        return False
    await session.delete(share)
    await record_audit(
        session,
        action="workspaces.share.revoke",
        resource=f"workspaces/{workspace.id}/shares/{share_id}",
        user_id=actor_id,
        team_id=workspace.org_id,
        detail={"grantee_type": share.grantee_type, "grantee_id": str(share.grantee_id)},
    )
    return True


async def transfer_workspace_ownership(
    session: AsyncSession,
    *,
    workspace: CloudWorkspace,
    new_owner_user_id: uuid.UUID,
    actor_id: uuid.UUID,
) -> CloudWorkspace:
    """Transfer workspace ownership immediately (no recipient consent required)."""
    target_user = await session.get(User, new_owner_user_id)
    if target_user is None:
        raise LookupError("target user not found")
    old_owner = workspace.owner_user_id
    workspace.owner_user_id = new_owner_user_id
    await session.flush()
    await record_audit(
        session,
        action="workspaces.ownership.transfer",
        resource=f"workspaces/{workspace.id}",
        user_id=actor_id,
        team_id=workspace.org_id,
        detail={"from_user_id": str(old_owner), "to_user_id": str(new_owner_user_id)},
    )
    return workspace


async def delete_workspace(
    session: AsyncSession, *, workspace: CloudWorkspace, actor_id: uuid.UUID
) -> None:
    await record_audit(
        session,
        action="workspaces.delete",
        resource=f"workspaces/{workspace.id}",
        user_id=actor_id,
        team_id=workspace.org_id,
        detail={"name": workspace.name, "s3_prefix": workspace.s3_prefix},
    )
    await session.delete(workspace)
