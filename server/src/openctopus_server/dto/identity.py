from __future__ import annotations

from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, EmailStr, Field

from openctopus_server.channels.types import ExternalChannel
from openctopus_server.dto.user import UserResponse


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


class PendingOAuthInspectResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    platform: ExternalChannel
    platform_username: str | None
    suggested_name: str
    suggested_email: str | None
    email_exists: bool
    expires_at: datetime
    already_linked: bool
    redirect_path: str


class PendingOAuthRegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    token: Annotated[str, Field(min_length=1, max_length=2048)]
    email: EmailStr
    name: Annotated[str, Field(min_length=1, max_length=120)]
    password: Annotated[str, Field(min_length=8)] | None = None
    admin_token: str | None = None


class PendingOAuthLinkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    token: Annotated[str, Field(min_length=1, max_length=2048)]


class PendingOAuthLinkResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    identity: PlatformIdentityResponse
    redirect_path: str


class PendingOAuthAuthResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    jwt: str
    user: UserResponse
    redirect_path: str
