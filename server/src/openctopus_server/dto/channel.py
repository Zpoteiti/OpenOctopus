from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from openctopus_server.channels.types import OrgChannel

type ChannelState = Literal[
    "stopped",
    "connecting",
    "ready",
    "degraded",
]

ChannelCredential = Annotated[str, Field(min_length=1)]


class ChannelConfigPatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    bot_token: ChannelCredential | None = None
    app_token: ChannelCredential | None = None
    bot_id: ChannelCredential | None = None
    bot_secret: ChannelCredential | None = None
    oauth_client_id: ChannelCredential | None = None
    oauth_client_secret: ChannelCredential | None = None
    clear_oauth: bool | None = None

    @model_validator(mode="after")
    def require_non_null_patch(self) -> ChannelConfigPatchRequest:
        if not self.model_fields_set or any(
            getattr(self, field) is None for field in self.model_fields_set
        ):
            raise ValueError("channel patch fields must be non-null")
        return self


class ChannelBotResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: str
    name: str | None
    avatar_url: str | None


class ChannelLastErrorResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    code: str
    message: str = Field(max_length=512)
    at: datetime


class ChannelConfigResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    channel: OrgChannel
    configured: bool
    state: ChannelState
    can_manage: bool
    bot: ChannelBotResponse | None
    credential_hint: Literal["Configured"] | None
    oauth_configured: bool
    last_error: ChannelLastErrorResponse | None
