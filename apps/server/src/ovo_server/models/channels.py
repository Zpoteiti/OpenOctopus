"""IM channel connections, identities and session bindings (Phase 2).

The channel layer is fully stateless: every inbound webhook is verified by the
adapter (pure function), normalized to a ``ChannelInboundEvent``, and routed
through ``ChannelIngressService`` — all durable state lives in PostgreSQL
(bindings, identities, messages) and NATS (events). Any replica can serve any
channel.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from ovo_server.models.core import Base, TimestampMixin, _uuid4


class ChannelKind(enum.StrEnum):
    """The five supported IM platforms."""

    DISCORD = "discord"
    TELEGRAM = "telegram"
    SLACK = "slack"
    WECOM = "wecom"
    WECHAT = "wechat"


class GroupPolicy(enum.StrEnum):
    """Group-chat gating: who gets an answer."""

    MENTION = "mention"  # only when the bot is explicitly mentioned
    ALL = "all"  # every group message gets an answer
    AI_DECIDES = "ai_decides"  # the model replies or emits [NO_REPLY]


class ChannelConnection(Base, TimestampMixin):
    """One IM integration for a team.

    ``credentials`` holds the AES-256-GCM encrypted JSON blob with the
    provider secrets (bot token, signing secret, encoding key...); plaintext
    never appears in responses, logs or audit details.
    """

    __tablename__ = "channel_connections"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE"), nullable=False
    )
    # The user who connected the integration (informational owner).
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    credentials: Mapped[str] = mapped_column(Text, nullable=False)
    group_policy: Mapped[str] = mapped_column(String(16), nullable=False, default="mention")
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true"), default=True
    )
    last_inbound_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (Index("ix_channel_connections_team_id", "team_id"),)


class ChannelIdentity(Base):
    """A platform user (or group) observed on a connection.

    ``ovo_user_id`` links a platform speaker to an OpenOctopus user once
    identified — this link drives per-speaker Personal Remote MCP isolation
    in group chats (speaker A never sees speaker B's personal servers).
    """

    __tablename__ = "channel_identities"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    connection_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("channel_connections.id", ondelete="CASCADE"), nullable=False
    )
    external_id: Mapped[str] = mapped_column(String(255), nullable=False)
    display_name: Mapped[str] = mapped_column(String(255), nullable=False)
    is_group: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )
    ovo_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    invite_dm_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        Index(
            "uq_channel_identities_connection_external",
            "connection_id",
            "external_id",
            unique=True,
        ),
    )


class ChannelBindToken(Base):
    """Short-lived single-use token sent to an unlinked group speaker via DM."""

    __tablename__ = "channel_bind_tokens"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    identity_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("channel_identities.id", ondelete="CASCADE"), nullable=False
    )
    team_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE"), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("uq_channel_bind_tokens_hash", "token_hash", unique=True),
        Index("ix_channel_bind_tokens_identity_id", "identity_id"),
    )


class ChannelSessionBinding(Base):
    """Platform chat -> OpenOctopus session mapping.

    Group chats bind one shared session (team-visible conversation); DMs bind
    1:1. The binding is the durable routing table every replica reads.
    """

    __tablename__ = "channel_session_bindings"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    connection_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("channel_connections.id", ondelete="CASCADE"), nullable=False
    )
    external_chat_id: Mapped[str] = mapped_column(String(255), nullable=False)
    session_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False
    )
    is_group: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index(
            "uq_channel_session_bindings_connection_chat",
            "connection_id",
            "external_chat_id",
            unique=True,
        ),
    )
