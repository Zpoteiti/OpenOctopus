from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class AuditEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: UUID
    user_id: UUID
    session_id: UUID | None
    actor_kind: Literal["agent", "cli", "api"]
    action: str
    target_type: str
    target_id: str | None
    summary: str
    status: Literal["ok", "denied", "failed"]
    created_at: datetime


class AuditListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[AuditEntry]
    next_offset: int | None
