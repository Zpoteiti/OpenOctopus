import asyncio
from datetime import UTC, datetime
from typing import Literal, cast
from uuid import UUID

from sqlalchemy import and_, exists, func, not_, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from openctopus_server.async_utils import await_future_cancellation_safe
from openctopus_server.chat.no_reply import NO_REPLY_CONTENT
from openctopus_server.chat.runner import ChatRuntime, DetachedSession
from openctopus_server.db.advisory import lock_uuid_identity
from openctopus_server.db.models import (
    AgentTask,
    ChannelMembership,
    Message,
    PendingMessage,
    Session,
    SessionReadState,
    SessionUserSetting,
    TurnRun,
    User,
)
from openctopus_server.dto.session import (
    DelegateSessionResponse,
    SessionPatchRequest,
    SessionResponse,
    SessionSettingsResponse,
)
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import ChatError


async def get_session_allow_personal_resources(
    db: AsyncSession,
    *,
    session_id: UUID,
    user_id: UUID,
    session_scope: str | None = None,
) -> bool:
    scope = session_scope
    if scope is None:
        scope = await db.scalar(select(Session.scope).where(Session.id == session_id))
    if scope != "channel":
        return True
    allowed = await db.scalar(
        select(SessionUserSetting.allow_personal_resources).where(
            SessionUserSetting.session_id == session_id,
            SessionUserSetting.user_id == user_id,
        )
    )
    return bool(allowed)


async def set_session_allow_personal_resources(
    db: AsyncSession,
    *,
    session: Session,
    user_id: UUID,
    allow: bool,
) -> bool:
    if session.scope != "channel":
        raise ChatError(
            ErrorCode.SESSION_INVALID_REQUEST,
            "Personal resource setting only applies to channel sessions",
        )
    now = datetime.now(UTC)
    stmt = (
        insert(SessionUserSetting)
        .values(
            session_id=session.id,
            user_id=user_id,
            allow_personal_resources=allow,
            updated_at=now,
        )
        .on_conflict_do_update(
            index_elements=[
                SessionUserSetting.session_id,
                SessionUserSetting.user_id,
            ],
            set_={
                "allow_personal_resources": allow,
                "updated_at": now,
            },
        )
    )
    await db.execute(stmt)
    await db.commit()
    return allow


async def can_view_session(
    db: AsyncSession,
    *,
    session: Session,
    user: User,
) -> bool:
    if await _can_view_session_direct(db, session=session, user=user):
        return True
    if session.parent_session_id is not None:
        parent = await db.get(Session, session.parent_session_id)
        if parent is not None:
            return await _can_view_session_direct(db, session=parent, user=user)
    return False


async def _can_view_session_direct(
    db: AsyncSession,
    *,
    session: Session,
    user: User,
) -> bool:
    if session.scope == "personal":
        return session.user_id == user.id
    if user.is_admin:
        return True
    if session.channel_binding_id is not None:
        membership = await db.get(
            ChannelMembership,
            (session.channel_binding_id, user.id),
        )
        if membership is not None:
            return True
    has_message = await db.scalar(
        select(Message.id)
        .where(
            Message.session_id == session.id,
            Message.invoker_user_id == user.id,
        )
        .limit(1)
    )
    if has_message is not None:
        return True
    has_pending = await db.scalar(
        select(PendingMessage.id)
        .where(
            PendingMessage.session_id == session.id,
            PendingMessage.user_id == user.id,
        )
        .limit(1)
    )
    return has_pending is not None


def can_manage_session(*, session: Session, user: User) -> bool:
    if session.scope == "personal":
        return session.user_id == user.id
    return bool(user.is_admin)


async def update_session_settings(
    db: AsyncSession,
    *,
    user: User,
    session_id: UUID,
    allow_personal_resources: bool,
) -> SessionSettingsResponse:
    session = await db.get(Session, session_id)
    if session is None or not await can_view_session(db, session=session, user=user):
        raise ChatError(ErrorCode.NOT_FOUND, "Session not found")
    allowed = await set_session_allow_personal_resources(
        db,
        session=session,
        user_id=user.id,
        allow=allow_personal_resources,
    )
    return SessionSettingsResponse(
        session_id=session.id,
        allow_personal_resources=allowed,
    )


async def list_owned(
    db: AsyncSession,
    *,
    user_id: UUID,
    limit: int,
    offset: int,
    is_admin: bool = False,
    include_delegates: bool = False,
) -> list[SessionResponse]:
    unread = _unread_expression(user_id)
    if is_admin:
        visibility: ColumnElement[bool] = or_(
            Session.user_id == user_id,
            Session.scope == "channel",
        )
    else:
        member_channel_ids = select(ChannelMembership.channel_binding_id).where(
            ChannelMembership.user_id == user_id
        )
        invoked_message = exists(
            select(Message.id).where(
                Message.session_id == Session.id,
                Message.invoker_user_id == user_id,
            )
        )
        invoked_pending = exists(
            select(PendingMessage.id).where(
                PendingMessage.session_id == Session.id,
                PendingMessage.user_id == user_id,
            )
        )
        visibility = or_(
            Session.user_id == user_id,
            and_(
                Session.scope == "channel",
                or_(
                    Session.channel_binding_id.in_(member_channel_ids),
                    invoked_message,
                    invoked_pending,
                ),
            ),
        )
    stmt = select(Session, unread.label("unread")).where(visibility)
    if not include_delegates:
        stmt = stmt.where(Session.parent_session_id.is_(None))
    rows = (
        await db.execute(
            stmt
            .order_by(
                Session.last_inbound_at.desc().nulls_last(),
                Session.created_at.desc(),
                Session.id.desc(),
            )
            .limit(limit)
            .offset(offset)
        )
    ).all()
    channel_session_ids = [
        session.id for session, _ in rows if session.scope == "channel"
    ]
    allow_map: dict[UUID, bool] = {}
    if channel_session_ids:
        setting_rows = (
            await db.execute(
                select(
                    SessionUserSetting.session_id,
                    SessionUserSetting.allow_personal_resources,
                ).where(
                    SessionUserSetting.user_id == user_id,
                    SessionUserSetting.session_id.in_(channel_session_ids),
                )
            )
        ).all()
        allow_map = {sid: bool(allowed) for sid, allowed in setting_rows}
    return [
        _response(
            session,
            unread=bool(is_unread),
            can_manage=(
                session.user_id == user_id
                if session.scope == "personal"
                else is_admin
            ),
            allow_personal_resources=(
                True
                if session.scope == "personal"
                else allow_map.get(session.id, False)
            ),
        )
        for session, is_unread in rows
    ]


async def get_viewable(
    db: AsyncSession,
    *,
    user: User,
    session_id: UUID,
) -> SessionResponse:
    session = await db.get(Session, session_id)
    if session is None or not await can_view_session(db, session=session, user=user):
        raise ChatError(ErrorCode.NOT_FOUND, "Session not found")
    is_unread = bool(
        await db.scalar(
            select(_unread_expression(user.id)).where(Session.id == session_id)
        )
    )
    allow_personal = await get_session_allow_personal_resources(
        db,
        session_id=session.id,
        user_id=user.id,
        session_scope=session.scope,
    )
    return _response(
        session,
        unread=is_unread,
        can_manage=can_manage_session(session=session, user=user),
        allow_personal_resources=allow_personal,
    )


async def list_delegates(
    db: AsyncSession,
    *,
    user: User,
    parent_session_id: UUID,
) -> list[DelegateSessionResponse]:
    parent = await db.get(Session, parent_session_id)
    if parent is None or not await can_view_session(db, session=parent, user=user):
        raise ChatError(ErrorCode.NOT_FOUND, "Session not found")
    rows = (
        await db.execute(
            select(Session, AgentTask)
            .join(AgentTask, AgentTask.session_id == Session.id)
            .where(Session.parent_session_id == parent_session_id)
            .order_by(Session.created_at.desc(), Session.id.desc())
        )
    ).all()
    return [
        DelegateSessionResponse(
            session_id=child.id,
            parent_session_id=task.parent_session_id,
            title=child.title,
            status=cast(
                Literal["running", "completed", "failed", "cancelled"],
                task.status,
            ),
            background=task.background,
            created_at=child.created_at,
            last_inbound_at=child.last_inbound_at,
        )
        for child, task in rows
    ]


async def patch_owned(
    db: AsyncSession,
    *,
    user: User,
    session_id: UUID,
    patch: SessionPatchRequest,
) -> SessionResponse:
    try:
        await lock_uuid_identity(db, session_id)
        session = await db.scalar(
            select(Session).where(Session.id == session_id).with_for_update()
        )
        if session is None:
            raise ChatError(ErrorCode.NOT_FOUND, "Session not found")
        can_manage = can_manage_session(session=session, user=user)

        if patch.title is not None:
            if not can_manage:
                raise ChatError(ErrorCode.NOT_FOUND, "Session not found")
            session.title = patch.title

        if patch.permission_mode is not None:
            if not can_manage:
                raise ChatError(ErrorCode.NOT_FOUND, "Session not found")
            session.permission_mode = patch.permission_mode

        if patch.read_through_message_id is not None:
            # Read state is per user: any viewer (including a non-admin channel
            # member) may advance their own cursor without gaining rename rights.
            if not await can_view_session(db, session=session, user=user):
                raise ChatError(ErrorCode.NOT_FOUND, "Session not found")
            message_created_at = await db.scalar(
                select(Message.created_at).where(
                    Message.id == patch.read_through_message_id,
                    Message.session_id == session_id,
                )
            )
            if message_created_at is None:
                raise ChatError(
                    ErrorCode.SESSION_INVALID_REQUEST,
                    "Read marker message is invalid",
                )
            await _mark_session_read(
                db,
                user_id=user.id,
                session=session,
                message_created_at=message_created_at,
            )

        await db.flush()
        is_unread = bool(
            await db.scalar(
                select(_unread_expression(user.id)).where(Session.id == session_id)
            )
        )
        allow_personal = await get_session_allow_personal_resources(
            db,
            session_id=session.id,
            user_id=user.id,
            session_scope=session.scope,
        )
        response = _response(
            session,
            unread=is_unread,
            can_manage=can_manage,
            allow_personal_resources=allow_personal,
        )
        await db.commit()
        return response
    except BaseException:
        await db.rollback()
        raise


async def _mark_session_read(
    db: AsyncSession,
    *,
    user_id: UUID,
    session: Session,
    message_created_at: datetime,
) -> None:
    statement = insert(SessionReadState).values(
        user_id=user_id,
        session_id=session.id,
        last_read_at=message_created_at,
    )
    statement = statement.on_conflict_do_update(
        index_elements=[SessionReadState.user_id, SessionReadState.session_id],
        set_={
            "last_read_at": func.greatest(
                SessionReadState.last_read_at, statement.excluded.last_read_at
            )
        },
    )
    await db.execute(statement)
    # Personal sessions keep the legacy single-column cursor in sync for
    # pre-existing queries; shared channel cursors are strictly per user.
    if session.scope == "personal" and (
        session.last_read_at is None or message_created_at > session.last_read_at
    ):
        session.last_read_at = message_created_at


async def delete_owned(
    db: AsyncSession,
    *,
    user_id: UUID,
    session_id: UUID,
    runtime: ChatRuntime,
    is_admin: bool = False,
) -> None:
    transition = asyncio.create_task(
        _delete_owned_transition(
            db,
            user_id=user_id,
            session_id=session_id,
            runtime=runtime,
            is_admin=is_admin,
        )
    )
    await await_future_cancellation_safe(transition)


async def _delete_owned_transition(
    db: AsyncSession,
    *,
    user_id: UUID,
    session_id: UUID,
    runtime: ChatRuntime,
    is_admin: bool = False,
) -> None:
    async with runtime.session_operation(session_id):
        detached: DetachedSession | None = None
        try:
            await lock_uuid_identity(db, session_id)
            session = await _owned_session_for_update(
                db,
                user_id=user_id,
                session_id=session_id,
                is_admin=is_admin,
            )
            from openctopus_server.chat.cancellation import record_session_cancellation
            await record_session_cancellation(db, session_id)
            detached = await runtime.detach_session(session_id)
            await db.delete(session)
            await db.commit()
            runtime.finalize_detached_session(detached, deleted=True)
        except BaseException:
            try:
                try:
                    await db.rollback()
                finally:
                    if detached is not None:
                        recovery = asyncio.create_task(
                            _abandon_interrupted_turns(
                                runtime.engine,
                                session_id=session_id,
                            )
                        )
                        await await_future_cancellation_safe(recovery)
                        if runtime.durable.started:
                            await runtime.durable.apply_cancellations(session_id)
            finally:
                if detached is not None:
                    runtime.finalize_detached_session(detached, deleted=False)
            raise
        if runtime.durable.started:
            await runtime.durable.apply_cancellations(session_id)
        await runtime.forget_mcp_session(user_id=user_id, session_id=session_id)


async def _abandon_interrupted_turns(
    engine: AsyncEngine,
    *,
    session_id: UUID,
) -> None:
    async with AsyncSession(engine, expire_on_commit=False) as db:
        from openctopus_server.chat.cancellation import record_session_cancellation
        await record_session_cancellation(db, session_id)
        now = datetime.now(UTC)
        await db.execute(
            update(TurnRun)
            .where(
                TurnRun.session_id == session_id,
                TurnRun.status == "running",
            )
            .values(status="abandoned", finished_at=now)
        )
        await db.execute(
            update(Session)
            .where(Session.id == session_id)
            .values(cancel_requested=False)
        )
        await db.commit()


async def _owned_session_for_update(
    db: AsyncSession,
    *,
    user_id: UUID,
    session_id: UUID,
    is_admin: bool = False,
) -> Session:
    if is_admin:
        stmt = (
            select(Session)
            .where(
                Session.id == session_id,
                or_(Session.user_id == user_id, Session.scope == "channel"),
            )
            .with_for_update()
        )
    else:
        stmt = (
            select(Session)
            .where(Session.id == session_id, Session.user_id == user_id)
            .with_for_update()
        )
    session = await db.scalar(stmt)
    if session is None:
        raise ChatError(ErrorCode.NOT_FOUND, "Session not found")
    return session


def _unread_expression(user_id: UUID) -> ColumnElement[bool]:
    per_user_read_at = (
        select(SessionReadState.last_read_at)
        .where(
            SessionReadState.session_id == Session.id,
            SessionReadState.user_id == user_id,
        )
        .scalar_subquery()
    )
    # PostgreSQL GREATEST ignores NULL arguments: a missing per-user cursor falls
    # back to the legacy session cursor, and both NULL means "never read".
    effective_read_at = func.greatest(per_user_read_at, Session.last_read_at)
    return exists(
        select(Message.id).where(
            Message.session_id == Session.id,
            or_(
                effective_read_at.is_(None),
                Message.created_at > effective_read_at,
            ),
            not_(
                and_(
                    Message.message_kind == "assistant",
                    Message.content == NO_REPLY_CONTENT,
                )
            ),
        )
    )


def _response(
    session: Session,
    *,
    unread: bool,
    can_manage: bool = True,
    allow_personal_resources: bool = True,
) -> SessionResponse:
    return SessionResponse(
        id=session.id,
        scope=cast(Literal["personal", "channel"], session.scope),
        user_id=session.user_id,
        channel_binding_id=session.channel_binding_id,
        parent_session_id=session.parent_session_id,
        session_key=session.session_key,
        channel=session.channel,
        chat_id=session.chat_id,
        title=session.title,
        permission_mode=cast(
            Literal["read_only", "request_review", "turbo"],
            session.permission_mode or "request_review",
        ),
        session_approved_prefixes=[
            list(entry)
            for entry in (session.session_approved_prefixes or [])
            if isinstance(entry, list)
        ],
        last_inbound_at=session.last_inbound_at,
        unread=unread,
        cancel_requested=session.cancel_requested,
        can_manage=can_manage,
        allow_personal_resources=allow_personal_resources,
        created_at=session.created_at,
    )
