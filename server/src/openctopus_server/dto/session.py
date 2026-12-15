from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.json_schema import SkipJsonSchema


class SessionPatchRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "anyOf": [
                {"required": ["title"]},
                {"required": ["read_through_message_id"]},
            ]
        },
    )

    title: Annotated[str, Field(min_length=1, max_length=120)] | SkipJsonSchema[
        None
    ] = None
    read_through_message_id: UUID | SkipJsonSchema[None] = None

    @model_validator(mode="after")
    def require_non_null_update(self) -> "SessionPatchRequest":
        fields = self.model_fields_set
        if not fields:
            raise ValueError("at least one session field is required")
        if "title" in fields and self.title is None:
            raise ValueError("title must not be null")
        if "read_through_message_id" in fields and self.read_through_message_id is None:
            raise ValueError("read_through_message_id must not be null")
        return self


class SessionSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allow_personal_resources: bool


class SessionSettingsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: UUID
    allow_personal_resources: bool


class SessionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    scope: Literal["personal", "channel"] = "personal"
    user_id: UUID | None
    channel_binding_id: UUID | None = None
    parent_session_id: UUID | None = None
    session_key: str
    channel: str
    chat_id: str
    title: str
    last_inbound_at: datetime | None
    unread: bool
    cancel_requested: bool
    can_manage: bool = True
    allow_personal_resources: bool = True
    created_at: datetime


class DelegateSessionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: UUID
    parent_session_id: UUID
    title: str
    status: Literal["running", "completed", "failed", "cancelled"]
    background: bool
    created_at: datetime
    last_inbound_at: datetime | None = None
