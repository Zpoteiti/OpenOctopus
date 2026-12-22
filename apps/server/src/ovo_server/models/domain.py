"""Step 4 domain foundation models: resource ACL, workspaces, model pool & ledger.

Tables:
- ``device_shares`` — 3-tier (viewer/editor/owner) sharing to a user or org.
- ``cloud_workspaces`` — first-class personal/org S3 workspaces with ownership.
- ``workspace_shares`` — 3-tier sharing for ``cloud_workspaces``.
- ``model_connections`` — multi-provider credential pools (per-user or per-org).
- ``llm_usage_ledger`` — immutable per-turn billing & token attribution ledger.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ovo_server.models.core import Base, TimestampMixin, _uuid4

#: Canonical capability tags a ``ModelConnection`` may declare. ``None`` or an
#: empty list is treated by consumers as ``["chat"]``.
ALLOWED_MODEL_CAPABILITIES: tuple[str, ...] = (
    "chat",
    "vision",
    "voice_realtime",
    "stt",
    "tts",
    "fast_decision",
)


def effective_model_capabilities(raw: list[str] | None) -> list[str]:
    """Return the declared capabilities, defaulting empty/None to ``["chat"]``."""
    if not raw:
        return ["chat"]
    cleaned = [str(item).strip() for item in raw if str(item).strip()]
    return cleaned or ["chat"]


class ResourceRole(enum.StrEnum):
    """3-tier resource sharing role (Owner > Editor > Viewer)."""

    VIEWER = "viewer"
    EDITOR = "editor"
    OWNER = "owner"


class DeviceShare(Base):
    """Explicit 3-tier share granting a user or org access to a device."""

    __tablename__ = "device_shares"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    device_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("devices.id", ondelete="CASCADE"), nullable=False
    )
    # "user" | "org"
    grantee_type: Mapped[str] = mapped_column(String(16), nullable=False)
    grantee_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    role: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        server_default=text("'viewer'"),
        default=ResourceRole.VIEWER.value,
    )
    granted_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index(
            "uq_device_shares_device_grantee",
            "device_id",
            "grantee_type",
            "grantee_id",
            unique=True,
        ),
        Index("ix_device_shares_grantee", "grantee_type", "grantee_id"),
    )


class CloudWorkspace(Base, TimestampMixin):
    """First-class cloud workspace backed by an S3 prefix."""

    __tablename__ = "cloud_workspaces"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    org_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("teams.id", ondelete="SET NULL"), nullable=True
    )
    s3_prefix: Mapped[str] = mapped_column(String(128), nullable=False)
    is_default: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )

    __table_args__ = (
        Index("uq_cloud_workspaces_s3_prefix", "s3_prefix", unique=True),
        Index("ix_cloud_workspaces_owner_user_id", "owner_user_id"),
        Index("ix_cloud_workspaces_org_id", "org_id"),
    )


class WorkspaceShare(Base):
    """Explicit 3-tier share granting a user or org access to a cloud workspace."""

    __tablename__ = "workspace_shares"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("cloud_workspaces.id", ondelete="CASCADE"), nullable=False
    )
    # "user" | "org"
    grantee_type: Mapped[str] = mapped_column(String(16), nullable=False)
    grantee_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    role: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        server_default=text("'viewer'"),
        default=ResourceRole.VIEWER.value,
    )
    granted_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index(
            "uq_workspace_shares_ws_grantee",
            "workspace_id",
            "grantee_type",
            "grantee_id",
            unique=True,
        ),
        Index("ix_workspace_shares_grantee", "grantee_type", "grantee_id"),
    )


class ModelConnection(Base, TimestampMixin):
    """Named provider credential belonging to a user or org (multi-provider pool).

    ``api_key`` is AES-256-GCM encrypted at rest; plaintext never leaves memory.
    """

    __tablename__ = "model_connections"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    # "user" | "org"
    owner_type: Mapped[str] = mapped_column(String(16), nullable=False)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    api_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    base_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    default_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    default_variant: Mapped[str | None] = mapped_column(String(32), nullable=True)
    allowed_models: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    is_default: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true"), default=True
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    # v2.1: custom model metadata (declared manually; the catalog stays a hint).
    context_window: Mapped[int | None] = mapped_column(Integer, nullable=True)
    supports_reasoning: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    reasoning_effort_levels: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    model_capabilities: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    cost_input_per_1m: Mapped[Decimal | None] = mapped_column(Numeric(12, 6), nullable=True)
    cost_output_per_1m: Mapped[Decimal | None] = mapped_column(Numeric(12, 6), nullable=True)
    cost_cache_read_per_1m: Mapped[Decimal | None] = mapped_column(Numeric(12, 6), nullable=True)
    cost_cache_write_per_1m: Mapped[Decimal | None] = mapped_column(Numeric(12, 6), nullable=True)

    __table_args__ = (Index("ix_model_connections_owner", "owner_type", "owner_id"),)


class OrgGroup(Base, TimestampMixin):
    """v2.1: a named permission group inside one organization.

    ``allowed_model_connection_ids`` is a list of UUID strings; ``NULL`` means
    every org model connection is allowed for members of this group.
    """

    __tablename__ = "org_groups"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    allowed_model_connection_ids: Mapped[list[str] | None] = mapped_column(
        JSONB, nullable=True
    )
    # "none" | "viewer" | "editor"
    device_access: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'viewer'"), default="viewer"
    )
    allowed_device_ids: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    # "none" | "viewer" | "editor"
    workspace_access: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'viewer'"), default="viewer"
    )
    allowed_workspace_ids: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        Index("uq_org_groups_team_name", "team_id", "name", unique=True),
        Index("ix_org_groups_team_id", "team_id"),
    )


class OrgGroupMember(Base):
    """Composite-key membership of an OpenOctopus user in an :class:`OrgGroup`."""

    __tablename__ = "org_group_members"

    group_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("org_groups.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_org_group_members_user_id", "user_id"),
    )


class LlmUsageLedger(Base):
    """Immutable billing & token snapshot for every LLM call.

    ``connection_id`` intentionally carries NO foreign key so deleting a
    connection never erases historical billing entries.
    """

    __tablename__ = "llm_usage_ledger"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    # "org:<uuid>" | "user:<uuid>" | "trial:<uuid>"
    billed_to: Mapped[str] = mapped_column(String(64), nullable=False)
    billed_org_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    invoker_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sessions.id", ondelete="SET NULL"), nullable=True
    )
    connection_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    model_name: Mapped[str] = mapped_column(String(128), nullable=False)
    variant: Mapped[str | None] = mapped_column(String(32), nullable=True)
    input_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    output_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    cached_input_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    reasoning_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    total_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    estimated_cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(12, 6), nullable=False, server_default=text("0"), default=Decimal("0")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_llm_usage_ledger_billed_org_id", "billed_org_id"),
        Index("ix_llm_usage_ledger_invoker_user_id", "invoker_user_id"),
        Index("ix_llm_usage_ledger_billed_to", "billed_to"),
        Index("ix_llm_usage_ledger_created_at", "created_at"),
    )
