"""Pydantic request/response schemas for the v2 REST API.

Rule: model API keys are write-only inputs; every response carries the masked
form (``api_key_masked``) or a boolean (``api_key_set``) — never plaintext.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, EmailStr, Field

# -- auth ----------------------------------------------------------------------


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=256)
    display_name: str = Field(min_length=1, max_length=128)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class UserOut(BaseModel):
    id: uuid.UUID
    email: str
    display_name: str
    is_platform_admin: bool


class AuthResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    user: UserOut


# -- PATs ------------------------------------------------------------------------


class TokenCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    expires_at: datetime | None = None


class TokenOut(BaseModel):
    id: uuid.UUID
    name: str
    created_at: datetime
    last_used_at: datetime | None
    expires_at: datetime | None


class TokenCreatedResponse(TokenOut):
    # Shown exactly once at creation; never retrievable afterwards.
    token: str


# -- teams ------------------------------------------------------------------------


class TeamCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    slug: str | None = Field(default=None, max_length=64)
    allow_member_byok: bool = True
    permission_mode: Literal["read_only", "request_review", "turbo"] = "request_review"


class TeamUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    allow_member_byok: bool | None = None
    permission_mode: Literal["read_only", "request_review", "turbo"] | None = None


class TeamOut(BaseModel):
    id: uuid.UUID
    name: str
    slug: str
    is_personal: bool
    allow_member_byok: bool
    permission_mode: str
    created_at: datetime


class TeamMemberOut(BaseModel):
    user_id: uuid.UUID
    email: str
    display_name: str
    role: str


class SetMemberRoleRequest(BaseModel):
    role: Literal["owner", "admin", "member"]


class InviteCreateRequest(BaseModel):
    role: Literal["admin", "member"] = "member"
    max_uses: int | None = Field(default=None, ge=1)
    expires_at: datetime | None = None


class InviteOut(BaseModel):
    id: uuid.UUID
    team_id: uuid.UUID
    code: str
    role: str
    max_uses: int | None
    uses_count: int
    expires_at: datetime | None
    created_at: datetime


class JoinTeamRequest(BaseModel):
    code: str = Field(min_length=4, max_length=32)


# -- model configuration ------------------------------------------------------------


class ModelConfigUpsertRequest(BaseModel):
    provider: str = Field(min_length=1, max_length=32)
    model_name: str = Field(min_length=1, max_length=128)
    api_key: str | None = None
    base_url: str | None = Field(default=None, max_length=512)
    is_default: bool = False
    daily_budget_usd: float | None = Field(default=None, ge=0)


class ModelConfigOut(BaseModel):
    id: uuid.UUID
    provider: str
    model_name: str
    api_key_set: bool
    api_key_masked: str
    base_url: str | None
    is_default: bool
    daily_budget_usd: float | None = None


class PersonalModelConfigOut(ModelConfigOut):
    user_id: uuid.UUID
    team_id: uuid.UUID | None = None


class TrialPolicyOut(BaseModel):
    enabled: bool
    max_rounds_per_user_per_day: int
    max_cost_usd_per_user_per_day: float
    provider: str
    model_name: str
    api_key_set: bool
    api_key_masked: str
    base_url: str | None


class TrialPolicyUpdateRequest(BaseModel):
    enabled: bool | None = None
    max_rounds_per_user_per_day: int | None = Field(default=None, ge=1)
    max_cost_usd_per_user_per_day: float | None = Field(default=None, ge=0)
    provider: str | None = Field(default=None, max_length=32)
    model_name: str | None = Field(default=None, max_length=128)
    api_key: str | None = None
    base_url: str | None = Field(default=None, max_length=512)


class ModelResolveOut(BaseModel):
    source: str
    provider: str
    model_name: str
    base_url: str | None
    api_key_set: bool


# -- sessions & conversations ------------------------------------------------------


class SessionCreateRequest(BaseModel):
    title: str = Field(default="New session", min_length=1, max_length=255)


class SessionUpdateRequest(BaseModel):
    title: str = Field(min_length=1, max_length=255)


class SessionOut(BaseModel):
    id: uuid.UUID
    team_id: uuid.UUID
    title: str
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime
    unread_count: int = 0
    last_read_at: datetime | None = None


class SessionDetailOut(SessionOut):
    permission_mode: str


class MessageOut(BaseModel):
    id: uuid.UUID
    session_id: uuid.UUID
    author_id: uuid.UUID | None
    role: str
    kind: str
    content: str
    tool_name: str | None
    tool_call_id: str | None
    detail: dict[str, Any] | None
    created_at: datetime


class MessageCreateRequest(BaseModel):
    content: str = Field(min_length=1)


class ApprovalOut(BaseModel):
    session_id: uuid.UUID
    pending: bool
    actions: list[dict[str, Any]]
    allowed_decisions: list[str]


class ApprovalResolveRequest(BaseModel):
    decision: Literal["approve", "reject", "respond", "edit"]
    message: str | None = None
