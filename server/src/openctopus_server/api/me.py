from fastapi import APIRouter, Depends
from fastapi.responses import Response
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.api.sessions import get_chat_runtime
from openctopus_server.auth.dependencies import get_current_user
from openctopus_server.chat.runner import ChatRuntime
from openctopus_server.db.models import User
from openctopus_server.db.session import get_db
from openctopus_server.devices.dependencies import get_device_registry
from openctopus_server.devices.registry import DeviceRegistry
from openctopus_server.dto.usage import UsageSummaryResponse
from openctopus_server.dto.user import UserResponse
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import OpenOctopusError
from openctopus_server.services import users
from openctopus_server.services.usage import get_user_usage_summary
from openctopus_server.workspace.fs import WorkspaceFS, get_workspace_fs

router = APIRouter(prefix="/api/me", tags=["Me"])


class PatchMeRequest(BaseModel):
    name: str | None = None
    email: EmailStr | None = None
    password: str | None = Field(default=None, min_length=8)
    timezone: str | None = None


@router.get("", response_model=UserResponse)
async def get_me(user: User = Depends(get_current_user)) -> UserResponse:
    return UserResponse.model_validate(user)


@router.get("/usage", response_model=UsageSummaryResponse)
async def get_my_usage(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> UsageSummaryResponse:
    return await get_user_usage_summary(db, user=user)


@router.patch("", response_model=UserResponse)
async def patch_me(
    body: PatchMeRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> UserResponse:
    if "timezone" in body.model_fields_set and body.timezone is None:
        raise OpenOctopusError(
            ErrorCode.TIMEZONE_INVALID,
            "Timezone must be a valid IANA name",
        )
    updated = await users.update_user(
        db,
        user,
        name=body.name,
        email=body.email,
        password=body.password,
        timezone=body.timezone,
    )
    return UserResponse.model_validate(updated)


@router.delete("", status_code=204)
async def delete_me(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    workspace_fs: WorkspaceFS = Depends(get_workspace_fs),
    device_registry: DeviceRegistry = Depends(get_device_registry),
    runtime: ChatRuntime = Depends(get_chat_runtime),
) -> Response:
    await users.delete_user(
        db,
        user,
        workspace_fs=workspace_fs,
        device_registry=device_registry,
        runtime=runtime,
    )
    return Response(status_code=204)
