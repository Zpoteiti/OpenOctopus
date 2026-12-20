"""Cloud workspace REST API (Phase 2): the team's durable S3 file store.

Every team owns ``workspaces/{team_id}/`` inside the configured bucket —
tenant isolation is structural (key prefix). Empty paths normalize to the
team root (``"."``), the same discipline as the device file API; v1's 500 on
``?path=""`` cannot occur here either.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status

from ovo_server.api.deps import Ctx, require_team_member
from ovo_server.api.schemas import (
    CloudFileListOut,
    CloudFileReadOut,
    CloudFileWriteOut,
    FileEntryOut,
    FileWriteRequest,
)
from ovo_server.services import cloud_workspace
from ovo_server.services.file_paths import PathEscapeError, normalize_relative_path

router = APIRouter(prefix="/teams", tags=["cloud"])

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
