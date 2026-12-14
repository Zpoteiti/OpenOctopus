from __future__ import annotations

from typing import Literal, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.auth.dependencies import get_current_user, require_admin
from openctopus_server.db.models import User
from openctopus_server.db.session import get_db
from openctopus_server.dto.channel_binding import (
    ChannelBindingCreateRequest,
    ChannelBindingPatchRequest,
    ChannelBindingResponse,
    ChannelBoundDeviceResponse,
    ChannelBoundWorkspaceResponse,
    ChannelMemberResponse,
)
from openctopus_server.dto.error import ErrorResponse
from openctopus_server.services import channel_bindings

router = APIRouter(prefix="/api/channel-bindings", tags=["Channel Bindings"])


def _response(view: channel_bindings.ChannelBindingView) -> ChannelBindingResponse:
    return ChannelBindingResponse(
        id=view.id,
        platform=view.platform,
        chat_id=view.chat_id,
        display_name=view.display_name,
        default_workspace_id=view.default_workspace_id,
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
) -> Response:
    del user
    await channel_bindings.delete_binding(db, binding_id=binding_id)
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
