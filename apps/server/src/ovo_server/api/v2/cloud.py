"""Cloud workspace REST API (Phase 2): the team's durable S3 file store.

Every team owns ``workspaces/{team_id}/`` inside the configured bucket —
tenant isolation is structural (key prefix). Empty paths normalize to the
team root (``"."``), the same discipline as the device file API; v1's 500 on
``?path=""`` cannot occur here either.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status

from ovo_server.api.deps import Ctx, require_team_member
from ovo_server.api.schemas import (
    AttachmentOut,
    CloudFileListOut,
    CloudFileReadOut,
    CloudFileWriteOut,
    FileEntryOut,
    FileWriteRequest,
    ResourceShareCreateRequest,
    ResourceShareOut,
    TransferOwnershipRequest,
    WorkspaceCreateRequest,
    WorkspaceOut,
)
from ovo_server.models import CloudWorkspace
from ovo_server.services import cloud_workspace, workspace_service
from ovo_server.services.file_paths import PathEscapeError, normalize_relative_path

router = APIRouter(prefix="/teams", tags=["cloud"])
workspaces_router = APIRouter(prefix="/workspaces", tags=["workspaces"])

MemberGate = Annotated[None, Depends(require_team_member(None))]


def _normalize_or_400(path: str) -> str:
    try:
        return normalize_relative_path(path)
    except PathEscapeError as exc:
        raise HTTPException(
            status_code=400, detail={"error": "path_escapes_root", "path": str(exc)}
        ) from None


@router.get("/{team_id}/cloud/files", response_model=CloudFileListOut)
async def list_cloud_files(
    ctx: Ctx,
    team_id: uuid.UUID,
    _gate: MemberGate,
    path: str = Query(default="", description="directory path; '' or missing lists the root"),
) -> CloudFileListOut:
    """List one directory level of the team workspace (empty path -> root)."""
    normalized = _normalize_or_400(path)
    entries = await cloud_workspace.list_directory(ctx.settings, str(team_id), normalized)
    return CloudFileListOut(
        team_id=team_id,
        path=normalized,
        entries=[
            FileEntryOut(path=e.path, is_dir=e.is_dir, size=e.size, modified_at=e.modified_at)
            for e in entries
        ],
    )


@router.get("/{team_id}/cloud/files/content", response_model=CloudFileReadOut)
async def read_cloud_file(
    ctx: Ctx,
    team_id: uuid.UUID,
    _gate: MemberGate,
    path: str = Query(default=""),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=2000, ge=0, le=10000),
) -> CloudFileReadOut:
    """Windowed read of a workspace file (sandbox pagination semantics)."""
    normalized = _normalize_or_400(path)
    read = await cloud_workspace.read_file(ctx.settings, str(team_id), normalized, offset, limit)
    return CloudFileReadOut(
        team_id=team_id,
        path=normalized,
        content=read.content,
        start_line=read.start_line,
        end_line=read.end_line,
        total_lines=read.total_lines,
        next_offset=read.next_offset,
        no_lines_requested=read.no_lines_requested,
    )


@router.post("/{team_id}/cloud/files", response_model=CloudFileWriteOut)
async def write_cloud_file(
    ctx: Ctx,
    team_id: uuid.UUID,
    payload: FileWriteRequest,
    _gate: MemberGate,
) -> CloudFileWriteOut:
    """Write a file into the team workspace (durable across replicas)."""
    normalized = _normalize_or_400(payload.path)
    error = await cloud_workspace.write_file(
        ctx.settings, str(team_id), normalized, payload.content
    )
    if error is not None:
        raise HTTPException(status_code=502, detail={"error": "s3_write_failed", "message": error})
    return CloudFileWriteOut(team_id=team_id, path=normalized, written=True)


@router.delete("/{team_id}/cloud/files", status_code=status.HTTP_204_NO_CONTENT)
async def delete_cloud_file(
    ctx: Ctx,
    team_id: uuid.UUID,
    _gate: MemberGate,
    path: str = Query(default=""),
) -> None:
    """Delete a workspace file (404 when missing)."""
    normalized = _normalize_or_400(path)
    exists = await cloud_workspace.file_exists(ctx.settings, str(team_id), normalized)
    if not exists:
        raise HTTPException(status_code=404, detail="file not found")
    error = await cloud_workspace.delete_file(ctx.settings, str(team_id), normalized)
    if error is not None:
        raise HTTPException(
            status_code=502, detail={"error": "s3_delete_failed", "message": error}
        )


@router.post(
    "/{team_id}/attachments",
    response_model=AttachmentOut,
    status_code=status.HTTP_201_CREATED,
)
async def upload_attachment(
    ctx: Ctx,
    team_id: uuid.UUID,
    _gate: MemberGate,
    file: Annotated[UploadFile, File(...)],
) -> AttachmentOut:
    """Persist an uploaded chat attachment under ``/cloud/attachments/...``."""
    from ovo_server.services.attachments import AttachmentTooLargeError, store_attachment

    data = await file.read()
    try:
        stored = await store_attachment(
            ctx.settings,
            team_id=team_id,
            filename=file.filename or "upload",
            data=data,
            content_type=file.content_type,
        )
    except AttachmentTooLargeError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None
    return AttachmentOut(
        path=stored.path,
        relative_path=stored.relative_path,
        filename=stored.filename,
        content_type=stored.content_type,
        size_bytes=stored.size_bytes,
        is_image=stored.is_image,
        is_pdf=stored.is_pdf,
    )


# -- Step 4: first-class workspaces (/api/v2/workspaces) ---------------------


def _workspace_out(ws: CloudWorkspace, role: str | None = None) -> WorkspaceOut:
    return WorkspaceOut(
        id=ws.id,
        name=ws.name,
        owner_user_id=ws.owner_user_id,
        org_id=ws.org_id,
        s3_prefix=ws.s3_prefix,
        is_default=ws.is_default,
        effective_role=role,
        created_at=ws.created_at,
        updated_at=ws.updated_at,
    )


async def _require_workspace_owner(ctx: Ctx, workspace_id: uuid.UUID) -> CloudWorkspace:
    async with ctx.database.session() as db:
        ws = await db.get(CloudWorkspace, workspace_id)
        if ws is None:
            raise HTTPException(status_code=404, detail="workspace not found")
        if ws.owner_user_id != ctx.user.user_id:
            raise HTTPException(status_code=403, detail="workspace owner required")
        return ws


@workspaces_router.get("", response_model=list[WorkspaceOut])
async def list_workspaces(ctx: Ctx) -> list[WorkspaceOut]:
    async with ctx.database.session() as db:
        pairs = await workspace_service.list_workspaces_for_user(db, user_id=ctx.user.user_id)
    return [_workspace_out(ws, role) for ws, role in pairs]


@workspaces_router.post("", response_model=WorkspaceOut, status_code=status.HTTP_201_CREATED)
async def create_workspace_endpoint(
    ctx: Ctx, payload: WorkspaceCreateRequest
) -> WorkspaceOut:
    if payload.org_id is not None:
        from ovo_server.services.team_service import get_membership

        async with ctx.database.session() as db:
            if await get_membership(db, team_id=payload.org_id, user_id=ctx.user.user_id) is None:
                raise HTTPException(status_code=403, detail="not a member of this organization")
    async with ctx.database.session() as db:
        ws = await workspace_service.create_workspace(
            db,
            owner_user_id=ctx.user.user_id,
            name=payload.name,
            org_id=payload.org_id,
        )
        await db.commit()
        return _workspace_out(ws, "owner")


@workspaces_router.delete("/{workspace_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_workspace_endpoint(ctx: Ctx, workspace_id: uuid.UUID) -> None:
    await _require_workspace_owner(ctx, workspace_id)
    async with ctx.database.session() as db:
        ws = await db.get(CloudWorkspace, workspace_id)
        if ws is None:
            raise HTTPException(status_code=404, detail="workspace not found")
        await workspace_service.delete_workspace(db, workspace=ws, actor_id=ctx.user.user_id)
        await db.commit()


@workspaces_router.get("/{workspace_id}/shares", response_model=list[ResourceShareOut])
async def list_workspace_shares_endpoint(
    ctx: Ctx, workspace_id: uuid.UUID
) -> list[ResourceShareOut]:
    await _require_workspace_owner(ctx, workspace_id)
    async with ctx.database.session() as db:
        shares = await workspace_service.list_workspace_shares(db, workspace_id=workspace_id)
    return [
        ResourceShareOut(
            id=s.id,
            resource_id=s.workspace_id,
            grantee_type=s.grantee_type,
            grantee_id=s.grantee_id,
            role=s.role,
            granted_by=s.granted_by,
            created_at=s.created_at,
        )
        for s in shares
    ]


@workspaces_router.post(
    "/{workspace_id}/shares",
    response_model=ResourceShareOut,
    status_code=status.HTTP_201_CREATED,
)
async def upsert_workspace_share_endpoint(
    ctx: Ctx, workspace_id: uuid.UUID, payload: ResourceShareCreateRequest
) -> ResourceShareOut:
    await _require_workspace_owner(ctx, workspace_id)
    async with ctx.database.session() as db:
        ws = await db.get(CloudWorkspace, workspace_id)
        if ws is None:
            raise HTTPException(status_code=404, detail="workspace not found")
        share = await workspace_service.share_workspace(
            db,
            workspace=ws,
            grantee_type=payload.grantee_type,
            grantee_id=payload.grantee_id,
            role=payload.role,
            granted_by=ctx.user.user_id,
        )
        await db.commit()
        return ResourceShareOut(
            id=share.id,
            resource_id=share.workspace_id,
            grantee_type=share.grantee_type,
            grantee_id=share.grantee_id,
            role=share.role,
            granted_by=share.granted_by,
            created_at=share.created_at,
        )


@workspaces_router.delete(
    "/{workspace_id}/shares/{share_id}", status_code=status.HTTP_204_NO_CONTENT
)
async def delete_workspace_share_endpoint(
    ctx: Ctx, workspace_id: uuid.UUID, share_id: uuid.UUID
) -> None:
    await _require_workspace_owner(ctx, workspace_id)
    async with ctx.database.session() as db:
        ws = await db.get(CloudWorkspace, workspace_id)
        if ws is None:
            raise HTTPException(status_code=404, detail="workspace not found")
        removed = await workspace_service.revoke_workspace_share(
            db, workspace=ws, share_id=share_id, actor_id=ctx.user.user_id
        )
        await db.commit()
    if not removed:
        raise HTTPException(status_code=404, detail="share not found")


@workspaces_router.post("/{workspace_id}/transfer", response_model=WorkspaceOut)
async def transfer_workspace_endpoint(
    ctx: Ctx, workspace_id: uuid.UUID, payload: TransferOwnershipRequest
) -> WorkspaceOut:
    await _require_workspace_owner(ctx, workspace_id)
    async with ctx.database.session() as db:
        ws = await db.get(CloudWorkspace, workspace_id)
        if ws is None:
            raise HTTPException(status_code=404, detail="workspace not found")
        try:
            updated = await workspace_service.transfer_workspace_ownership(
                db,
                workspace=ws,
                new_owner_user_id=payload.new_owner_user_id,
                actor_id=ctx.user.user_id,
            )
        except LookupError:
            raise HTTPException(status_code=404, detail="target user not found") from None
        await db.commit()
        return _workspace_out(updated, "editor")
