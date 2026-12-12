from __future__ import annotations

from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, EmailStr, Field

from openctopus_server.channels.types import ExternalChannel


class PlatformIdentityResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    platform: ExternalChannel
    platform_user_id: str
    platform_username: str | None
    dm_chat_id: str | None
    linked_at: datetime


class ClaimTokenInspectResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    platform: ExternalChannel
    platform_username: str | None
    expires_at: datetime
    oauth_configured: bool
    already_linked: bool


class ClaimTokenConsumeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    token: Annotated[str, Field(min_length=1, max_length=256)]


class ClaimTokenRegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    token: Annotated[str, Field(min_length=1, max_length=256)]
    email: EmailStr
    password: str = Field(min_length=8)
    name: Annotated[str, Field(min_length=1, max_length=120)]
