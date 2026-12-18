from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator

MAX_TOKEN_NAME_CHARS = 80

PatScope = Literal["read", "chat", "manage_personal", "admin"]


class TokenCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    scopes: list[PatScope]
    expires_in_days: StrictInt | None = Field(default=None, ge=1, le=365)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        trimmed = value.strip()
        if not 1 <= len(trimmed) <= MAX_TOKEN_NAME_CHARS:
            raise ValueError("Token name must be 1..80 characters")
        return trimmed

    @field_validator("scopes")
    @classmethod
    def _validate_scopes(cls, value: list[PatScope]) -> list[PatScope]:
        deduped = list(dict.fromkeys(value))
        if not deduped:
            raise ValueError("At least one scope is required")
        return deduped


class TokenItem(BaseModel):
    """Masked PAT metadata; the raw value never reappears after creation."""

    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: UUID
    name: str
    token_prefix: str
    scopes: list[PatScope]
    status: Literal["active", "revoked", "expired"]
    last_used_at: datetime | None
    expires_at: datetime | None
    revoked_at: datetime | None
    created_at: datetime


class TokenCreateResponse(TokenItem):
    """Creation response: the only place the raw token is ever returned."""

    raw_token: str


class TokensResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[TokenItem]
