from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field

from openctopus_server.dto.device import (
    GrantSubjectKind,
    ResourceGrantRequest,
    ResourceGrantResponse,
    ResourceTransferRequest,
)

WorkspaceRole = Literal["owner", "editor", "viewer"]
WorkspaceGrantRole = Literal["editor", "viewer"]


class WorkspaceCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    quota_bytes: int = Field(ge=1)


class WorkspacePatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    quota_bytes: int | None = Field(default=None, ge=1)


class WorkspaceMemberCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: UUID | None = None
    email: EmailStr | None = None
    role: WorkspaceGrantRole = "editor"


class WorkspaceMemberResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: UUID
    email: str
    name: str
    role: WorkspaceRole = "editor"


class _WorkspaceResponseBase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    name: str
    quota_bytes: int
    bytes_used: int
    locked: bool


class PersonalWorkspaceResponse(_WorkspaceResponseBase):
    type: Literal["personal"]


class SharedWorkspaceResponse(_WorkspaceResponseBase):
    type: Literal["shared"]
    suffix: str
    ref: str
    owner_id: UUID
    owner_name: str | None = None
    role: WorkspaceRole = "owner"
    can_manage: bool = False
    members: list[WorkspaceMemberResponse] | None = None


__all__ = [
    "GrantSubjectKind",
    "PersonalWorkspaceResponse",
    "ResourceGrantRequest",
    "ResourceGrantResponse",
    "ResourceTransferRequest",
    "SharedWorkspaceResponse",
    "WorkspaceCreateRequest",
    "WorkspaceGrantRole",
    "WorkspaceMemberCreateRequest",
    "WorkspaceMemberPage",
    "WorkspaceMemberResponse",
    "WorkspacePage",
    "WorkspacePatchRequest",
    "WorkspaceResponse",
    "WorkspaceRole",
]


WorkspaceResponse = Annotated[
    PersonalWorkspaceResponse | SharedWorkspaceResponse,
    Field(discriminator="type"),
]


class WorkspacePage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[WorkspaceResponse]
    limit: int
    offset: int
    next_offset: int | None
    truncated: bool = False


class WorkspaceMemberPage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[WorkspaceMemberResponse]
    limit: int
    offset: int
    next_offset: int | None
    truncated: bool = False
