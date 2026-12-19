import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP, UUID
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func, text

from openctopus_server.db.base import Base
from openctopus_server.network_policy import DEFAULT_SSRF_DENYLIST_JSON


class SystemConfig(Base):
    __tablename__ = "system_config"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[Any] = mapped_column(JSONB, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )


class ModelConfiguration(Base):
    """Private model revisions referenced by durable work; never journal credentials."""

    __tablename__ = "model_configurations"
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)


class McpConnection(Base):
    __tablename__ = "mcp_connections"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    device_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("devices.id", ondelete="CASCADE"),
        index=True,
    )
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
        nullable=True,
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    definition: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    app_secret: Mapped[bytes | None] = mapped_column(LargeBinary)

    __table_args__ = (
        Index(
            "mcp_connection_site_name",
            "device_id",
            "owner_user_id",
            "name",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
        CheckConstraint(
            "NOT (device_id IS NOT NULL AND owner_user_id IS NOT NULL)",
            name="check_mcp_connection_scope",
        ),
        CheckConstraint("revision >= 1", name="check_mcp_connection_revision"),
    )


class McpGrant(Base):
    __tablename__ = "mcp_grants"

    connection_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("mcp_connections.id", ondelete="CASCADE"),
        primary_key=True,
    )
    subject: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
    )
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1)
    encrypted: Mapped[bytes | None] = mapped_column(LargeBinary)
    catalog: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    checked_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    error: Mapped[str | None] = mapped_column(Text)
    device_state: Mapped[str | None] = mapped_column(Text)
    provider_revocation: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        CheckConstraint("revision >= 1", name="check_mcp_grant_revision"),
        CheckConstraint(
            "(subject = 'shared' AND user_id IS NULL) OR "
            "(user_id IS NOT NULL AND subject = 'user:' || user_id::text)",
            name="check_mcp_grant_owner",
        ),
    )


class McpAuthAttempt(Base):
    __tablename__ = "mcp_auth_attempts"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    connection_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("mcp_connections.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    subject: Mapped[str] = mapped_column(Text, nullable=False)
    connection_revision: Mapped[int] = mapped_column(BigInteger, nullable=False)
    grant_revision: Mapped[int] = mapped_column(BigInteger, nullable=False)
    browser_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    encrypted: Mapped[bytes | None] = mapped_column(LargeBinary)
    expires_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    __table_args__ = (UniqueConstraint("connection_id", "subject"),)


class ToolOperation(Base):
    """A dispatch receipt closes the uncertain external-effect replay window."""

    __tablename__ = "tool_operations"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sessions.id", ondelete="CASCADE"),
        nullable=False,
    )
    arguments_hash: Mapped[str] = mapped_column(Text, nullable=False)


class WorkflowCancellation(Base):
    """Durable product stop intent, retained until reconciled and later pruned."""

    __tablename__ = "workflow_cancellations"
    workflow_id: Mapped[str] = mapped_column(Text, primary_key=True)
    session_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, index=True)
    applied_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True, index=True
    )


class PendingMemoryCleanup(Base):
    """Transactional outbox for purging official PostgresMemoryStore namespaces."""

    __tablename__ = "pending_memory_cleanups"
    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    scope: Mapped[str] = mapped_column(Text, nullable=False)
    target_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint("scope IN ('user', 'channel')", name="check_pending_memory_cleanup_scope"),
        UniqueConstraint("scope", "target_id", name="uq_pending_memory_cleanup_target"),
    )


class AgentTask(Base):
    __tablename__ = "agent_tasks"
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE"), primary_key=True
    )
    authority_message_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("messages.id", ondelete="CASCADE"), nullable=False
    )
    parent_session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sessions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    workflow_id: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    root_workflow_id: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="running")
    background: Mapped[bool] = mapped_column(Boolean, nullable=False)
    model_revision: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_output: Mapped[str | None] = mapped_column(Text, nullable=True)


class AgentRequest(Base):
    """Idempotent request reservations enforce one budget across a durable tree."""

    __tablename__ = "agent_requests"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    root_workflow_id: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False
    )


class AgentContext(Base):
    """The SDK's effective history, separate from the immutable product transcript."""

    __tablename__ = "agent_contexts"
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sessions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    tool_profile: Mapped[str] = mapped_column(Text, nullable=False)
    messages: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    through_message_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)


class ToolOverflow(Base):
    __tablename__ = "tool_overflow"
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sessions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    handle: Mapped[str] = mapped_column(Text, primary_key=True)
    data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    email: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    timezone: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'UTC'"))
    is_admin: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("FALSE"))
    email_verified_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "char_length(timezone) BETWEEN 1 AND 64",
            name="check_user_timezone_length",
        ),
    )

    @property
    def email_verified(self) -> bool:
        return self.email_verified_at is not None


class AuthEmailToken(Base):
    """One-shot hashed token for email verification or password reset."""

    __tablename__ = "auth_email_tokens"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    purpose: Mapped[str] = mapped_column(Text, nullable=False)
    token_hash: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "purpose IN ('verify_email', 'reset_password')",
            name="check_auth_email_token_purpose",
        ),
        Index(
            "ix_auth_email_tokens_user_purpose",
            "user_id",
            "purpose",
            text("created_at DESC"),
        ),
    )


class DiscordConfig(Base):
    __tablename__ = "discord_configs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, server_default=text("1"))
    bot_token: Mapped[str] = mapped_column(Text, nullable=False)
    application_id: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    bot_user_id: Mapped[str] = mapped_column(Text, nullable=False)
    bot_display_name: Mapped[str | None] = mapped_column(Text)
    bot_avatar_url: Mapped[str | None] = mapped_column(Text)
    oauth_client_id: Mapped[str | None] = mapped_column(Text)
    oauth_client_secret: Mapped[str | None] = mapped_column(Text)
    binding_generation: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint("id = 1", name="check_discord_config_singleton"),
        CheckConstraint("revision >= 1", name="check_discord_config_revision"),
    )


class TelegramConfig(Base):
    __tablename__ = "telegram_configs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, server_default=text("1"))
    bot_token: Mapped[str] = mapped_column(Text, nullable=False)
    bot_user_id: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    bot_username: Mapped[str | None] = mapped_column(Text)
    bot_display_name: Mapped[str | None] = mapped_column(Text)
    bot_avatar_url: Mapped[str | None] = mapped_column(Text)
    binding_generation: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint("id = 1", name="check_telegram_config_singleton"),
        CheckConstraint("revision >= 1", name="check_telegram_config_revision"),
    )


class SlackConfig(Base):
    __tablename__ = "slack_configs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, server_default=text("1"))
    bot_token: Mapped[str] = mapped_column(Text, nullable=False)
    app_token: Mapped[str] = mapped_column(Text, nullable=False)
    team_id: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    bot_user_id: Mapped[str] = mapped_column(Text, nullable=False)
    bot_display_name: Mapped[str | None] = mapped_column(Text)
    bot_avatar_url: Mapped[str | None] = mapped_column(Text)
    oauth_client_id: Mapped[str | None] = mapped_column(Text)
    oauth_client_secret: Mapped[str | None] = mapped_column(Text)
    binding_generation: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint("id = 1", name="check_slack_config_singleton"),
        CheckConstraint("revision >= 1", name="check_slack_config_revision"),
    )


class WeComConfig(Base):
    __tablename__ = "wecom_configs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, server_default=text("1"))
    bot_id: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    secret: Mapped[str] = mapped_column(Text, nullable=False)
    bot_display_name: Mapped[str | None] = mapped_column(Text)
    binding_generation: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint("id = 1", name="check_wecom_config_singleton"),
        CheckConstraint("revision >= 1", name="check_wecom_config_revision"),
    )


class UserWeChatConnection(Base):
    __tablename__ = "user_wechat_connections"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    ilink_bot_id: Mapped[str] = mapped_column(Text, nullable=False)
    ilink_user_id: Mapped[str] = mapped_column(Text, nullable=False)
    bot_token: Mapped[str] = mapped_column(Text, nullable=False)
    base_url: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'https://ilinkai.weixin.qq.com'")
    )
    get_updates_buf: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("''")
    )
    last_context_token: Mapped[str | None] = mapped_column(Text)
    binding_generation: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'connected'")
    )
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('connected','expired','disconnected')",
            name="check_user_wechat_status",
        ),
    )


class Session(Base):
    __tablename__ = "sessions"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    scope: Mapped[str] = mapped_column(
        Text, nullable=False, default="personal", server_default=text("'personal'")
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    channel_binding_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("channel_bindings.id", ondelete="SET NULL"),
        nullable=True,
    )
    parent_session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sessions.id", ondelete="CASCADE"),
        index=True,
    )
    session_key: Mapped[str] = mapped_column(Text, nullable=False)
    channel: Mapped[str] = mapped_column(Text, nullable=False)
    chat_id: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'New chat'"))
    permission_mode: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'request_review'")
    )
    session_approved_prefixes: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    last_inbound_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    last_read_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    cancel_requested: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("FALSE")
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint("scope IN ('personal', 'channel')", name="check_session_scope"),
        CheckConstraint(
            "(scope = 'personal' AND user_id IS NOT NULL) "
            "OR (scope = 'channel' AND user_id IS NULL)",
            name="check_session_scope_owner",
        ),
        CheckConstraint(
            "permission_mode IN ('read_only', 'request_review', 'turbo')",
            name="check_session_permission_mode",
        ),
        CheckConstraint(
            "jsonb_typeof(session_approved_prefixes) = 'array'",
            name="check_session_approved_prefixes_array",
        ),
    )


class SessionUserSetting(Base):
    __tablename__ = "session_user_settings"

    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sessions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    allow_personal_resources: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("FALSE")
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )


class SessionReadState(Base):
    """Per-user inbox read cursor for a session.

    Channel sessions are shared by many users, so one global ``sessions.last_read_at``
    cannot represent every member's inbox state. Personal sessions keep writing the
    legacy cursor as well, and unread is derived from the greatest of both cursors.
    """

    __tablename__ = "session_read_states"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sessions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    last_read_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)

    __table_args__ = (Index("ix_session_read_states_session_id", "session_id"),)


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False
    )
    message_kind: Mapped[str] = mapped_column(Text, nullable=False)
    content: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    attachment_refs: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    delivery_refs: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    sender_id: Mapped[str | None] = mapped_column(Text)
    invoker_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    sender_display_name: Mapped[str | None] = mapped_column(Text)
    sender_classification: Mapped[str | None] = mapped_column(Text)
    ingress_tool_profile: Mapped[str | None] = mapped_column(Text)
    source_message_id: Mapped[str | None] = mapped_column(Text)
    channel_binding_generation: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    channel_context: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    llm_fingerprint: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "message_kind IN ('human','assistant','tool_result','synthetic_tool_result','synthetic_assistant_error')",
            name="check_message_kind",
        ),
        CheckConstraint(
            "sender_classification IS NULL "
            "OR sender_classification IN ('owner','allowed_non_owner','internal')",
            name="check_message_sender_classification",
        ),
        CheckConstraint(
            "ingress_tool_profile IS NULL OR ingress_tool_profile IN ('owner_full','message_only')",
            name="check_message_ingress_tool_profile",
        ),
        CheckConstraint(
            "message_kind <> 'human' "
            "OR (sender_id IS NOT NULL AND sender_classification IS NOT NULL "
            "AND ingress_tool_profile IS NOT NULL)",
            name="check_human_message_authority_present",
        ),
        CheckConstraint(
            "message_kind = 'human' "
            "OR (sender_id IS NULL AND sender_display_name IS NULL "
            "AND sender_classification IS NULL AND ingress_tool_profile IS NULL "
            "AND source_message_id IS NULL AND channel_binding_generation IS NULL "
            "AND channel_context = '[]'::jsonb)",
            name="check_nonhuman_message_authority_absent",
        ),
        CheckConstraint(
            "sender_classification IS NULL "
            "OR (sender_classification = 'owner' "
            "AND ingress_tool_profile = 'owner_full') "
            "OR (sender_classification = 'allowed_non_owner' "
            "AND ingress_tool_profile = 'message_only') "
            "OR sender_classification = 'internal'",
            name="check_message_authority_profile",
        ),
        CheckConstraint(
            "jsonb_typeof(channel_context) = 'array'",
            name="check_message_channel_context_array",
        ),
    )


class DreamRun(Base):
    __tablename__ = "dream_runs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    channel_binding_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("channel_bindings.id", ondelete="CASCADE"), nullable=True
    )
    status: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    before: Mapped[str | None] = mapped_column(Text)
    after: Mapped[str | None] = mapped_column(Text)
    before_version: Mapped[str | None] = mapped_column(Text)
    after_version: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    restored_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))

    __table_args__ = (
        CheckConstraint(
            "(user_id IS NOT NULL) <> (channel_binding_id IS NOT NULL)",
            name="check_dream_run_target",
        ),
        CheckConstraint(
            "status IN ('pending','skipped','unchanged','updated','failed','restoring','restored')",
            name="check_dream_run_status",
        ),
        Index("idx_dream_runs_user_started", "user_id", "started_at"),
        Index("idx_dream_runs_channel_started", "channel_binding_id", "started_at"),
        Index(
            "idx_dream_runs_one_pending",
            "user_id",
            unique=True,
            postgresql_where=text("user_id IS NOT NULL AND status IN ('pending','restoring')"),
        ),
        Index(
            "idx_dream_runs_channel_one_pending",
            "channel_binding_id",
            unique=True,
            postgresql_where=text(
                "channel_binding_id IS NOT NULL AND status IN ('pending','restoring')"
            ),
        ),
    )


class DreamProgress(Base):
    __tablename__ = "dream_progress"

    message_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("messages.id", ondelete="CASCADE"),
        primary_key=True,
    )
    next_offset: Mapped[int] = mapped_column(Integer, nullable=False)
    complete: Mapped[bool] = mapped_column(Boolean, nullable=False)

    __table_args__ = (CheckConstraint("next_offset >= 0", name="check_dream_progress_offset"),)


class PendingMessage(Base):
    __tablename__ = "pending_messages"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    session_key: Mapped[str] = mapped_column(Text, nullable=False)
    content: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    attachment_refs: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    sender_id: Mapped[str] = mapped_column(Text, nullable=False)
    sender_display_name: Mapped[str | None] = mapped_column(Text)
    sender_classification: Mapped[str] = mapped_column(Text, nullable=False)
    ingress_tool_profile: Mapped[str] = mapped_column(Text, nullable=False)
    source_message_id: Mapped[str | None] = mapped_column(Text)
    channel_binding_generation: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    channel_context: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    effort: Mapped[str | None] = mapped_column(Text)
    received_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "effort IS NULL OR effort IN ('off','low','medium','high','xhigh','max')",
            name="check_pending_message_effort",
        ),
        CheckConstraint(
            "sender_classification IN ('owner','allowed_non_owner','internal')",
            name="check_pending_sender_classification",
        ),
        CheckConstraint(
            "ingress_tool_profile IN ('owner_full','message_only')",
            name="check_pending_ingress_tool_profile",
        ),
        CheckConstraint(
            "(sender_classification IN ('owner','internal') "
            "AND ingress_tool_profile = 'owner_full') "
            "OR (sender_classification = 'allowed_non_owner' "
            "AND ingress_tool_profile = 'message_only')",
            name="check_pending_authority_profile",
        ),
        CheckConstraint(
            "jsonb_typeof(channel_context) = 'array'",
            name="check_pending_channel_context_array",
        ),
    )


class TurnRun(Base):
    __tablename__ = "turn_runs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False
    )
    invoker_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    runner_instance_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    tool_profile: Mapped[str] = mapped_column(Text, nullable=False)
    effort: Mapped[str | None] = mapped_column(Text)
    workflow_id: Mapped[str | None] = mapped_column(Text, index=True)
    model_revision: Mapped[str | None] = mapped_column(Text, nullable=True)
    input_message_ids: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    failed_delivery_targets: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    started_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))

    __table_args__ = (
        CheckConstraint(
            "status IN ('running','completed','failed','abandoned','cancelled')",
            name="check_turn_run_status",
        ),
        CheckConstraint(
            "tool_profile IN ('owner_full','message_only')",
            name="check_turn_run_tool_profile",
        ),
        CheckConstraint(
            "jsonb_typeof(input_message_ids) = 'array'",
            name="check_turn_run_input_message_ids_array",
        ),
        CheckConstraint(
            "jsonb_typeof(failed_delivery_targets) = 'array'",
            name="check_turn_run_failed_delivery_targets_array",
        ),
    )


class ChannelMessageReceipt(Base):
    __tablename__ = "channel_message_receipts"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sessions.id", ondelete="SET NULL")
    )
    channel: Mapped[str] = mapped_column(Text, nullable=False)
    binding_generation: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    chat_id: Mapped[str] = mapped_column(Text, nullable=False)
    source_message_id: Mapped[str] = mapped_column(Text, nullable=False)
    disposition: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "channel",
            "binding_generation",
            "chat_id",
            "source_message_id",
            name="uq_channel_receipt_source",
        ),
        CheckConstraint(
            "channel IN ('discord','telegram','slack','wecom','wechat')",
            name="check_channel_receipt_channel",
        ),
        CheckConstraint(
            "disposition IN ("
            "'context','context_omitted','trigger','attachment_rejected','unlinked_rejected'"
            ")",
            name="check_channel_receipt_disposition",
        ),
    )


class ChannelDelivery(Base):
    __tablename__ = "channel_deliveries"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE")
    )
    turn_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("turn_runs.id", ondelete="SET NULL")
    )
    assistant_message_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("messages.id", ondelete="SET NULL")
    )
    tool_use_id: Mapped[str | None] = mapped_column(Text)
    delivery_key: Mapped[str] = mapped_column(Text, nullable=False)
    origin: Mapped[str] = mapped_column(Text, nullable=False)
    channel: Mapped[str] = mapped_column(Text, nullable=False)
    chat_id: Mapped[str] = mapped_column(Text, nullable=False)
    binding_generation: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    total_actions: Mapped[int] = mapped_column(Integer, nullable=False)
    visible_sent_actions: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    last_error_code: Mapped[str | None] = mapped_column(Text)
    last_error_message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))

    __table_args__ = (
        UniqueConstraint("channel", "delivery_key", name="uq_channel_delivery_key"),
        CheckConstraint(
            "origin IN ('final','message_tool','policy_notice')",
            name="check_channel_delivery_origin",
        ),
        CheckConstraint(
            "channel IN ('discord','telegram','slack','wecom','wechat')",
            name="check_channel_delivery_channel",
        ),
        CheckConstraint(
            "status IN ('prepared','attempting','sent','partial','failed','unknown')",
            name="check_channel_delivery_status",
        ),
        CheckConstraint(
            "total_actions >= 0 AND total_actions <= 32",
            name="check_channel_delivery_total_actions",
        ),
        CheckConstraint(
            "visible_sent_actions >= 0 AND visible_sent_actions <= total_actions",
            name="check_channel_delivery_visible_actions",
        ),
    )


class ChannelDeliveryAction(Base):
    __tablename__ = "channel_delivery_actions"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    delivery_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("channel_deliveries.id", ondelete="CASCADE"),
        nullable=False,
    )
    action_index: Mapped[int] = mapped_column(Integer, nullable=False)
    action_kind: Mapped[str] = mapped_column(Text, nullable=False)
    visible: Mapped[bool] = mapped_column(Boolean, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    platform_message_id: Mapped[str | None] = mapped_column(Text)
    last_error_code: Mapped[str | None] = mapped_column(Text)
    last_error_message: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))

    __table_args__ = (
        UniqueConstraint(
            "delivery_id",
            "action_index",
            name="uq_channel_delivery_action_index",
        ),
        CheckConstraint(
            "action_index >= 0 AND action_index < 32",
            name="check_channel_delivery_action_index",
        ),
        CheckConstraint(
            "action_kind IN ('text_message','file_upload','file_message')",
            name="check_channel_delivery_action_kind",
        ),
        CheckConstraint(
            "status IN ('prepared','attempting','sent','failed','unknown','skipped')",
            name="check_channel_delivery_action_status",
        ),
    )


class Device(Base):
    __tablename__ = "devices"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    token_hash: Mapped[bytes] = mapped_column(LargeBinary(32), nullable=False, unique=True)
    token_hint: Mapped[str] = mapped_column(Text, nullable=False)
    workspace_path: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'~/openoctopus/workspace'")
    )
    restrict_to_workspace: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("TRUE")
    )
    allow_exec: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("TRUE")
    )
    allow_file_write: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("TRUE")
    )
    allow_web_fetch: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("TRUE")
    )
    ssrf_denylist: Mapped[list[Any]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text(f"'{DEFAULT_SSRF_DENYLIST_JSON}'::jsonb"),
    )
    shell_timeout_max: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("600")
    )
    env_allowlist: Mapped[list[Any]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text(
            '\'["PATH","HOME","LANG","TERM","SystemRoot","ComSpec","PATHEXT","TEMP","TMP","USERPROFILE"]\'::jsonb'
        ),
    )
    mcp_servers: Mapped[list[Any]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'[]'::jsonb"),
    )
    mcp_connection_options: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    mcp_secrets: Mapped[bytes | None] = mapped_column(LargeBinary)
    mcp_catalog: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text(
            '\'{"version": 1, "digest": "d5f4bb30627f342c5625dfe6a6d7a282874bd8121b32dbdd2004756e4b1ad8cf", "servers": []}\'::jsonb'
        ),
    )
    config_revision: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        server_default=text("1"),
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "char_length(name) <= 64 AND name ~ '^[a-z0-9]+(-[a-z0-9]+)*$' AND name <> 'server'",
            name="check_device_name",
        ),
        CheckConstraint(
            "octet_length(token_hash) = 32",
            name="check_device_token_hash_length",
        ),
        CheckConstraint(
            "shell_timeout_max >= 0 AND shell_timeout_max <= 86400",
            name="check_device_shell_timeout_max",
        ),
        CheckConstraint(
            "config_revision >= 1",
            name="check_device_config_revision",
        ),
    )


class DevicePairingCode(Base):
    __tablename__ = "device_pairing_codes"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    device_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("devices.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    code_hash: Mapped[bytes] = mapped_column(LargeBinary(32), nullable=False, unique=True)
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    expires_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "octet_length(code_hash) = 32",
            name="check_device_pairing_code_hash_length",
        ),
    )


class DeviceGrant(Base):
    __tablename__ = "device_grants"

    device_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("devices.id", ondelete="CASCADE"),
        primary_key=True,
    )
    subject_kind: Mapped[str] = mapped_column(Text, primary_key=True)
    subject_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    role: Mapped[str] = mapped_column(Text, nullable=False)
    granted_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "subject_kind IN ('user', 'channel')",
            name="check_device_grant_subject_kind",
        ),
        CheckConstraint(
            "role IN ('viewer', 'editor')",
            name="check_device_grant_role",
        ),
    )


class Workspace(Base):
    __tablename__ = "workspaces"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    suffix: Mapped[str] = mapped_column(Text, nullable=False)
    quota_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    owner_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )


class WorkspaceGrant(Base):
    __tablename__ = "workspace_grants"

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        primary_key=True,
    )
    subject_kind: Mapped[str] = mapped_column(Text, primary_key=True)
    subject_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    role: Mapped[str] = mapped_column(Text, nullable=False)
    granted_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "subject_kind IN ('user', 'channel')",
            name="check_workspace_grant_subject_kind",
        ),
        CheckConstraint(
            "role IN ('viewer', 'editor')",
            name="check_workspace_grant_role",
        ),
    )


class McpConnectionGrant(Base):
    __tablename__ = "mcp_connection_grants"

    connection_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("mcp_connections.id", ondelete="CASCADE"),
        primary_key=True,
    )
    subject_kind: Mapped[str] = mapped_column(Text, primary_key=True)
    subject_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    granted_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "subject_kind IN ('user', 'channel')",
            name="check_mcp_connection_grant_subject_kind",
        ),
    )


class WorkspaceDeletion(Base):
    __tablename__ = "workspace_deletions"

    kind: Mapped[str] = mapped_column(Text, primary_key=True)
    target_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "kind IN ('personal', 'shared')",
            name="check_workspace_deletion_kind",
        ),
    )


class CronJob(Base):
    __tablename__ = "cron_jobs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    channel_binding_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("channel_bindings.id", ondelete="CASCADE"),
        nullable=True,
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    schedule_kind: Mapped[str] = mapped_column(Text, nullable=False)
    schedule_value: Mapped[str] = mapped_column(Text, nullable=False)
    timezone: Mapped[str | None] = mapped_column(Text)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    last_fired_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    next_fire_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "schedule_kind IN ('every', 'cron', 'at')",
            name="check_cron_schedule_kind",
        ),
        CheckConstraint(
            "(schedule_kind = 'every' AND timezone IS NULL) "
            "OR (schedule_kind IN ('cron', 'at') AND timezone IS NOT NULL)",
            name="check_cron_schedule_timezone",
        ),
    )


class SessionLoadedMcpTool(Base):
    __tablename__ = "session_loaded_mcp_tools"

    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sessions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    invoker_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    tool_name: Mapped[str] = mapped_column(Text, primary_key=True)
    loaded_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )


class SessionLoadedSkill(Base):
    __tablename__ = "session_loaded_skills"

    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sessions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    invoker_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    skill_id: Mapped[str] = mapped_column(Text, primary_key=True)
    loaded_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )


class AgentPlan(Base):
    """Persistent task plan rows consumed by pydantic-ai-harness PostgresPlanStore."""

    __tablename__ = "agent_plans"

    session: Mapped[str] = mapped_column(Text, primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger, nullable=False)
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    active_form: Mapped[str] = mapped_column(Text, nullable=False)
    parent_id: Mapped[str | None] = mapped_column(Text)
    depends_on: Mapped[str] = mapped_column(Text, nullable=False)


class PluginInstallation(Base):
    """Enablement and encrypted credentials for native built-in plugins.

    Remote MCP preset plugins live in ``mcp_connections`` instead; this table
    only stores native capability plugins (``exa``, ``youdotcom``, per-user
    ``browser`` preference) with an org-shared or per-user scope.
    """

    __tablename__ = "plugin_installations"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    plugin_id: Mapped[str] = mapped_column(Text, nullable=False)
    scope: Mapped[str] = mapped_column(Text, nullable=False)
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
        nullable=True,
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    settings: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    encrypted_secret: Mapped[bytes | None] = mapped_column(LargeBinary)
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "plugin_id",
            "scope",
            "owner_user_id",
            name="uq_plugin_installation_scope",
            postgresql_nulls_not_distinct=True,
        ),
        CheckConstraint("scope IN ('org', 'user')", name="check_plugin_installation_scope"),
        CheckConstraint(
            "(scope = 'org' AND owner_user_id IS NULL) OR "
            "(scope = 'user' AND owner_user_id IS NOT NULL)",
            name="check_plugin_installation_owner",
        ),
    )


class UserPlatformIdentity(Base):
    __tablename__ = "user_platform_identities"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    platform: Mapped[str] = mapped_column(Text, nullable=False)
    platform_user_id: Mapped[str] = mapped_column(Text, nullable=False)
    platform_username: Mapped[str | None] = mapped_column(Text)
    dm_chat_id: Mapped[str | None] = mapped_column(Text)
    linked_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "platform",
            "platform_user_id",
            name="uq_user_platform_identity_platform_user",
        ),
        UniqueConstraint(
            "user_id",
            "platform",
            name="uq_user_platform_identity_user_platform",
        ),
        CheckConstraint(
            "platform IN ('discord','telegram','slack','wecom')",
            name="check_user_platform_identity_platform",
        ),
    )


class PlatformLinkToken(Base):
    __tablename__ = "platform_link_tokens"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    token_hash: Mapped[bytes] = mapped_column(LargeBinary(32), nullable=False, unique=True)
    platform: Mapped[str] = mapped_column(Text, nullable=False)
    platform_user_id: Mapped[str] = mapped_column(Text, nullable=False)
    platform_username: Mapped[str | None] = mapped_column(Text)
    dm_chat_id: Mapped[str | None] = mapped_column(Text)
    source_chat_id: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    consumed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "platform IN ('discord','telegram','slack','wecom')",
            name="check_platform_link_token_platform",
        ),
        CheckConstraint(
            "octet_length(token_hash) = 32",
            name="check_platform_link_token_hash_length",
        ),
    )


class PlatformOAuthState(Base):
    __tablename__ = "platform_oauth_states"

    state_hash: Mapped[bytes] = mapped_column(LargeBinary(32), primary_key=True)
    platform: Mapped[str] = mapped_column(Text, nullable=False)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    code_verifier: Mapped[str] = mapped_column(Text, nullable=False)
    redirect_path: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'/account'")
    )
    expires_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "platform IN ('discord','telegram','slack','wecom')",
            name="check_platform_oauth_state_platform",
        ),
        CheckConstraint(
            "octet_length(state_hash) = 32",
            name="check_platform_oauth_state_hash_length",
        ),
    )


class ChannelBinding(Base):
    __tablename__ = "channel_bindings"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    platform: Mapped[str] = mapped_column(Text, nullable=False)
    chat_id: Mapped[str] = mapped_column(Text, nullable=False)
    display_name: Mapped[str | None] = mapped_column(Text)
    default_workspace_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="SET NULL"), nullable=True
    )
    group_mode: Mapped[str] = mapped_column(
        Text, nullable=False, default="mention", server_default=text("'mention'")
    )
    group_reply_guidance: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint("platform", "chat_id", name="uq_channel_binding_platform_chat"),
        CheckConstraint(
            "platform IN ('discord','telegram','slack','wecom')",
            name="check_channel_binding_platform",
        ),
        CheckConstraint(
            "group_mode IN ('mention','all','ai_decides')",
            name="check_channel_binding_group_mode",
        ),
    )


class ChannelMembership(Base):
    __tablename__ = "channel_memberships"

    channel_binding_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("channel_bindings.id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    source: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'observed'")
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "source IN ('observed','manual')",
            name="check_channel_membership_source",
        ),
    )


Index("idx_sessions_user_id", Session.user_id)
Index("idx_sessions_channel_binding_id", Session.channel_binding_id)
Index(
    "idx_sessions_personal_user_session_key",
    Session.user_id,
    Session.session_key,
    unique=True,
    postgresql_where=text("user_id IS NOT NULL"),
)
Index(
    "idx_sessions_channel_session_key",
    Session.session_key,
    unique=True,
    postgresql_where=text("user_id IS NULL"),
)
Index("idx_messages_session_created", Message.session_id, Message.created_at)
Index("idx_messages_invoker_user_id", Message.invoker_user_id)
Index(
    "idx_pending_messages_session_received",
    PendingMessage.session_id,
    PendingMessage.received_at,
    PendingMessage.id,
)
Index(
    "idx_pending_messages_session_key_received",
    PendingMessage.session_key,
    PendingMessage.received_at,
    PendingMessage.id,
)
Index(
    "idx_turn_runs_one_running_per_session",
    TurnRun.session_id,
    unique=True,
    postgresql_where=text("status = 'running'"),
)
Index(
    "idx_turn_runs_session_started",
    TurnRun.session_id,
    TurnRun.started_at.desc(),
    TurnRun.id.desc(),
)
Index("idx_channel_deliveries_status", ChannelDelivery.status)
Index("idx_devices_user_id", Device.user_id)
Index("uq_devices_user_name", Device.user_id, Device.name, unique=True)
Index(
    "idx_device_grants_subject",
    DeviceGrant.subject_kind,
    DeviceGrant.subject_id,
)
Index(
    "idx_workspace_grants_subject",
    WorkspaceGrant.subject_kind,
    WorkspaceGrant.subject_id,
)
Index(
    "idx_mcp_connection_grants_subject",
    McpConnectionGrant.subject_kind,
    McpConnectionGrant.subject_id,
)
Index("idx_cron_jobs_user_id", CronJob.user_id)
Index("idx_cron_jobs_channel_binding_id", CronJob.channel_binding_id)
Index(
    "idx_cron_jobs_next_fire",
    CronJob.next_fire_at,
    CronJob.id,
)
Index("idx_user_platform_identities_user", UserPlatformIdentity.user_id)
Index(
    "idx_platform_link_tokens_lookup",
    PlatformLinkToken.platform,
    PlatformLinkToken.platform_user_id,
    PlatformLinkToken.created_at,
)
Index("idx_channel_memberships_user", ChannelMembership.user_id)


class LlmUsageEvent(Base):
    __tablename__ = "llm_usage_events"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sessions.id", ondelete="SET NULL"),
        nullable=True,
    )
    workflow_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    reasoning_effort: Mapped[str | None] = mapped_column(Text, nullable=True)
    input_tokens: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    output_tokens: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    cache_read_tokens: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    cache_write_tokens: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    total_tokens: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    duration_ms: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    tool_call_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    tool_names: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "source IN ('chat', 'delegate', 'cron', 'heartbeat', 'dream')",
            name="check_llm_usage_source",
        ),
        CheckConstraint("input_tokens >= 0", name="check_llm_usage_input_tokens"),
        CheckConstraint("output_tokens >= 0", name="check_llm_usage_output_tokens"),
        CheckConstraint("cache_read_tokens >= 0", name="check_llm_usage_cache_read_tokens"),
        CheckConstraint("cache_write_tokens >= 0", name="check_llm_usage_cache_write_tokens"),
        CheckConstraint("total_tokens >= 0", name="check_llm_usage_total_tokens"),
        CheckConstraint("duration_ms >= 0", name="check_llm_usage_duration_ms"),
        CheckConstraint("tool_call_count >= 0", name="check_llm_usage_tool_call_count"),
        Index("ix_llm_usage_events_user_created", "user_id", "created_at"),
        Index("ix_llm_usage_events_created", "created_at"),
    )


class UserApiToken(Base):
    """Personal Access Token (PAT) for CLI and automation API clients.

    The raw ``ovo_pat_...`` value is shown exactly once at creation time; the
    database only retains a SHA-256 hash plus the first 12 characters for
    display, so a leaked database never exposes a usable credential.
    """

    __tablename__ = "user_api_tokens"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    token_prefix: Mapped[str] = mapped_column(Text, nullable=False)
    token_hash: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    scopes: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "char_length(name) BETWEEN 1 AND 80",
            name="check_user_api_token_name_length",
        ),
        CheckConstraint(
            "jsonb_typeof(scopes) = 'array' AND jsonb_array_length(scopes) >= 1",
            name="check_user_api_token_scopes_array",
        ),
    )


class AgentSelfAuditLog(Base):
    """Audit trail for ``@ovo`` agent and ``ovo`` CLI self-management actions.

    Every self-management write (and every hard denial) lands here so the user
    can always retrace what their assistant did on their behalf. Summaries must
    never contain credentials or raw token material.
    """

    __tablename__ = "agent_self_audit_logs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sessions.id", ondelete="SET NULL")
    )
    actor_kind: Mapped[str] = mapped_column(Text, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    target_type: Mapped[str] = mapped_column(Text, nullable=False)
    target_id: Mapped[str | None] = mapped_column(Text)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now(), index=True
    )

    __table_args__ = (
        CheckConstraint(
            "actor_kind IN ('agent', 'cli', 'api')",
            name="check_agent_self_audit_actor_kind",
        ),
        CheckConstraint(
            "status IN ('ok', 'denied', 'failed')",
            name="check_agent_self_audit_status",
        ),
    )


class TurnInteraction(Base):
    """Durable human-in-the-loop interaction: tool approvals and AskUser questions.

    Rows persist in PostgreSQL so a Server restart never loses a pending
    decision; ``payload`` carries the adjudication details (device, command,
    cwd, prefix suggestion) or the AskUser questions and options, and
    ``response`` carries the person's decision once resolved.
    """

    __tablename__ = "turn_interactions"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    turn_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("turn_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'pending'"))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    response: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    expires_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    resolved_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))

    __table_args__ = (
        CheckConstraint(
            "kind IN ('tool_approval', 'ask_user')",
            name="check_turn_interaction_kind",
        ),
        CheckConstraint(
            "status IN ('pending', 'resolved', 'expired', 'cancelled')",
            name="check_turn_interaction_status",
        ),
        Index(
            "uq_turn_interaction_pending_tool_use",
            "turn_id",
            text("(payload ->> 'tool_use_id')"),
            unique=True,
            postgresql_where=text("status = 'pending' AND payload ? 'tool_use_id'"),
        ),
    )
