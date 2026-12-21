"""Cloud workspace REST API (Phase 2): the team's durable S3 file store.

Every team owns ``workspaces/{team_id}/`` inside the configured bucket —
tenant isolation is structural (key prefix). Empty paths normalize to the
team root (``"."``), the same discipline as the device file API; v1's 500 on
``?path=""`` cannot occur here either.

v2.1 adds first-class per-workspace file CRUD (ACL-gated viewer/editor/owner)
plus rich previews (Markdown / image / PDF / Excel / Office / text) on BOTH
the team cloud routes and the ``/api/v2/workspaces/{id}/files`` routes.
"""

from __future__ import annotations

import asyncio
import mimetypes
import uuid
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Query,
    Response,
    UploadFile,
    status,
)
from sqlalchemy import func, select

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
    WorkspaceFileListOut,
    WorkspaceFilePreviewOut,
    WorkspaceFileReadOut,
    WorkspaceFileWriteOut,
    WorkspaceMkdirRequest,
    WorkspaceOut,
    WorkspacePathTransferOut,
    WorkspacePathTransferRequest,
)
from ovo_server.models import CloudWorkspace, Team, User
from ovo_server.services import cloud_workspace, workspace_service
from ovo_server.services.document_parser import (
    PREVIEW_EXCEL_AND_OFFICE,
    preview_office_markdown,
)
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


# -- v2.1: rich preview (shared builder for team-cloud AND workspace routes) ----

_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"})
_PDF_EXTS = frozenset({".pdf"})
_MARKDOWN_EXTS = frozenset({".md"})
_TEXT_EXTS = frozenset(
    {
        ".txt", ".json", ".yaml", ".yml", ".toml", ".ini", ".py", ".ts", ".tsx",
        ".js", ".jsx", ".css", ".html", ".sql", ".sh", ".log", ".xml", ".env",
    }
)


def _safe_filename(path: str) -> str:
    """Basename of a normalized path, safe for a Content-Disposition header."""
    name = PurePosixPath(path).name
    return name.replace('"', "").replace("\r", "").replace("\n", "") or "download"


def _raw_headers(path: str) -> dict[str, str]:
    """Nosniff + inline disposition; SVG additionally gets a sandbox CSP (XSS)."""
    headers = {
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": f'inline; filename="{_safe_filename(path)}"',
    }
    if Path(path).suffix.lower() == ".svg":
        headers["Content-Security-Policy"] = "sandbox"
    return headers


async def _build_file_preview(
    *, data: bytes, path: str, raw_url: str
) -> WorkspaceFilePreviewOut:
    """Classify one file and build its rich-preview descriptor (never raises
    on parser failure — Office/Excel errors degrade to an error-note Markdown)."""
    filename = _safe_filename(path)
    ext = Path(filename).suffix.lower()
    content_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
    size_bytes = len(data)

    def _out(
        kind: Literal["markdown", "image", "pdf", "text", "binary"],
        *,
        markdown: str | None = None,
        raw_text: str | None = None,
    ) -> WorkspaceFilePreviewOut:
        return WorkspaceFilePreviewOut(
            kind=kind,
            filename=filename,
            content_type=content_type,
            size_bytes=size_bytes,
            raw_url=raw_url,
            markdown=markdown,
            raw_text=raw_text,
        )

    if ext in _IMAGE_EXTS:
        return _out("image")
    if ext in _PDF_EXTS:
        return _out("pdf")
    if ext in PREVIEW_EXCEL_AND_OFFICE:
        markdown = await asyncio.to_thread(preview_office_markdown, data, ext)
        return _out("markdown", markdown=markdown)
    if ext in _MARKDOWN_EXTS:
        decoded = data.decode("utf-8", errors="replace")
        return _out("markdown", markdown=decoded, raw_text=decoded)
    if ext in _TEXT_EXTS:
        return _out("text", raw_text=data.decode("utf-8", errors="replace"))
    return _out("binary")


@router.get("/{team_id}/cloud/files/raw")
async def read_cloud_file_raw(
    ctx: Ctx,
    team_id: uuid.UUID,
    _gate: MemberGate,
    path: str = Query(default=""),
) -> Response:
    """Raw bytes of a team-cloud file (inline disposition, nosniff, SVG sandbox)."""
    normalized = _normalize_or_400(path)
    if normalized == ".":
        raise HTTPException(status_code=404, detail="file not found")
    data, err = await cloud_workspace.read_bytes(ctx.settings, str(team_id), normalized)
    if data is None:
        raise HTTPException(status_code=404, detail="file not found")
    mime = mimetypes.guess_type(normalized)[0] or "application/octet-stream"
    return Response(content=data, media_type=mime, headers=_raw_headers(normalized))


@router.get("/{team_id}/cloud/files/preview", response_model=WorkspaceFilePreviewOut)
async def preview_cloud_file(
    ctx: Ctx,
    team_id: uuid.UUID,
    _gate: MemberGate,
    path: str = Query(default=""),
) -> WorkspaceFilePreviewOut:
    """Rich preview descriptor for a team-cloud file (same builder as workspaces)."""
    normalized = _normalize_or_400(path)
    if normalized == ".":
        raise HTTPException(status_code=404, detail="file not found")
    data, err = await cloud_workspace.read_bytes(ctx.settings, str(team_id), normalized)
    if data is None:
        raise HTTPException(status_code=404, detail="file not found")
    raw_url = f"/api/v2/teams/{team_id}/cloud/files/raw?path={quote(normalized)}"
    return await _build_file_preview(data=data, path=normalized, raw_url=raw_url)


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


#: 3-tier resource role ranking (viewer < editor < owner).
_WORKSPACE_ROLE_RANK: dict[str, int] = {"viewer": 1, "editor": 2, "owner": 3}


def _workspace_out(
    ws: CloudWorkspace,
    role: str | None = None,
    *,
    owner_name: str | None = None,
    org_name: str | None = None,
    category: str = "personal",
) -> WorkspaceOut:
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
        owner_name=owner_name,
        org_name=org_name,
        category=category,  # type: ignore[arg-type]
    )


def _workspace_category(ws: CloudWorkspace, *, viewer_user_id: uuid.UUID) -> str:
    if ws.org_id is not None:
        return "org"
    if ws.owner_user_id == viewer_user_id:
        return "personal"
    return "shared"


async def _ensure_default_personal_workspace(ctx: Ctx) -> None:
    """v2.1: lazily mint ``my-work-space`` for users who own no default personal
    workspace (e.g. accounts created before first-class workspaces existed)."""
    async with ctx.database.session() as db:
        has_default = (
            await db.scalar(
                select(func.count())
                .select_from(CloudWorkspace)
                .where(
                    CloudWorkspace.owner_user_id == ctx.user.user_id,
                    CloudWorkspace.is_default.is_(True),
                    CloudWorkspace.org_id.is_(None),
                )
            )
        )
        if has_default:
            return
        from ovo_server.services.team_service import get_personal_team

        personal = await get_personal_team(db, user_id=ctx.user.user_id)
        s3_prefix = (
            f"workspaces/{personal.id}"
            if personal is not None
            else f"ws/personal-{ctx.user.user_id}"
        )
        await workspace_service.ensure_default_workspace(
            db,
            owner_user_id=ctx.user.user_id,
            org_id=None,
            s3_prefix=s3_prefix,
            name="my-work-space",
        )
        await db.commit()


@workspaces_router.get("", response_model=list[WorkspaceOut])
async def list_workspaces(ctx: Ctx) -> list[WorkspaceOut]:
    """Every workspace visible to the caller, lazily seeded with the default
    personal workspace and enriched with owner/org names + category."""
    await _ensure_default_personal_workspace(ctx)

    async with ctx.database.session() as db:
        pairs = await workspace_service.list_workspaces_for_user(db, user_id=ctx.user.user_id)

        owner_ids = {ws.owner_user_id for ws, _role in pairs}
        org_ids = {ws.org_id for ws, _role in pairs if ws.org_id is not None}

        owner_names: dict[uuid.UUID, str] = {}
        if owner_ids:
            users_res = await db.execute(select(User).where(User.id.in_(owner_ids)))
            for u in users_res.scalars().all():
                owner_names[u.id] = u.display_name or u.email

        org_names: dict[uuid.UUID, str] = {}
        if org_ids:
            teams_res = await db.execute(select(Team).where(Team.id.in_(org_ids)))
            for t in teams_res.scalars().all():
                org_names[t.id] = t.name

        await db.commit()

    return [
        _workspace_out(
            ws,
            role,
            owner_name=owner_names.get(ws.owner_user_id),
            org_name=org_names.get(ws.org_id) if ws.org_id is not None else None,
            category=_workspace_category(ws, viewer_user_id=ctx.user.user_id),
        )
        for ws, role in pairs
    ]


async def _require_workspace_role(
    ctx: Ctx, workspace_id: uuid.UUID, minimum_role: str
) -> CloudWorkspace:
    """ACL gate for per-workspace file operations: 404 unknown, 403 insufficient."""
    async with ctx.database.session() as db:
        ws = await db.get(CloudWorkspace, workspace_id)
        if ws is None:
            raise HTTPException(status_code=404, detail="workspace not found")
        role = await workspace_service.resolve_workspace_role(
            db, ws, user_id=ctx.user.user_id
        )
        if role is None or _WORKSPACE_ROLE_RANK.get(role, 0) < _WORKSPACE_ROLE_RANK.get(
            minimum_role, 0
        ):
            raise HTTPException(status_code=403, detail="insufficient workspace role")
        return ws


async def _require_workspace_owner(ctx: Ctx, workspace_id: uuid.UUID) -> CloudWorkspace:
    async with ctx.database.session() as db:
        ws = await db.get(CloudWorkspace, workspace_id)
        if ws is None:
            raise HTTPException(status_code=404, detail="workspace not found")
        if ws.owner_user_id != ctx.user.user_id:
            raise HTTPException(status_code=403, detail="workspace owner required")
        return ws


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
        org_name: str | None = None
        if ws.org_id is not None:
            org = await db.get(Team, ws.org_id)
            org_name = org.name if org is not None else None
        await db.commit()
    return _workspace_out(
        ws,
        "owner",
        owner_name=ctx.user.display_name,
        org_name=org_name,
        category=_workspace_category(ws, viewer_user_id=ctx.user.user_id),
    )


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
        category = _workspace_category(updated, viewer_user_id=ctx.user.user_id)
        await db.commit()
    return _workspace_out(updated, "editor", category=category)


# -- v2.1: per-workspace file CRUD + rich preview ----------------------------------


def _sanitize_upload_filename(raw: str | None) -> str:
    """Strip directories and ``..`` segments from an uploaded filename."""
    cleaned = (raw or "").replace("\\", "/")
    parts = [p for p in cleaned.split("/") if p not in ("", ".", "..")]
    name = parts[-1] if parts else ""
    name = name.replace("\x00", "").strip()
    return name or "upload"


@workspaces_router.get("/{workspace_id}/files", response_model=WorkspaceFileListOut)
async def list_workspace_files(
    ctx: Ctx,
    workspace_id: uuid.UUID,
    path: str = Query(default="", description="directory path; '' lists the workspace root"),
) -> WorkspaceFileListOut:
    """List one directory level of a workspace (viewer+)."""
    ws = await _require_workspace_role(ctx, workspace_id, "viewer")
    normalized = _normalize_or_400(path)
    entries = await cloud_workspace.list_prefix(ctx.settings, ws.s3_prefix, normalized)
    return WorkspaceFileListOut(
        workspace_id=workspace_id,
        path=normalized,
        entries=[
            FileEntryOut(path=e.path, is_dir=e.is_dir, size=e.size, modified_at=e.modified_at)
            for e in entries
        ],
    )


@workspaces_router.get(
    "/{workspace_id}/files/content", response_model=WorkspaceFileReadOut
)
async def read_workspace_file(
    ctx: Ctx,
    workspace_id: uuid.UUID,
    path: str = Query(default=""),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=2000, ge=0, le=10000),
) -> WorkspaceFileReadOut:
    """Windowed read of a workspace file (viewer+; sandbox pagination semantics)."""
    ws = await _require_workspace_role(ctx, workspace_id, "viewer")
    normalized = _normalize_or_400(path)
    read = await cloud_workspace.read_prefix_file(
        ctx.settings, ws.s3_prefix, normalized, offset, limit
    )
    if read.error == "file_not_found":
        raise HTTPException(status_code=404, detail="file not found")
    if read.error is not None:
        raise HTTPException(
            status_code=502, detail={"error": "s3_read_failed", "message": read.error}
        )
    return WorkspaceFileReadOut(
        workspace_id=workspace_id,
        path=normalized,
        content=read.content,
        start_line=read.start_line,
        end_line=read.end_line,
        total_lines=read.total_lines,
        next_offset=read.next_offset,
        no_lines_requested=read.no_lines_requested,
    )


@workspaces_router.post("/{workspace_id}/files", response_model=WorkspaceFileWriteOut)
async def write_workspace_file(
    ctx: Ctx, workspace_id: uuid.UUID, payload: FileWriteRequest
) -> WorkspaceFileWriteOut:
    """Write a UTF-8 file into a workspace (editor+)."""
    ws = await _require_workspace_role(ctx, workspace_id, "editor")
    normalized = _normalize_or_400(payload.path)
    error = await cloud_workspace.write_prefix_file(
        ctx.settings, ws.s3_prefix, normalized, payload.content
    )
    if error is not None:
        raise HTTPException(status_code=502, detail={"error": "s3_write_failed", "message": error})
    return WorkspaceFileWriteOut(workspace_id=workspace_id, path=normalized, written=True)


@workspaces_router.post(
    "/{workspace_id}/files/upload", response_model=WorkspaceFileWriteOut
)
async def upload_workspace_file(
    ctx: Ctx,
    workspace_id: uuid.UUID,
    file: Annotated[UploadFile, File(...)],
    dir: str = Query(default="", description="optional target directory inside the workspace"),
) -> WorkspaceFileWriteOut:
    """Upload one file into a workspace (editor+); bounded by ``attachment_max_bytes``."""
    ws = await _require_workspace_role(ctx, workspace_id, "editor")
    filename = _sanitize_upload_filename(file.filename)
    trimmed_dir = dir.strip()
    target = _normalize_or_400(f"{trimmed_dir}/{filename}" if trimmed_dir else filename)

    data = await file.read()
    if len(data) > ctx.settings.attachment_max_bytes:
        raise HTTPException(
            status_code=413,
            detail={
                "error": "file_too_large",
                "max_bytes": ctx.settings.attachment_max_bytes,
                "size_bytes": len(data),
            },
        )
    error = await cloud_workspace.write_prefix_bytes(ctx.settings, ws.s3_prefix, target, data)
    if error is not None:
        raise HTTPException(status_code=502, detail={"error": "s3_write_failed", "message": error})
    return WorkspaceFileWriteOut(workspace_id=workspace_id, path=target, written=True)


@workspaces_router.delete("/{workspace_id}/files", status_code=status.HTTP_204_NO_CONTENT)
async def delete_workspace_file(
    ctx: Ctx, workspace_id: uuid.UUID, path: str = Query(default="")
) -> None:
    """Delete a workspace file (editor+; 404 when missing)."""
    ws = await _require_workspace_role(ctx, workspace_id, "editor")
    normalized = _normalize_or_400(path)
    exists = await cloud_workspace.prefix_file_exists(ctx.settings, ws.s3_prefix, normalized)
    if not exists:
        raise HTTPException(status_code=404, detail="file not found")
    error = await cloud_workspace.delete_prefix_file(ctx.settings, ws.s3_prefix, normalized)
    if error is not None:
        raise HTTPException(
            status_code=502, detail={"error": "s3_delete_failed", "message": error}
        )


@workspaces_router.get("/{workspace_id}/files/raw")
async def read_workspace_file_raw(
    ctx: Ctx, workspace_id: uuid.UUID, path: str = Query(default="")
) -> Response:
    """Raw bytes of a workspace file (viewer+): inline disposition + nosniff;
    SVG additionally carries ``Content-Security-Policy: sandbox`` (XSS guard)."""
    ws = await _require_workspace_role(ctx, workspace_id, "viewer")
    normalized = _normalize_or_400(path)
    if normalized == ".":
        raise HTTPException(status_code=404, detail="file not found")
    data, _err = await cloud_workspace.read_prefix_bytes(ctx.settings, ws.s3_prefix, normalized)
    if data is None:
        raise HTTPException(status_code=404, detail="file not found")
    mime = mimetypes.guess_type(normalized)[0] or "application/octet-stream"
    return Response(content=data, media_type=mime, headers=_raw_headers(normalized))


@workspaces_router.get(
    "/{workspace_id}/files/preview", response_model=WorkspaceFilePreviewOut
)
async def preview_workspace_file(
    ctx: Ctx, workspace_id: uuid.UUID, path: str = Query(default="")
) -> WorkspaceFilePreviewOut:
    """Rich preview descriptor (viewer+): Markdown / image / PDF / text / binary."""
    ws = await _require_workspace_role(ctx, workspace_id, "viewer")
    normalized = _normalize_or_400(path)
    if normalized == ".":
        raise HTTPException(status_code=404, detail="file not found")
    data, _err = await cloud_workspace.read_prefix_bytes(ctx.settings, ws.s3_prefix, normalized)
    if data is None:
        raise HTTPException(status_code=404, detail="file not found")
    raw_url = f"/api/v2/workspaces/{workspace_id}/files/raw?path={quote(normalized)}"
    return await _build_file_preview(data=data, path=normalized, raw_url=raw_url)


@workspaces_router.post("/{workspace_id}/files/mkdir", response_model=WorkspaceFileWriteOut)
async def mkdir_workspace_folder(
    ctx: Ctx, workspace_id: uuid.UUID, payload: WorkspaceMkdirRequest
) -> WorkspaceFileWriteOut:
    """Create a folder placeholder inside a workspace (editor+)."""
    ws = await _require_workspace_role(ctx, workspace_id, "editor")
    normalized = _normalize_or_400(payload.path)
    if normalized == ".":
        raise HTTPException(status_code=400, detail="invalid folder path")
    try:
        error = await cloud_workspace.create_prefix_folder(ctx.settings, ws.s3_prefix, normalized)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if error is not None:
        raise HTTPException(status_code=502, detail={"error": "s3_mkdir_failed", "message": error})
    return WorkspaceFileWriteOut(workspace_id=workspace_id, path=normalized, written=True)


@workspaces_router.post("/{workspace_id}/files/copy", response_model=WorkspacePathTransferOut)
async def copy_workspace_path(
    ctx: Ctx, workspace_id: uuid.UUID, payload: WorkspacePathTransferRequest
) -> WorkspacePathTransferOut:
    """Copy a file or folder recursively inside a workspace (editor+)."""
    ws = await _require_workspace_role(ctx, workspace_id, "editor")
    src = _normalize_or_400(payload.source_path)
    dst = _normalize_or_400(payload.destination_path)
    try:
        error = await cloud_workspace.copy_prefix_path(ctx.settings, ws.s3_prefix, src, dst)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="source path not found") from None
    except (ValueError, PathEscapeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if error is not None:
        raise HTTPException(status_code=502, detail={"error": "s3_copy_failed", "message": error})
    return WorkspacePathTransferOut(
        workspace_id=workspace_id, source_path=src, destination_path=dst
    )


@workspaces_router.post("/{workspace_id}/files/move", response_model=WorkspacePathTransferOut)
async def move_workspace_path(
    ctx: Ctx, workspace_id: uuid.UUID, payload: WorkspacePathTransferRequest
) -> WorkspacePathTransferOut:
    """Move or rename a file or folder recursively inside a workspace (editor+)."""
    ws = await _require_workspace_role(ctx, workspace_id, "editor")
    src = _normalize_or_400(payload.source_path)
    dst = _normalize_or_400(payload.destination_path)
    try:
        error = await cloud_workspace.move_prefix_path(ctx.settings, ws.s3_prefix, src, dst)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="source path not found") from None
    except (ValueError, PathEscapeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if error is not None:
        raise HTTPException(status_code=502, detail={"error": "s3_move_failed", "message": error})
    return WorkspacePathTransferOut(
        workspace_id=workspace_id, source_path=src, destination_path=dst
    )
