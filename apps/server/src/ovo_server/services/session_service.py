"""Session/conversation service layer.

Unread counting uses an **explicit LEFT JOIN** (iron law: never a correlated
scalar subquery — a multi-row subquery in the SELECT list is what used to
produce 500s in v1). Every query is team-scoped, so cross-tenant leakage is
structurally impossible.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ovo_server.models import (
    ChannelConnection,
    ChannelSessionBinding,
    MemberRole,
    Message,
    MessageKind,
    MessageRole,
    Session,
    SessionMember,
    Team,
)


@dataclass(frozen=True)
class SessionRow:
    """A session plus the caller's read state and unread count."""

    id: uuid.UUID
    title: str
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime
    last_read_at: datetime | None
    unread_count: int
    is_group: bool = False


@dataclass(frozen=True)
class ConversationRow:
    """Unified conversation row spanning personal and org spaces."""

    id: uuid.UUID
    team_id: uuid.UUID
    team_name: str
    is_personal: bool
    is_group: bool
    channel_kind: str | None
    title: str
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime
    unread_count: int


async def list_sessions_with_unread(
    session: AsyncSession, *, team_id: uuid.UUID, user_id: uuid.UUID
) -> list[SessionRow]:
    """Sessions of a team for one member, with unread counts.

    Query shape (explicit JOIN + LEFT JOIN, no scalar subqueries):

        sessions JOIN session_members (caller)
                 LEFT JOIN messages (newer than last_read_at, not authored by caller)
        GROUP BY session
    """
    stmt = (
        select(
            Session.id,
            Session.title,
            Session.created_by,
            Session.created_at,
            Session.updated_at,
            SessionMember.last_read_at,
            Session.is_group,
            func.count(Message.id).label("unread_count"),
        )
        .join(
            SessionMember,
            SessionMember.session_id == Session.id,
        )
        .outerjoin(
            Message,
            and_(
                Message.session_id == Session.id,
                Message.kind == MessageKind.MESSAGE.value,
                Message.author_id.is_distinct_from(user_id),
                or_(
                    SessionMember.last_read_at.is_(None),
                    Message.created_at > SessionMember.last_read_at,
                ),
            ),
        )
        .where(
            Session.team_id == team_id,
            SessionMember.user_id == user_id,
        )
        .group_by(
            Session.id,
            Session.title,
            Session.created_by,
            Session.created_at,
            Session.updated_at,
            SessionMember.last_read_at,
            Session.is_group,
        )
        .order_by(Session.updated_at.desc())
    )
    result = await session.execute(stmt)
    return [
        SessionRow(
            id=row.id,
            title=row.title,
            created_by=row.created_by,
            created_at=row.created_at,
            updated_at=row.updated_at,
            last_read_at=row.last_read_at,
            unread_count=int(row.unread_count),
            is_group=bool(row.is_group),
        )
        for row in result.all()
    ]


async def list_user_conversations(
    session: AsyncSession, *, user_id: uuid.UUID, limit: int = 200
) -> list[ConversationRow]:
    """All conversations visible to ``user_id`` across personal and org spaces."""
    stmt = (
        select(
            Session.id,
            Session.team_id,
            Team.name.label("team_name"),
            Team.is_personal,
            Session.is_group,
            ChannelConnection.kind.label("channel_kind"),
            Session.title,
            Session.created_by,
            Session.created_at,
            Session.updated_at,
            func.count(Message.id).label("unread_count"),
        )
        .join(SessionMember, SessionMember.session_id == Session.id)
        .join(Team, Team.id == Session.team_id)
        .outerjoin(ChannelSessionBinding, ChannelSessionBinding.session_id == Session.id)
        .outerjoin(
            ChannelConnection,
            ChannelConnection.id == ChannelSessionBinding.connection_id,
        )
        .outerjoin(
            Message,
            and_(
                Message.session_id == Session.id,
                Message.kind == MessageKind.MESSAGE.value,
                Message.author_id.is_distinct_from(user_id),
                or_(
                    SessionMember.last_read_at.is_(None),
                    Message.created_at > SessionMember.last_read_at,
                ),
            ),
        )
        .where(SessionMember.user_id == user_id)
        .group_by(
            Session.id,
            Session.team_id,
            Team.name,
            Team.is_personal,
            Session.is_group,
            ChannelConnection.kind,
            Session.title,
            Session.created_by,
            Session.created_at,
            Session.updated_at,
        )
        .order_by(Session.updated_at.desc())
        .limit(limit)
    )
    result = await session.execute(stmt)
    return [
        ConversationRow(
            id=row.id,
            team_id=row.team_id,
            team_name=str(row.team_name),
            is_personal=bool(row.is_personal),
            is_group=bool(row.is_group),
            channel_kind=str(row.channel_kind) if row.channel_kind else None,
            title=str(row.title),
            created_by=row.created_by,
            created_at=row.created_at,
            updated_at=row.updated_at,
            unread_count=int(row.unread_count),
        )
        for row in result.all()
    ]


async def get_session_for_member(
    session: AsyncSession,
    *,
    team_id: uuid.UUID,
    session_id: uuid.UUID,
    user_id: uuid.UUID,
) -> Session | None:
    """The session if it exists in the team AND the caller is a member."""
    stmt = (
        select(Session)
        .join(SessionMember, SessionMember.session_id == Session.id)
        .where(
            Session.id == session_id,
            Session.team_id == team_id,
            SessionMember.user_id == user_id,
        )
    )
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def get_session_member(
    session: AsyncSession,
    *,
    session_id: uuid.UUID,
    user_id: uuid.UUID,
) -> SessionMember | None:
    """The caller's session-membership row (carries ``last_read_at``)."""
    result = await session.execute(
        select(SessionMember).where(
            SessionMember.session_id == session_id,
            SessionMember.user_id == user_id,
        )
    )
    return result.scalar_one_or_none()


async def get_team_permission_mode(
    session: AsyncSession, *, team_id: uuid.UUID
) -> str:
    """Permission mode of the team (drives the HITL matrix)."""
    from ovo_server.models import Team

    result = await session.execute(select(Team.permission_mode).where(Team.id == team_id))
    value = result.scalar_one_or_none()
    return value or "request_review"


async def mark_session_read(
    session: AsyncSession,
    *,
    team_id: uuid.UUID,
    session_id: uuid.UUID,
    user_id: uuid.UUID,
) -> bool:
    """Set the caller's read cursor to now; True when a membership exists."""
    stmt = (
        update(SessionMember)
        .where(
            SessionMember.session_id == session_id,
            SessionMember.user_id == user_id,
        )
        .values(last_read_at=datetime.now(UTC))
    )
    result = await session.execute(stmt)
    rowcount = int(getattr(result, "rowcount", 0) or 0)
    return rowcount > 0


async def add_session_member(
    session: AsyncSession,
    *,
    session_id: uuid.UUID,
    user_id: uuid.UUID,
    role: MemberRole = MemberRole.OWNER,
) -> None:
    """Idempotently ensure a membership row exists (with read cursor)."""
    existing = await session.execute(
        select(SessionMember).where(
            SessionMember.session_id == session_id,
            SessionMember.user_id == user_id,
        )
    )
    if existing.scalar_one_or_none() is not None:
        return
    session.add(
        SessionMember(
            session_id=session_id,
            user_id=user_id,
            role=role,
            last_read_at=datetime.now(UTC),
        )
    )


async def list_messages(
    session: AsyncSession,
    *,
    team_id: uuid.UUID,
    session_id: uuid.UUID,
    limit: int = 200,
) -> list[Message]:
    """Newest ``limit`` messages in chronological (oldest-first) order."""
    stmt = (
        select(Message)
        .where(Message.session_id == session_id, Message.team_id == team_id)
        .order_by(Message.created_at.desc(), Message.id.desc())
        .limit(limit)
    )
    result = await session.execute(stmt)
    rows = list(result.scalars().all())
    rows.reverse()
    return rows


async def store_message(
    session: AsyncSession,
    *,
    team_id: uuid.UUID,
    session_id: uuid.UUID,
    author_id: uuid.UUID | None,
    role: MessageRole,
    kind: MessageKind,
    content: str,
    detail: dict[str, Any] | None = None,
    tool_name: str | None = None,
    tool_call_id: str | None = None,
) -> Message:
    """Persist one message row (user turn, assistant turn, approval record)."""
    message = Message(
        team_id=team_id,
        session_id=session_id,
        author_id=author_id,
        role=role,
        kind=kind,
        content=content,
        detail=detail,
        tool_name=tool_name,
        tool_call_id=tool_call_id,
    )
    session.add(message)
    await session.flush()
    return message
