"""Conversation persistence: the ``messages`` table (Phase 1).

Every message a session produces is persisted here — user turns, assistant
turns, tool results and approval request/decision records — so any replica can
serve history, unread counts and approval state from PostgreSQL alone (zero
in-process state).
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ovo_server.models.core import Base, _uuid4


class MessageRole(enum.StrEnum):
    """Author class of a message."""

    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"
    SYSTEM = "system"


class MessageKind(enum.StrEnum):
    """Semantic kind — drives unread counting and UI rendering."""

    MESSAGE = "message"
    APPROVAL_REQUEST = "approval_request"
    APPROVAL_DECISION = "approval_decision"
    SYSTEM = "system"


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False
    )
    team_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE"), nullable=False
    )
    # NULL author for assistant/tool/system turns.
    author_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    role: Mapped[MessageRole] = mapped_column(
        Enum(
            MessageRole,
            name="message_role",
            values_callable=lambda roles: [role.value for role in roles],
        ),
        nullable=False,
    )
    kind: Mapped[MessageKind] = mapped_column(
        Enum(
            MessageKind,
            name="message_kind",
            values_callable=lambda kinds: [kind.value for kind in kinds],
        ),
        nullable=False,
        default=MessageKind.MESSAGE,
    )
    content: Mapped[str] = mapped_column(Text, nullable=False)
    tool_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    tool_call_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    thread_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    checkpoint_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    detail: Mapped[dict[str, object] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_messages_session_created", "session_id", "created_at"),
        Index("ix_messages_team_id", "team_id"),
        Index("ix_messages_author_id", "author_id"),
    )


class SessionPendingMessage(Base):
    """DB-backed queue for messages sent while an agent turn is running (Wave 5B)."""

    __tablename__ = "session_pending_messages"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False
    )
    team_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    # Optional paired Message row created at enqueue time (deleted on withdraw).
    message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("messages.id", ondelete="SET NULL"), nullable=True
    )
    content: Mapped[str] = mapped_column(Text, nullable=False)
    attachments: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    connection_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    model_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    variant: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # queued | dispatched | cancelled
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    # 0 = normal pending; 1 = interrupt/steer requested.
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_session_pending_session_status", "session_id", "status", "created_at"),
        Index("ix_session_pending_team_id", "team_id"),
    )


class SessionTurnLease(Base):
    """Cross-replica turn lease table (zero pooled connections held during LLM runs)."""

    __tablename__ = "session_turn_leases"

    lock_name: Mapped[str] = mapped_column(String(128), primary_key=True)
    holder_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
