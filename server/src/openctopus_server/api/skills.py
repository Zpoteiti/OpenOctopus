"""Lightweight Skills management API over workspace `skills/<name>/SKILL.md`.

This is a pure product-surface façade for the Plugins & Skills center: it reads
and writes the same personal/shared workspace SKILL.md files the chat runtime
already consumes, with zero data migration. Built-in skills are read-only.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Literal
from uuid import UUID

import yaml
from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.auth.dependencies import get_current_user
from openctopus_server.chat.prompt import _load_shared_skills, _load_skills
from openctopus_server.db.models import User
from openctopus_server.db.session import get_db
from openctopus_server.dto.error import ErrorResponse
from openctopus_server.dto.skills import (
    SkillDetailResponse,
    SkillItem,
    SkillListResponse,
    SkillSaveRequest,
    SkillSaveResponse,
)
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import WorkspaceError
from openctopus_server.identifiers import validate_display_identifier_name
from openctopus_server.services import acl
from openctopus_server.workspace.builtin_skills import get_builtin_skill_library
from openctopus_server.workspace.service import WorkspaceService, get_workspace_service
from openctopus_server.workspace.skills import (
    DEFAULT_SKILL_GROUP,
    SkillInfo,
    assign_skill_groups,
    get_skills_cache,
    parse_skill_manifest,
)

router = APIRouter(prefix="/api/skills", tags=["Skills"])

_SKILL_READ_MAX_BYTES = 256 * 1024
_WORKSPACE_REF_MAX_LENGTH = 128
_SKILL_GROUP_MAX_CHARS = 64
_SKILL_DESCRIPTION_MAX_CHARS = 1024


def _skill_item(
    *,
    info: SkillInfo,
    workspace_ref: str | None,
) -> SkillItem:
    return SkillItem(
        name=info.name,
        description=info.description,
        group=info.group or DEFAULT_SKILL_GROUP,
        always_on=info.always_on,
        origin=info.origin,
        path=info.path,
        workspace_ref=workspace_ref,
        editable=info.origin != "builtin",
    )


def _normalize_skill_name(name: str) -> str:
    try:
        normalized = validate_display_identifier_name(name)
    except ValueError as exc:
        raise WorkspaceError(
            ErrorCode.WORKSPACE_INVALID_REQUEST,
            "Skill name contains forbidden characters or is empty",
        ) from exc
    if normalized != name:
        raise WorkspaceError(
            ErrorCode.WORKSPACE_INVALID_REQUEST,
            "Skill name must match its normalized display form",
        )
    return normalized


def _workspace_path(workspace_ref: str | None, relative_path: str) -> str:
    if workspace_ref is None:
        return relative_path
    return f"/{workspace_ref}/{relative_path}"


def _render_skill_md(
    *, name: str, description: str, group: str | None, always_on: bool, body: str
) -> bytes:
    frontmatter: dict[str, object] = {"name": name, "description": description}
    if group:
        frontmatter["group"] = group
    frontmatter["always_on"] = always_on
    header = yaml.safe_dump(frontmatter, allow_unicode=True, sort_keys=False)
    return f"---\n{header}---\n{body}".encode()


def _builtin_skill(name: str) -> SkillInfo | None:
    return next(
        (skill for skill in get_builtin_skill_library().skills if skill.name == name),
        None,
    )


@router.get(
    "",
    response_model=SkillListResponse,
    responses={400: {"model": ErrorResponse, "description": "Invalid request."}},
)
async def list_skills(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: WorkspaceService = Depends(get_workspace_service),
) -> SkillListResponse:
    """List built-in, personal, and accessible shared workspace skills."""
    records: list[tuple[SkillInfo, str | None]] = [
        (skill, None) for skill in get_builtin_skill_library().skills
    ]
    for skill in await _load_skills(service, user_id=user.id, cache=get_skills_cache()):
        records.append((skill, None))

    workspace_pairs = await acl.list_accessible_workspaces(
        db, user_id=user.id, current_channel_binding_id=None, channel_only=False
    )
    workspace_pairs.sort(key=lambda pair: (pair[0].name, pair[0].suffix, pair[0].id))
    for workspace, _role in workspace_pairs:
        workspace_ref = f"{workspace.name}@{workspace.suffix}"
        for skill in await _load_shared_skills(
            service,
            workspace_id=workspace.id,
            workspace_ref=workspace_ref,
            cache=get_skills_cache(),
        ):
            records.append((skill, workspace_ref))

    grouped = assign_skill_groups([info for info, _ in records])
    items = [
        _skill_item(info=grouped_info, workspace_ref=workspace_ref)
        for (_, workspace_ref), grouped_info in zip(records, grouped, strict=True)
    ]
    items.sort(key=lambda item: (item.origin != "builtin", item.group, item.name.lower()))
    return SkillListResponse(items=items)


@router.get(
    "/{name}",
    response_model=SkillDetailResponse,
    responses={
        400: {"model": ErrorResponse, "description": "Invalid request."},
        404: {"model": ErrorResponse, "description": "Skill not found."},
    },
)
async def get_skill(
    name: str,
    workspace_ref: str | None = Query(
        default=None,
        max_length=_WORKSPACE_REF_MAX_LENGTH,
        description="Shared workspace reference (name@suffix). Omit for a personal or built-in skill.",
    ),
    origin: Literal["builtin", "personal"] | None = Query(
        default=None,
        description=(
            "Namespace to read from when no workspace_ref is given. Use 'personal' to "
            "force the personal namespace even when a built-in skill shares the name. "
            "When omitted, built-in skills take precedence."
        ),
    ),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: WorkspaceService = Depends(get_workspace_service),
) -> SkillDetailResponse:
    """Read one SKILL.md, including its frontmatter and Markdown body."""
    normalized = _normalize_skill_name(name)
    if workspace_ref is None and origin != "personal":
        builtin = _builtin_skill(normalized)
        if builtin is not None:
            content = get_builtin_skill_library().read(
                builtin.path.removeprefix("/builtin/"),
                max_bytes=_SKILL_READ_MAX_BYTES,
            ).decode("utf-8")
            return SkillDetailResponse(
                **_skill_item(info=builtin, workspace_ref=None).model_dump(),
                content=content,
                etag=None,
            )

    relative_path = f"skills/{normalized}/SKILL.md"
    path = _workspace_path(workspace_ref, relative_path)
    stored = await service.read_with_metadata(db, user_id=user.id, path=path)
    skill = parse_skill_manifest(relative_path, stored.data)
    if workspace_ref is not None:
        skill = replace(skill, origin="shared")
    return SkillDetailResponse(
        **_skill_item(
            info=skill,
            workspace_ref=workspace_ref,
        ).model_dump(),
        content=stored.data.decode("utf-8"),
        etag=stored.etag,
    )


@router.put(
    "/{name}",
    response_model=SkillSaveResponse,
    responses={
        400: {"model": ErrorResponse, "description": "Invalid request."},
        404: {"model": ErrorResponse, "description": "Target workspace not found."},
    },
)
async def save_skill(
    name: str,
    body: SkillSaveRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: WorkspaceService = Depends(get_workspace_service),
) -> SkillSaveResponse:
    """Create or update one personal/shared SKILL.md from a form submission."""
    normalized = _normalize_skill_name(name)
    description = body.description.strip()
    if not description or len(description) > _SKILL_DESCRIPTION_MAX_CHARS:
        raise WorkspaceError(
            ErrorCode.WORKSPACE_INVALID_REQUEST,
            "Skill description must be 1-1024 characters",
        )
    group = body.group.strip() if body.group else None
    if group and len(group) > _SKILL_GROUP_MAX_CHARS:
        raise WorkspaceError(
            ErrorCode.WORKSPACE_INVALID_REQUEST,
            f"Skill group must be at most {_SKILL_GROUP_MAX_CHARS} characters",
        )
    skill_body = body.body.rstrip()
    if not skill_body:
        raise WorkspaceError(
            ErrorCode.WORKSPACE_INVALID_REQUEST,
            "Skill instructions body must not be empty",
        )

    relative_path = f"skills/{normalized}/SKILL.md"
    path = _workspace_path(body.workspace_ref, relative_path)
    data = _render_skill_md(
        name=normalized,
        description=description,
        group=group,
        always_on=body.always_on,
        body=skill_body,
    )
    metadata = await service.write(db, user_id=user.id, path=path, data=data)
    item = _skill_item(
        info=SkillInfo(
            name=normalized,
            description=description,
            always_on=body.always_on,
            body="",
            path=path,
            origin="shared" if body.workspace_ref is not None else "personal",
            group=group,
        ),
        workspace_ref=body.workspace_ref,
    )
    return SkillSaveResponse(item=item, etag=metadata.etag)


async def _personal_skill_exists(
    service: WorkspaceService,
    db: AsyncSession,
    *,
    user_id: UUID,
    name: str,
) -> bool:
    try:
        await service.stat(db, user_id=user_id, path=f"skills/{name}/SKILL.md")
        return True
    except WorkspaceError as exc:
        if exc.code is ErrorCode.WORKSPACE_NOT_FOUND:
            return False
        raise


@router.delete(
    "/{name}",
    status_code=204,
    responses={
        400: {"model": ErrorResponse, "description": "Invalid request."},
        404: {"model": ErrorResponse, "description": "Skill not found."},
    },
)
async def delete_skill(
    name: str,
    workspace_ref: str | None = Query(
        default=None,
        max_length=_WORKSPACE_REF_MAX_LENGTH,
        description="Shared workspace reference (name@suffix). Omit for a personal skill.",
    ),
    origin: Literal["builtin", "personal"] | None = Query(
        default=None,
        description="Use 'builtin' to receive the read-only rejection for built-in skills.",
    ),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: WorkspaceService = Depends(get_workspace_service),
) -> None:
    """Delete one personal/shared skill folder (built-in skills are read-only)."""
    normalized = _normalize_skill_name(name)
    if workspace_ref is None:
        builtin = _builtin_skill(normalized)
        personal_exists = await _personal_skill_exists(
            service, db, user_id=user.id, name=normalized
        )
        if builtin is not None and not personal_exists and origin != "personal":
            raise WorkspaceError(
                ErrorCode.WORKSPACE_BLOCKED_PATH,
                "Built-in skills are read-only and are updated by Server releases",
            )
    relative_path = f"skills/{normalized}"
    path = _workspace_path(workspace_ref, relative_path)
    await service.delete_folder(db, user_id=user.id, path=path)
    await db.commit()
