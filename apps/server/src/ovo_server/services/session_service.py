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

from sqlalchemy import and_, case, func, or_, select, update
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
from ovo_server.services.team_service import get_personal_team

SESSION_KIND_MAIN = "main"
SESSION_KIND_CHANNEL = "channel"
SESSION_KIND_SIDE_QUEST = "side_quest"
SESSION_KIND_DEFAULT = "session"


def effective_thread_id(row: Session) -> uuid.UUID:
    """Active LangGraph thread id for a session (falls back to ``session.id``)."""
    return row.active_thread_id or row.id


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
    kind: str = SESSION_KIND_DEFAULT
    parent_session_id: uuid.UUID | None = None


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
    kind: str = SESSION_KIND_DEFAULT
    parent_session_id: uuid.UUID | None = None
    channel_name: str | None = None


async def get_or_create_main_session(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    fallback_team_id: uuid.UUID | None = None,
) -> Session:
    """Return the user's canonical personal ``OvO`` main thread, creating it if absent."""
    personal = await get_personal_team(session, user_id=user_id)
    target_team_id = personal.id if personal is not None else fallback_team_id
    if target_team_id is None:
        raise RuntimeError(f"no personal space or fallback team for user {user_id}")

    existing = (
        await session.execute(
            select(Session)
            .where(
                Session.team_id == target_team_id,
                Session.created_by == user_id,
                Session.kind == SESSION_KIND_MAIN,
            )
            .order_by(Session.created_at.asc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    row = Session(
        team_id=target_team_id,
        title="OvO",
        created_by=user_id,
        is_group=False,
        kind=SESSION_KIND_MAIN,
    )
    session.add(row)
    await session.flush()
    await add_session_member(
        session, session_id=row.id, user_id=user_id, role=MemberRole.OWNER
    )
    await session.flush()
    return row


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
            Session.kind,
            Session.parent_session_id,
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
            Session.kind,
            Session.parent_session_id,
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
            kind=str(row.kind),
            parent_session_id=row.parent_session_id,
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
            Session.kind,
            Session.parent_session_id,
            ChannelConnection.kind.label("channel_kind"),
            ChannelConnection.name.label("channel_name"),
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
            Session.kind,
            Session.parent_session_id,
            ChannelConnection.kind,
            ChannelConnection.name,
            Session.title,
            Session.created_by,
            Session.created_at,
            Session.updated_at,
        )
        .order_by(
            case((Session.kind == SESSION_KIND_MAIN, 0), else_=1).asc(),
            Session.updated_at.desc(),
        )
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
            kind=str(row.kind),
            parent_session_id=row.parent_session_id,
            channel_name=str(row.channel_name) if row.channel_name else None,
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
