"""Core relational model for OpenOctopus v2 (SQLAlchemy 2.0 typed ORM).

Tables: ``users``, ``sessions``, ``session_members``,
``devices``, ``api_tokens``, ``audit_logs``, ``memory_items``,
``oauth_identities``, ``auth_action_tokens``.

Conventions:
- UUID primary keys (native ``uuid`` columns), generated client-side.
- ``created_at`` / ``updated_at`` maintained by the database (``now()``).
- Naming convention keeps Alembic autogenerate diffs deterministic.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """Declarative base shared by every ORM model."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class MemberRole(enum.StrEnum):
    """ACL role on a session (Owner > Editor > Viewer)."""

    OWNER = "owner"
    EDITOR = "editor"
    VIEWER = "viewer"


def _uuid4() -> uuid.UUID:
    return uuid.uuid4()


class TimestampMixin:
    """``created_at`` / ``updated_at`` maintained server-side."""

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class User(Base, TimestampMixin):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    display_name: Mapped[str] = mapped_column(String(128), nullable=False)
    # PR #152: user IANA timezone for per-message local timestamps & scheduling.
    timezone: Mapped[str | None] = mapped_column(String(64), nullable=True)
    enable_native_search: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true"), default=True
    )
    # Step 7: email ownership verified (registration is unverified by default).
    email_verified: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )
    # Step 7: monotonically bumped by password reset; JWTs carry ``tv`` and a
    # mismatch revokes every previously issued access token instantly.
    token_version: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    # v2.1: per-user default HITL policy; per-message payloads override it.
    default_permission_mode: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        server_default=text("'request_review'"),
        default="request_review",
    )
    # PR B: global last-used model (cross-device default for new sessions).
    last_model_connection_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    last_model_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_model_variant: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # PR B: backend-synced favorite models (pinned in Web ModelPicker and channel /models).
    favorite_models: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'[]'::jsonb"),
        default=list,
    )

    __table_args__ = (
        Index("uq_users_email", "email", unique=True),
    )


class OAuthIdentity(Base):
    """Step 7: a linked external identity (Google / Discord) bound to one user.

    ``(provider, provider_user_id)`` is globally unique — an external account
    links to exactly one OpenOctopus user; ``user_id`` cascades on deletion.
    """

    __tablename__ = "oauth_identities"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    provider_user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    provider_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    provider_email_verified: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index(
            "uq_oauth_identities_provider_uid",
            "provider",
            "provider_user_id",
            unique=True,
        ),
        Index("ix_oauth_identities_user_id", "user_id"),
    )


class AuthActionToken(Base):
    """Step 7: single-use action tokens (hash only, never plaintext).

    ``kind`` values: ``password_reset``, ``email_verify``, ``oauth_email_link``,
    ``oauth_login_code``, ``oauth_pending``. ``payload`` (JSONB) carries the
    per-kind context (provider identity, suggested email, display name).
    """

    __tablename__ = "auth_action_tokens"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    email: Mapped[str] = mapped_column(
        String(320), nullable=False, server_default=text("''"), default=""
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict[str, object] | None] = mapped_column(JSONB, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("uq_auth_action_tokens_token_hash", "token_hash", unique=True),
        Index("ix_auth_action_tokens_user_kind", "user_id", "kind"),
    )


class Session(Base, TimestampMixin):
    __tablename__ = "sessions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE"), nullable=False
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False, default="New session")
    created_by: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    is_group: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )
    kind: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'session'"), default="session"
    )
    active_thread_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    parent_session_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sessions.id", ondelete="SET NULL"), nullable=True
    )

    __table_args__ = (
        Index("ix_sessions_created_by", "created_by"),
        Index("ix_sessions_team_id", "team_id"),
        Index("ix_sessions_team_kind", "team_id", "kind"),
    )


class SessionMember(Base):
    """Composite-key membership: who may see/participate in a session."""

    __tablename__ = "session_members"

    session_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    role: Mapped[MemberRole] = mapped_column(
        Enum(
            MemberRole,
            name="member_role",
            values_callable=lambda roles: [role.value for role in roles],
        ),
        nullable=False,
        default=MemberRole.VIEWER,
    )
    last_read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # PR B: per-(session_id, user_id) model & permission memory (works for Web/DM AND groups).
    model_connection_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    model_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    model_variant: Mapped[str | None] = mapped_column(String(32), nullable=True)
    permission_mode: Mapped[str | None] = mapped_column(String(32), nullable=True)
    pending_command: Mapped[dict[str, object] | None] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        Index("ix_session_members_user_id", "user_id"),
    )


class Device(Base, TimestampMixin):
    """A paired computer (desktop app / headless host) with capability policy."""

    __tablename__ = "devices"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    platform: Mapped[str] = mapped_column(String(32), nullable=False, default="unknown")
    allow_exec: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )
    allow_file_write: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )
    allow_web_fetch: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )
    allow_browser: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )
    allow_screen: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )
    allow_input: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )
    workspace_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_devices_user_id", "user_id"),
        Index("ix_devices_team_id", "team_id"),
    )


class ApiToken(Base):
    """PAT tokens for headless clients and inbound webhooks (hash only)."""

    __tablename__ = "api_tokens"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("uq_api_tokens_token_hash", "token_hash", unique=True),
        Index("ix_api_tokens_user_id", "user_id"),
    )


class AuditLog(Base):
    """Append-only audit trail (user, session, action, resource, JSON detail)."""

    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    team_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("teams.id", ondelete="SET NULL"), nullable=True
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sessions.id", ondelete="SET NULL"), nullable=True
    )
    action: Mapped[str] = mapped_column(String(128), nullable=False)
    resource: Mapped[str] = mapped_column(String(255), nullable=False)
    detail: Mapped[dict[str, object] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_audit_logs_team_id", "team_id"),
        Index("ix_audit_logs_user_id", "user_id"),
        Index("ix_audit_logs_session_id", "session_id"),
        Index("ix_audit_logs_created_at", "created_at"),
    )


class MemoryItem(Base, TimestampMixin):
    """Long-term memory with optional pgvector embedding for semantic retrieval.

    Strictly team-scoped: every memory row belongs to exactly one team, so
    retrieval can never cross tenant boundaries.

    Versioned documents (``document_key`` in {"SOUL.md", "MEMORY.md"}) keep
    ``version`` monotonic and mark exactly one row ``is_current``; plain notes
    leave ``document_key`` NULL.
    """

    __tablename__ = "memory_items"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=True
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False, default="note")
    content: Mapped[str] = mapped_column(Text, nullable=False)
    embedding: Mapped[list[float] | None] = mapped_column(Vector(1536), nullable=True)
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1"), default=1
    )
    document_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_current: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true"), default=True
    )
    # "personal" (global per-user brain) | "org" (shared inside one org/team)
    scope: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'org'"), default="org"
    )

    __table_args__ = (
        Index("ix_memory_items_team_id", "team_id"),
        Index("ix_memory_items_user_id", "user_id"),
        Index("ix_memory_items_session_id", "session_id"),
        Index("ix_memory_items_team_document", "team_id", "document_key", "is_current"),
        Index(
            "ix_memory_items_user_scope_doc",
            "user_id",
            "scope",
            "document_key",
            "is_current",
        ),
    )
