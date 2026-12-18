from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from openctopus_server.channels.types import ExternalChannel, GroupReplyMode

type ChannelGrantRole = Literal["viewer", "editor"]


class ChannelBindingCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    platform: ExternalChannel
    chat_id: Annotated[str, Field(min_length=1, max_length=256)]
    display_name: Annotated[str, Field(min_length=1, max_length=120)] | None = None


class ChannelBindingPatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: Annotated[str, Field(min_length=1, max_length=120)] | None = None
    default_workspace_id: UUID | None = None
    group_mode: GroupReplyMode | None = None
    group_reply_guidance: Annotated[str, Field(max_length=500)] | None = None


class ChannelBoundWorkspaceResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    workspace_id: UUID
    workspace_name: str
    workspace_suffix: str
    role: ChannelGrantRole
    is_default: bool
    created_at: datetime


class ChannelBoundDeviceResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    device_id: UUID
    device_name: str
    role: ChannelGrantRole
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
    default_workspace_id: UUID | None
    group_mode: GroupReplyMode
    group_reply_guidance: str | None
    can_manage: bool
    workspaces: list[ChannelBoundWorkspaceResponse]
    devices: list[ChannelBoundDeviceResponse]
    members: list[ChannelMemberResponse]
    created_at: datetime
    updated_at: datetime
