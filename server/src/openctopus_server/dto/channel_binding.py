from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from openctopus_server.channels.types import ExternalChannel

type ChannelWorkspaceAccessPolicy = Literal[
    "channel_members",
    "workspace_members_only",
]


class ChannelBindingCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    platform: ExternalChannel
    chat_id: Annotated[str, Field(min_length=1, max_length=256)]
    display_name: Annotated[str, Field(min_length=1, max_length=120)] | None = None


class ChannelBindingPatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    display_name: Annotated[str, Field(min_length=1, max_length=120)] | None = None


class ChannelWorkspaceBindingPutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    access_policy: ChannelWorkspaceAccessPolicy = "channel_members"
    available_in_member_dm: bool = True
    is_default: bool = False


class ChannelDeviceBindingPutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    available_in_member_dm: bool = False


class ChannelBoundWorkspaceResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    workspace_id: UUID
    workspace_name: str
    workspace_suffix: str
    access_policy: ChannelWorkspaceAccessPolicy
    available_in_member_dm: bool
    is_default: bool
    created_at: datetime


class ChannelBoundDeviceResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    device_id: UUID
    device_name: str
    shared_access: Literal["all_users", "bound_channels_only"]
    available_in_member_dm: bool
    created_at: datetime


class ChannelMemberResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    user_id: UUID
    name: str
    email: str
    source: Literal["observed", "manual"]
    last_seen_at: datetime


class ChannelBindingResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: UUID
    platform: ExternalChannel
    chat_id: str
    display_name: str | None
    can_manage: bool
    workspaces: list[ChannelBoundWorkspaceResponse]
    devices: list[ChannelBoundDeviceResponse]
    members: list[ChannelMemberResponse]
    created_at: datetime
    updated_at: datetime
