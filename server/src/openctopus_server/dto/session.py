from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.json_schema import SkipJsonSchema

PermissionMode = Literal["read_only", "request_review", "turbo"]


class SessionPatchRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "anyOf": [
                {"required": ["title"]},
                {"required": ["read_through_message_id"]},
                {"required": ["permission_mode"]},
            ]
        },
    )

    title: Annotated[str, Field(min_length=1, max_length=120)] | SkipJsonSchema[
        None
    ] = None
    read_through_message_id: UUID | SkipJsonSchema[None] = None
    permission_mode: PermissionMode | SkipJsonSchema[None] = None

    @model_validator(mode="after")
    def require_non_null_update(self) -> "SessionPatchRequest":
        fields = self.model_fields_set
        if not fields:
            raise ValueError("at least one session field is required")
        if "title" in fields and self.title is None:
            raise ValueError("title must not be null")
        if "read_through_message_id" in fields and self.read_through_message_id is None:
            raise ValueError("read_through_message_id must not be null")
        if "permission_mode" in fields and self.permission_mode is None:
            raise ValueError("permission_mode must not be null")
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
    permission_mode: PermissionMode = "request_review"
    session_approved_prefixes: list[list[str]] = Field(default_factory=list)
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


class InteractionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    session_id: UUID
    turn_id: UUID
    user_id: UUID | None = None
    kind: Literal["tool_approval", "ask_user"]
    status: Literal["pending", "resolved", "expired", "cancelled"]
    payload: dict[str, Any]
    response: dict[str, Any] | None = None
    expires_at: datetime
    created_at: datetime
    resolved_at: datetime | None = None


class InteractionAnswerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    header: str = Field(min_length=1, max_length=25)
    selected: list[str] = Field(default_factory=list, max_length=6)
    custom_answer: str | None = Field(default=None, max_length=2000)


class InteractionRespondRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: (
        Literal["approve", "approve_prefix", "deny", "skip"] | SkipJsonSchema[None]
    ) = None
    answers: list[InteractionAnswerRequest] | SkipJsonSchema[None] = None

    @model_validator(mode="after")
    def require_one_form(self) -> "InteractionRespondRequest":
        if (self.decision is None) == (self.answers is None):
            raise ValueError("exactly one of decision or answers is required")
        return self
