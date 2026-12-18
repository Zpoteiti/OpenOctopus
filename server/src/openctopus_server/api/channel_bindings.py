from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Literal, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response, status
from pydantic_ai_harness.memory import MemoryConflictError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.api.dream import get_dream_service
from openctopus_server.api.memory import MemoryEdit, MemoryNote, MemoryPage
from openctopus_server.api.sessions import get_chat_runtime
from openctopus_server.auth.dependencies import get_current_user, require_admin
from openctopus_server.automations.dream import (
    DreamService,
    next_midnight,
    run_detail,
    run_response,
)
from openctopus_server.chat.memory import MEMORY_MAX_CHARS, channel_memory_path
from openctopus_server.chat.runner import ChatRuntime
from openctopus_server.db.models import DreamRun, User
from openctopus_server.db.session import get_db
from openctopus_server.dto.channel_binding import (
    ChannelBindingCreateRequest,
    ChannelBindingPatchRequest,
    ChannelBindingResponse,
    ChannelBoundDeviceResponse,
    ChannelBoundWorkspaceResponse,
    ChannelMemberResponse,
)
from openctopus_server.dto.dream import DreamRunDetail, DreamRunsResponse
from openctopus_server.dto.error import ErrorResponse
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import OpenOctopusError, WorkspaceError
from openctopus_server.provider.decisions import is_llm_configured
from openctopus_server.services import channel_bindings

router = APIRouter(prefix="/api/channel-bindings", tags=["Channel Bindings"])


def _response(view: channel_bindings.ChannelBindingView) -> ChannelBindingResponse:
    return ChannelBindingResponse(
        id=view.id,
        platform=view.platform,
        chat_id=view.chat_id,
        display_name=view.display_name,
        default_workspace_id=view.default_workspace_id,
        group_mode=view.group_mode,
        group_reply_guidance=view.group_reply_guidance,
        can_manage=view.can_manage,
        workspaces=[
            ChannelBoundWorkspaceResponse(
                workspace_id=ws.workspace_id,
                workspace_name=ws.workspace_name,
                workspace_suffix=ws.workspace_suffix,
                role=ws.role,
                is_default=ws.is_default,
                created_at=ws.created_at,
            )
            for ws in view.workspaces
        ],
        devices=[
            ChannelBoundDeviceResponse(
                device_id=dev.device_id,
                device_name=dev.device_name,
                role=dev.role,
                created_at=dev.created_at,
            )
            for dev in view.devices
        ],
        members=[
            ChannelMemberResponse(
                user_id=mem.user_id,
                name=mem.name,
                email=mem.email,
                source=cast(Literal["observed", "manual"], mem.source),
                last_seen_at=mem.last_seen_at,
            )
            for mem in view.members
        ],
        created_at=view.created_at,
        updated_at=view.updated_at,
    )


@router.get("", response_model=list[ChannelBindingResponse])
async def list_channel_bindings(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[ChannelBindingResponse]:
    user_id = user.id
    is_admin = user.is_admin
    views = await channel_bindings.list_bindings(db, user_id=user_id, is_admin=is_admin)
    return [_response(view) for view in views]


@router.post(
    "",
    response_model=ChannelBindingResponse,
    status_code=201,
    responses={
        400: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
    },
)
async def create_channel_binding(
    body: ChannelBindingCreateRequest,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> ChannelBindingResponse:
    created_by = user.id
    view = await channel_bindings.create_binding(
        db,
        platform=body.platform,
        chat_id=body.chat_id,
        display_name=body.display_name,
        created_by=created_by,
    )
    return _response(view)


@router.get(
    "/{binding_id}",
    response_model=ChannelBindingResponse,
    responses={404: {"model": ErrorResponse}},
)
async def get_channel_binding(
    binding_id: UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ChannelBindingResponse:
    user_id = user.id
    is_admin = user.is_admin
    view = await channel_bindings.get_binding(
        db,
        binding_id=binding_id,
        user_id=user_id,
        is_admin=is_admin,
    )
    return _response(view)


@router.patch(
    "/{binding_id}",
    response_model=ChannelBindingResponse,
    responses={
        400: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
    },
)
async def patch_channel_binding(
    binding_id: UUID,
    body: ChannelBindingPatchRequest,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> ChannelBindingResponse:
    del user
    kwargs: dict[str, object] = {}
    if "display_name" in body.model_fields_set:
        kwargs["display_name"] = body.display_name
    if "default_workspace_id" in body.model_fields_set:
        kwargs["default_workspace_id"] = body.default_workspace_id
    if "group_mode" in body.model_fields_set:
        if body.group_mode is None:
            raise OpenOctopusError(
                ErrorCode.INVALID_REQUEST,
                "group_mode cannot be null",
            )
        kwargs["group_mode"] = body.group_mode
    if "group_reply_guidance" in body.model_fields_set:
        kwargs["group_reply_guidance"] = body.group_reply_guidance
    view = await channel_bindings.update_binding(
        db,
        binding_id=binding_id,
        **kwargs,  # type: ignore[arg-type]
    )
    return _response(view)


@router.delete(
    "/{binding_id}",
    status_code=204,
    response_model=None,
    responses={
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
    },
)
async def delete_channel_binding(
    binding_id: UUID,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    runtime: ChatRuntime = Depends(get_chat_runtime),
) -> Response:
    del user
    await channel_bindings.delete_binding(db, binding_id=binding_id)
    await runtime.memory.purge_channel(binding_id)
    return Response(status_code=204)


@router.put(
    "/{binding_id}/members/{member_user_id}",
    response_model=ChannelBindingResponse,
    responses={
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
    },
)
async def put_channel_member(
    binding_id: UUID,
    member_user_id: UUID,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> ChannelBindingResponse:
    del user
    view = await channel_bindings.put_member(
        db,
        binding_id=binding_id,
        target_user_id=member_user_id,
    )
    return _response(view)


@router.delete(
    "/{binding_id}/members/{member_user_id}",
    status_code=204,
    response_model=None,
    responses={
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
    },
)
async def delete_channel_member(
    binding_id: UUID,
    member_user_id: UUID,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> Response:
    del user
    await channel_bindings.delete_member(
        db,
        binding_id=binding_id,
        target_user_id=member_user_id,
    )
    return Response(status_code=204)


def _channel_mem_path(binding_id: UUID, path: str) -> str:
    try:
        return channel_memory_path(binding_id, path)
    except ValueError as exc:
        raise WorkspaceError(ErrorCode.WORKSPACE_INVALID_REQUEST, str(exc)) from None


@router.get(
    "/{binding_id}/memory",
    response_model=MemoryPage,
    responses={404: {"model": ErrorResponse}},
)
async def list_channel_memory_notes(
    binding_id: UUID,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=100),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    runtime: ChatRuntime = Depends(get_chat_runtime),
) -> MemoryPage:
    await channel_bindings.get_binding(
        db,
        binding_id=binding_id,
        user_id=user.id,
        is_admin=user.is_admin,
    )
    prefix = f"channel/{binding_id}/main/"
    paths = await runtime.memory.store.list_paths(prefix, limit=offset + limit + 1)
    return MemoryPage(
        paths=[path[len(prefix) :] for path in paths[offset : offset + limit]],
        next_offset=offset + limit if len(paths) > offset + limit else None,
    )


@router.get(
    "/{binding_id}/memory/{path:path}",
    response_model=MemoryNote,
    responses={400: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
)
async def read_channel_memory_note(
    binding_id: UUID,
    path: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    runtime: ChatRuntime = Depends(get_chat_runtime),
) -> MemoryNote:
    await channel_bindings.get_binding(
        db,
        binding_id=binding_id,
        user_id=user.id,
        is_admin=user.is_admin,
    )
    note = await runtime.memory.store.read(
        _channel_mem_path(binding_id, path),
        max_chars=MEMORY_MAX_CHARS,
    )
    if note is not None and note.truncated:
        raise WorkspaceError(ErrorCode.WORKSPACE_INVALID_REQUEST, "Memory is too large to edit")
    return MemoryNote(
        path=path,
        content=note.content if note else "",
        version=note.version if note else None,
    )


@router.put(
    "/{binding_id}/memory/{path:path}",
    response_model=MemoryNote,
    responses={
        400: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
    },
)
async def write_channel_memory_note(
    binding_id: UUID,
    path: str,
    edit: MemoryEdit,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    runtime: ChatRuntime = Depends(get_chat_runtime),
) -> MemoryNote:
    await channel_bindings.get_binding(
        db,
        binding_id=binding_id,
        user_id=user.id,
        is_admin=True,
    )
    try:
        result = await runtime.memory.store.write(
            _channel_mem_path(binding_id, path),
            edit.content,
            expected_version=edit.expected_version,
        )
    except MemoryConflictError:
        raise WorkspaceError(
            ErrorCode.WORKSPACE_FILE_CHANGED,
            "Memory changed. Reload before saving your edits.",
        ) from None
    return MemoryNote(path=path, content=edit.content, version=result.version)


@router.delete(
    "/{binding_id}/memory/{path:path}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
    responses={
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
    },
)
async def delete_channel_memory_note(
    binding_id: UUID,
    path: str,
    expected_version: str = Query(min_length=1),
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    runtime: ChatRuntime = Depends(get_chat_runtime),
) -> Response:
    await channel_bindings.get_binding(
        db,
        binding_id=binding_id,
        user_id=user.id,
        is_admin=True,
    )
    try:
        await runtime.memory.store.delete(
            _channel_mem_path(binding_id, path),
            expected_version=expected_version,
        )
    except MemoryConflictError:
        raise WorkspaceError(
            ErrorCode.WORKSPACE_FILE_CHANGED,
            "Memory changed. Reload before deleting it.",
        ) from None
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/{binding_id}/dream",
    response_model=DreamRunsResponse,
    responses={404: {"model": ErrorResponse}},
)
async def list_channel_dream_runs(
    binding_id: UUID,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> DreamRunsResponse:
    await channel_bindings.get_binding(
        db,
        binding_id=binding_id,
        user_id=user.id,
        is_admin=user.is_admin,
    )
    available = await is_llm_configured(db)
    runs = list(
        (
            await db.scalars(
                select(DreamRun)
                .where(DreamRun.channel_binding_id == binding_id)
                .order_by(DreamRun.started_at.desc(), DreamRun.id.desc())
                .limit(limit + 1)
                .offset(offset)
            )
        ).all()
    )
    await db.commit()
    return DreamRunsResponse(
        available=available,
        next_run_at=next_midnight(datetime.now(UTC), "UTC"),
        items=[run_response(run) for run in runs[:limit]],
        next_offset=offset + limit if len(runs) > limit else None,
    )


@router.get(
    "/{binding_id}/dream/{run_id}",
    response_model=DreamRunDetail,
    responses={404: {"model": ErrorResponse}},
)
async def get_channel_dream_run(
    binding_id: UUID,
    run_id: UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> DreamRunDetail:
    await channel_bindings.get_binding(
        db,
        binding_id=binding_id,
        user_id=user.id,
        is_admin=user.is_admin,
    )
    run = await db.scalar(
        select(DreamRun).where(
            DreamRun.channel_binding_id == binding_id,
            DreamRun.id == run_id,
        )
    )
    if run is None:
        raise WorkspaceError(ErrorCode.WORKSPACE_NOT_FOUND, "Dream record was not found")
    return run_detail(run)


@router.post(
    "/{binding_id}/dream/{run_id}/restore",
    response_model=DreamRunDetail,
    responses={
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
    },
)
async def restore_channel_dream_run(
    binding_id: UUID,
    run_id: UUID,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    service: DreamService = Depends(get_dream_service),
) -> DreamRunDetail:
    await channel_bindings.get_binding(
        db,
        binding_id=binding_id,
        user_id=user.id,
        is_admin=True,
    )
    return await service.restore_channel(binding_id, run_id)
