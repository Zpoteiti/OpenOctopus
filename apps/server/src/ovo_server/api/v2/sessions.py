"""Session, message, approval and SSE endpoints (Phase 1 conversation API).

Design notes:

- Sessions are strictly team-scoped; unknown team/session -> 404, non-member
  -> 403.
- Unread counts come from an explicit LEFT JOIN in ``session_service``.
- Posting a message persists the user turn, publishes ``message.created`` to
  NATS and spawns a background agent turn; every durable fact lands in
  PostgreSQL (checkpointer + messages), so any replica can serve or resume.
- ``GET .../events`` streams the NATS subject as SSE (zero polling); a client
  connected to replica B receives events produced by replica A.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from nats.aio.msg import Msg
from sqlalchemy import select

from ovo_server.agent.runtime import AgentRuntime, RunRequest, extract_message_text
from ovo_server.api.deps import Ctx, require_team_member
from ovo_server.api.schemas import (
    ApprovalOut,
    ApprovalResolveRequest,
    CompactSessionOut,
    ContextUsageOut,
    ConversationOut,
    InterruptOut,
    MessageCreateRequest,
    MessageOut,
    PendingMessageOut,
    SessionBatchDeleteOut,
    SessionBatchDeleteRequest,
    SessionCreateRequest,
    SessionDetailOut,
    SessionOut,
    SessionUpdateRequest,
    WithdrawPendingOut,
)
from ovo_server.core.nats import team_session_events_subject
from ovo_server.core.observability import langfuse_callback, trace_root
from ovo_server.models import (
    ChannelSessionBinding,
    LlmUsageLedger,
    MemberRole,
    Message,
    MessageKind,
    MessageRole,
    ModelConnection,
    Session,
    SessionTurnLease,
    Team,
    TeamRole,
    User,
)
from ovo_server.services import pending_queue, session_service
from ovo_server.services.audit import record_audit
from ovo_server.services.model_catalog import get_model_catalog
from ovo_server.services.model_resolver import (
    MODEL_SOURCE_TRIAL,
    ModelAccessDeniedError,
    NoModelConfiguredError,
    ResolvedModelConfig,
    TrialExhaustedError,
    record_llm_usage,
    record_trial_usage,
    resolve_model_config,
)
from ovo_server.services.team_service import get_membership

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/teams", tags=["sessions"])
conversations_router = APIRouter(tags=["conversations"])

MemberGate = Annotated[None, Depends(require_team_member(None))]

# GC anchor for fire-and-forget turn tasks. The anchor is in-process, but the
# durable state is not: checkpointer + messages live in PostgreSQL, so any
# replica can serve history or resume an interrupted run.
_pending_tasks: set[asyncio.Task[None]] = set()

_SSE_KEEPALIVE_SECONDS = 15.0
_DEFAULT_SESSION_TITLES = frozenset({"", "new session", "新会话"})


def _sanitize_generated_title(raw: str) -> str:
    cleaned = raw.splitlines()[0].strip() if raw.strip() else ""
    cleaned = cleaned.strip(" \"'`“”‘’#*《》").strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if len(cleaned) > 60:
        cleaned = cleaned[:60].rstrip()
    return cleaned


async def _maybe_generate_session_title(
    *,
    ctx: Ctx,
    team_id: uuid.UUID,
    session_id: uuid.UUID,
    resolved: ResolvedModelConfig,
    user_text: str,
    assistant_text: str,
) -> None:
    """Best-effort LLM session title generator; never raises or holds DB across I/O."""
    from langchain_core.messages import HumanMessage, SystemMessage

    from ovo_server.agent.model_router import build_chat_model

    try:
        async with ctx.database.session() as db:
            row = await db.get(Session, session_id)
            if row is None or row.title.strip().lower() not in _DEFAULT_SESSION_TITLES:
                return
            binding = (
                await db.execute(
                    select(ChannelSessionBinding).where(
                        ChannelSessionBinding.session_id == session_id
                    )
                )
            ).scalars().first()
            if binding is not None:
                return

        title_cfg = dataclasses.replace(resolved, variant=None)
        title_model = build_chat_model(title_cfg)
        prompt = f"User: {user_text[:400]}\nAssistant: {assistant_text[:400]}"
        resp = await asyncio.wait_for(
            title_model.ainvoke(
                [
                    SystemMessage(
                        content=(
                            "Generate a concise conversation title (max 8 words in English "
                            "or 14 characters in Chinese, matching the user's language). "
                            "Output ONLY the title with no quotes, markdown, or trailing "
                            "punctuation."
                        )
                    ),
                    HumanMessage(content=prompt),
                ]
            ),
            timeout=15.0,
        )
        title = _sanitize_generated_title(extract_message_text(resp))
        if not title:
            return

        updated = False
        async with ctx.database.session() as db:
            row = await db.get(Session, session_id)
            if row is not None and row.title.strip().lower() in _DEFAULT_SESSION_TITLES:
                row.title = title
                await db.commit()
                updated = True
        if updated:
            await ctx.bus.publish_event(
                team_session_events_subject(str(team_id), str(session_id)),
                {
                    "type": "session.updated",
                    "team_id": str(team_id),
                    "session_id": str(session_id),
                    "title": title,
                },
            )
    except Exception as exc:  # noqa: BLE001 — title gen is strictly best-effort
        logger.debug("auto session title failed: session=%s error=%s", session_id, exc)


def _message_out(message: Message) -> MessageOut:
    return MessageOut(
        id=message.id,
        session_id=message.session_id,
        author_id=message.author_id,
        role=message.role.value,
        kind=message.kind.value,
        content=message.content,
        tool_name=message.tool_name,
        tool_call_id=message.tool_call_id,
        detail=message.detail,
        created_at=message.created_at,
    )


async def _load_team_or_404(ctx: Ctx, team_id: uuid.UUID) -> Team:
    async with ctx.database.session() as db:
        team = await db.get(Team, team_id)
        if team is None:
            raise HTTPException(status_code=404, detail="team not found")
        return team


async def _require_session(ctx: Ctx, team_id: uuid.UUID, session_id: uuid.UUID) -> Team:
    """Load the team after verifying the session exists and caller is a member.

    404 when the team or session is missing / mismatched; 403 when the caller
    is a team member but not a member of this session.
    """
    team = await _load_team_or_404(ctx, team_id)
    async with ctx.database.session() as db:
        membership = await session_service.get_session_for_member(
            db, team_id=team_id, session_id=session_id, user_id=ctx.user.user_id
        )
        if membership is not None:
            return team
        row = await db.get(Session, session_id)
        if row is None or row.team_id != team_id:
            raise HTTPException(status_code=404, detail="session not found")
        raise HTTPException(status_code=403, detail="not a session member")


# -- session CRUD --------------------------------------------------------------------


@router.post(
    "/{team_id}/sessions", response_model=SessionOut, status_code=status.HTTP_201_CREATED
)
async def create_session(
    ctx: Ctx, team_id: uuid.UUID, payload: SessionCreateRequest, _gate: MemberGate
) -> SessionOut:
    """Create a session inside the team; the creator becomes its owner."""
    await _load_team_or_404(ctx, team_id)

    async with ctx.database.session() as db:
        row = Session(
            title=payload.title,
            created_by=ctx.user.user_id,
            team_id=team_id,
            is_group=payload.is_group,
        )
        db.add(row)
        await db.flush()

        await session_service.add_session_member(
            db, session_id=row.id, user_id=ctx.user.user_id, role=MemberRole.OWNER
        )
        await record_audit(
            db,
            action="sessions.create",
            resource=f"sessions/{row.id}",
            user_id=ctx.user.user_id,
            team_id=team_id,
            session_id=row.id,
            detail={"title": payload.title, "is_group": payload.is_group},
        )
        await db.commit()
        created_at = row.created_at
        updated_at = row.updated_at
        session_id = row.id

    return SessionOut(
        id=session_id,
        team_id=team_id,
        title=payload.title,
        created_by=ctx.user.user_id,
        created_at=created_at,
        updated_at=updated_at,
        unread_count=0,
        last_read_at=created_at,
        is_group=payload.is_group,
    )


@router.get("/{team_id}/sessions", response_model=list[SessionOut])
async def list_sessions(ctx: Ctx, team_id: uuid.UUID, _gate: MemberGate) -> list[SessionOut]:
    """Team sessions with the caller's unread counts (explicit LEFT JOIN)."""
    await _load_team_or_404(ctx, team_id)
    async with ctx.database.session() as db:
        rows = await session_service.list_sessions_with_unread(
            db, team_id=team_id, user_id=ctx.user.user_id
        )
        await db.commit()

    return [
        SessionOut(
            id=row.id,
            team_id=team_id,
            title=row.title,
            created_by=row.created_by,
            created_at=row.created_at,
            updated_at=row.updated_at,
            unread_count=row.unread_count,
            last_read_at=row.last_read_at,
            is_group=row.is_group,
        )
        for row in rows
    ]


@conversations_router.get("/conversations", response_model=list[ConversationOut])
async def list_all_conversations(ctx: Ctx) -> list[ConversationOut]:
    """Unified conversation list spanning personal space and all joined orgs."""
    async with ctx.database.session() as db:
        rows = await session_service.list_user_conversations(db, user_id=ctx.user.user_id)
        await db.commit()
    return [
        ConversationOut(
            id=r.id,
            team_id=r.team_id,
            team_name=r.team_name,
            is_personal=r.is_personal,
            is_group=r.is_group,
            channel_kind=r.channel_kind,
            title=r.title,
            created_by=r.created_by,
            created_at=r.created_at,
            updated_at=r.updated_at,
            unread_count=r.unread_count,
        )
        for r in rows
    ]


@router.get("/{team_id}/sessions/{session_id}", response_model=SessionDetailOut)
async def get_session(ctx: Ctx, team_id: uuid.UUID, session_id: uuid.UUID) -> SessionDetailOut:
    """Session detail (member-only)."""
    await _require_session(ctx, team_id, session_id)
    async with ctx.database.session() as db:
        row = await db.get(Session, session_id)
        caller = await db.get(User, ctx.user.user_id)
        user_permission_mode = (
            caller.default_permission_mode if caller is not None else None
        ) or "request_review"
        member_row = await session_service.get_session_member(
            db, session_id=session_id, user_id=ctx.user.user_id
        )
        unread = 0
        if member_row is not None:
            rows = await session_service.list_sessions_with_unread(
                db, team_id=team_id, user_id=ctx.user.user_id
            )
            for candidate in rows:
                if candidate.id == session_id:
                    unread = candidate.unread_count
                    break
        lease = await db.get(SessionTurnLease, f"session_turn:{session_id}")
        is_running = False
        if lease is not None:
            exp = lease.expires_at
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=UTC)
            is_running = exp > datetime.now(UTC)
        await db.commit()

        if row is None or member_row is None:  # pragma: no cover — verified above
            raise HTTPException(status_code=404, detail="session not found")

        return SessionDetailOut(
            id=row.id,
            team_id=team_id,
            title=row.title,
            created_by=row.created_by,
            created_at=row.created_at,
            updated_at=row.updated_at,
            unread_count=unread,
            last_read_at=member_row.last_read_at,
            permission_mode=member_row.permission_mode or user_permission_mode,
            session_permission_mode=member_row.permission_mode,
            model_connection_id=member_row.model_connection_id,
            model_name=member_row.model_name,
            model_variant=member_row.model_variant,
            is_running=is_running,
        )


@router.patch("/{team_id}/sessions/{session_id}", response_model=SessionDetailOut)
async def rename_session(
    ctx: Ctx, team_id: uuid.UUID, session_id: uuid.UUID, payload: SessionUpdateRequest
) -> SessionDetailOut:
    """Rename a session (member-only)."""
    await _require_session(ctx, team_id, session_id)
    async with ctx.database.session() as db:
        row = await db.get(Session, session_id)
        if row is None:  # pragma: no cover
            raise HTTPException(status_code=404, detail="session not found")
        row.title = payload.title
        await record_audit(
            db,
            action="sessions.rename",
            resource=f"sessions/{session_id}",
            user_id=ctx.user.user_id,
            team_id=team_id,
            session_id=session_id,
            detail={"title": payload.title},
        )
        await db.commit()

        # Fresh SELECT: the UPDATE's ``onupdate`` column is expired after
        # flush, and lazy refresh in async context would cross the greenlet
        # boundary. Re-reading loads every attribute deterministically.
        fresh = (
            await db.execute(select(Session).where(Session.id == session_id))
        ).scalar_one()
        member_fresh = await session_service.get_session_member(
            db, session_id=session_id, user_id=ctx.user.user_id
        )
        caller = await db.get(User, ctx.user.user_id)
        user_permission_mode = (
            caller.default_permission_mode if caller is not None else None
        ) or "request_review"

        out = SessionDetailOut(
            id=fresh.id,
            team_id=team_id,
            title=fresh.title,
            created_by=fresh.created_by,
            created_at=fresh.created_at,
            updated_at=fresh.updated_at,
            unread_count=0,
            last_read_at=member_fresh.last_read_at if member_fresh else None,
            permission_mode=(
                (member_fresh.permission_mode if member_fresh else None)
                or user_permission_mode
            ),
            session_permission_mode=member_fresh.permission_mode if member_fresh else None,
            model_connection_id=member_fresh.model_connection_id if member_fresh else None,
            model_name=member_fresh.model_name if member_fresh else None,
            model_variant=member_fresh.model_variant if member_fresh else None,
        )

    await ctx.bus.publish_event(
        team_session_events_subject(str(team_id), str(session_id)),
        {
            "type": "session.updated",
            "team_id": str(team_id),
            "session_id": str(session_id),
            "title": out.title,
        },
    )
    return out


def _can_delete_session(
    row: Session,
    *,
    user_id: uuid.UUID,
    team_role: TeamRole,
    is_session_member: bool,
) -> bool:
    """Only session creators may delete; admins/owners may also clean shared org groups."""
    if not is_session_member:
        return False
    if row.created_by == user_id:
        return True
    return bool(row.is_group and team_role in (TeamRole.ADMIN, TeamRole.OWNER))


@router.delete("/{team_id}/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_session(ctx: Ctx, team_id: uuid.UUID, session_id: uuid.UUID) -> None:
    """Delete a session (creator only, or admin/owner for shared group sessions they joined)."""
    await _load_team_or_404(ctx, team_id)
    async with ctx.database.session() as db:
        row = await db.get(Session, session_id)
        if row is None or row.team_id != team_id:
            raise HTTPException(status_code=404, detail="session not found")

        membership = await get_membership(db, team_id=team_id, user_id=ctx.user.user_id)
        if membership is None:
            raise HTTPException(status_code=403, detail="not a team member")
        session_member = await session_service.get_session_member(
            db, session_id=row.id, user_id=ctx.user.user_id
        )
        if not _can_delete_session(
            row,
            user_id=ctx.user.user_id,
            team_role=membership.role,
            is_session_member=session_member is not None,
        ):
            raise HTTPException(
                status_code=403,
                detail="only the session creator or a group-chat admin may delete this session",
            )

        await record_audit(
            db,
            action="sessions.delete",
            resource=f"sessions/{session_id}",
            user_id=ctx.user.user_id,
            team_id=team_id,
            session_id=session_id,
            detail={"title": row.title},
        )
        await db.delete(row)
        await db.commit()


@router.post("/{team_id}/sessions/batch-delete", response_model=SessionBatchDeleteOut)
async def batch_delete_sessions(
    ctx: Ctx, team_id: uuid.UUID, payload: SessionBatchDeleteRequest
) -> SessionBatchDeleteOut:
    """Batch-delete sessions the caller created (or shared group chats for member admins)."""
    await _load_team_or_404(ctx, team_id)
    deleted_ids: list[uuid.UUID] = []
    async with ctx.database.session() as db:
        membership = await get_membership(db, team_id=team_id, user_id=ctx.user.user_id)
        if membership is None:
            raise HTTPException(status_code=403, detail="not a team member")
        unique_ids = list(dict.fromkeys(payload.session_ids))
        for sid in unique_ids:
            row = await db.get(Session, sid)
            if row is None or row.team_id != team_id:
                continue
            session_member = await session_service.get_session_member(
                db, session_id=row.id, user_id=ctx.user.user_id
            )
            if not _can_delete_session(
                row,
                user_id=ctx.user.user_id,
                team_role=membership.role,
                is_session_member=session_member is not None,
            ):
                raise HTTPException(
                    status_code=403,
                    detail="only the session creator or a group-chat admin may delete this session",
                )
            await record_audit(
                db,
                action="sessions.delete",
                resource=f"sessions/{sid}",
                user_id=ctx.user.user_id,
                team_id=team_id,
                session_id=sid,
                detail={"title": row.title, "batch": True},
            )
            await db.delete(row)
            deleted_ids.append(sid)
        await db.commit()
    return SessionBatchDeleteOut(deleted_ids=deleted_ids)


# -- messages -------------------------------------------------------------------------


@router.get("/{team_id}/sessions/{session_id}/messages", response_model=list[MessageOut])
async def list_messages(
    ctx: Ctx, team_id: uuid.UUID, session_id: uuid.UUID
) -> list[MessageOut]:
    """Conversation history (oldest first, capped at 200)."""
    await _require_session(ctx, team_id, session_id)
    async with ctx.database.session() as db:
        messages = await session_service.list_messages(
            db, team_id=team_id, session_id=session_id
        )
        out = [_message_out(m) for m in messages]
        await db.commit()
    return out


#: Conservative default when neither the connection nor the catalog declares a
#: context window (mirrors the ComposerMeter fallback constant).
_DEFAULT_CONTEXT_WINDOW_TOKENS = 128_000


async def _resolve_max_context_tokens(
    ctx: Ctx, *, team_id: uuid.UUID
) -> int:
    """Active model connection ``context_window`` > catalog ``max_input_tokens``
    > 128000 default (v2.1 context meter)."""
    async with ctx.database.session() as db:
        try:
            resolved = await resolve_model_config(
                db, ctx.settings, team_id=team_id, user_id=ctx.user.user_id
            )
        except (ModelAccessDeniedError, NoModelConfiguredError, TrialExhaustedError):
            return _DEFAULT_CONTEXT_WINDOW_TOKENS

        if resolved.connection_id is not None:
            conn = await db.get(ModelConnection, resolved.connection_id)
            if conn is not None and conn.context_window is not None and conn.context_window > 0:
                await db.commit()
                return int(conn.context_window)

        spec = get_model_catalog().lookup_model(resolved.provider, resolved.model_name)
        await db.commit()
        if spec is not None and spec.max_input_tokens:
            return int(spec.max_input_tokens)
    return _DEFAULT_CONTEXT_WINDOW_TOKENS


@router.get(
    "/{team_id}/sessions/{session_id}/context-usage", response_model=ContextUsageOut
)
async def get_context_usage(
    ctx: Ctx, team_id: uuid.UUID, session_id: uuid.UUID, _gate: MemberGate
) -> ContextUsageOut:
    """Context-window usage for the composer meter (member-only).

    ``used_tokens`` comes from the latest usage-ledger row for this session;
    when no LLM call has run yet it falls back to ``len(content) // 4`` over
    the session's messages. ``max_tokens`` prefers the active model
    connection's declared ``context_window``, then the models.dev catalog,
    then a 128000-token default.
    """
    await _require_session(ctx, team_id, session_id)

    async with ctx.database.session() as db:
        latest = (
            await db.execute(
                select(LlmUsageLedger)
                .where(LlmUsageLedger.session_id == session_id)
                .order_by(LlmUsageLedger.created_at.desc(), LlmUsageLedger.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if latest is not None:
            used_tokens = int(latest.input_tokens or 0)
        else:
            messages = await session_service.list_messages(
                db, team_id=team_id, session_id=session_id, limit=1000
            )
            used_tokens = sum(len(m.content) for m in messages) // 4
        await db.commit()

    max_tokens = await _resolve_max_context_tokens(ctx, team_id=team_id)
    percent = round(min(100.0, (used_tokens / max(1, max_tokens)) * 100.0), 1)
    return ContextUsageOut(
        used_tokens=used_tokens,
        max_tokens=max_tokens,
        percent=percent,
        auto_compact_threshold=0.8,
    )


@router.post(
    "/{team_id}/sessions/{session_id}/messages",
    response_model=MessageOut,
    status_code=status.HTTP_201_CREATED,
)
async def post_message(
    ctx: Ctx, team_id: uuid.UUID, session_id: uuid.UUID, payload: MessageCreateRequest
) -> MessageOut:
    """Persist a user turn and spawn the agent turn in the background.

    The response returns the persisted user message; the agent's output and
    any approval request arrive via ``GET .../events`` (SSE) and the messages
    history — never through this response.

    v2.1 rules:
    - A session bound to an IM channel is a READ-ONLY mirror: posting from the
      Web UI is rejected with ``channel_session_read_only`` (reply in the IM).
    - The effective permission mode is ``per-message override > caller's
      default > team policy > "request_review"``.
    """
    await _require_session(ctx, team_id, session_id)

    async with ctx.database.session() as db:
        # v2.1: read-only IM channel mirror guard.
        binding = (
            await db.execute(
                select(ChannelSessionBinding).where(
                    ChannelSessionBinding.session_id == session_id
                )
            )
        ).scalars().first()
        if binding is not None:
            raise HTTPException(
                status_code=403,
                detail={
                    "error": "channel_session_read_only",
                    "message": (
                        "This conversation is a read-only mirror of a third-party "
                        "IM channel. Reply in that channel instead."
                    ),
                },
            )

        # Effective per-turn preferences: explicit payload > session_member > user default.
        caller = await db.get(User, ctx.user.user_id)
        member_row = await session_service.get_session_member(
            db, session_id=session_id, user_id=ctx.user.user_id
        )
        effective_permission_mode = (
            payload.permission_mode
            or (member_row.permission_mode if member_row is not None else None)
            or (caller.default_permission_mode if caller is not None else None)
            or "request_review"
        )
        req_conn_id = (
            payload.connection_id
            or (member_row.model_connection_id if member_row is not None else None)
            or (caller.last_model_connection_id if caller is not None else None)
        )
        req_model_name = (
            payload.model_name
            or (member_row.model_name if member_row is not None else None)
            or (caller.last_model_name if caller is not None else None)
        )
        if payload.connection_id is not None or payload.model_name is not None:
            req_variant = payload.variant
        elif member_row is not None and member_row.model_connection_id is not None:
            req_variant = member_row.model_variant
        else:
            req_variant = caller.last_model_variant if caller is not None else None

        # Resolve the model BEFORE spawning: surface 404/422/429 immediately.
        try:
            resolved = await resolve_model_config(
                db,
                ctx.settings,
                team_id=team_id,
                user_id=ctx.user.user_id,
                connection_id=req_conn_id,
                model_name=req_model_name,
                variant=req_variant,
            )
        except ModelAccessDeniedError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from None
        except NoModelConfiguredError:
            raise HTTPException(
                status_code=422, detail="no model configured for this team"
            ) from None
        except TrialExhaustedError as exc:
            raise HTTPException(
                status_code=429,
                detail={"error": "trial exhausted", "reason": exc.reason},
            ) from None

        # Persist per-(session, user) choices and global last-used model.
        if member_row is not None:
            if payload.permission_mode is not None:
                member_row.permission_mode = payload.permission_mode
            if resolved.connection_id is not None and resolved.model_name:
                member_row.model_connection_id = resolved.connection_id
                member_row.model_name = resolved.model_name
                member_row.model_variant = req_variant
        if caller is not None and resolved.connection_id is not None and resolved.model_name:
            caller.last_model_connection_id = resolved.connection_id
            caller.last_model_name = resolved.model_name
            caller.last_model_variant = req_variant

        message = await session_service.store_message(
            db,
            team_id=team_id,
            session_id=session_id,
            author_id=ctx.user.user_id,
            role=MessageRole.USER,
            kind=MessageKind.MESSAGE,
            content=payload.content,
            detail={"delivery": "queued", "status": "queued"},
        )
        pending = await pending_queue.enqueue_pending(
            db,
            session_id=session_id,
            team_id=team_id,
            user_id=ctx.user.user_id,
            message_id=message.id,
            content=payload.content,
            attachments=payload.attachments,
            connection_id=req_conn_id,
            model_name=req_model_name,
            variant=req_variant,
        )
        message.detail = {
            "delivery": "queued",
            "status": "queued",
            "pending_id": str(pending.id),
        }
        await record_audit(
            db,
            action="messages.create",
            resource=f"sessions/{session_id}/messages/{message.id}",
            user_id=ctx.user.user_id,
            team_id=team_id,
            session_id=session_id,
            detail={
                "model_source": resolved.source,
                "pending_id": str(pending.id),
                "permission_mode": effective_permission_mode,
            },
        )
        message_out = _message_out(message)
        pending_id = pending.id
        await db.commit()

    subject = team_session_events_subject(str(team_id), str(session_id))
    await ctx.bus.publish_event(
        subject,
        {
            "type": "message.created",
            "team_id": str(team_id),
            "session_id": str(session_id),
            "message_id": str(message_out.id),
            "role": "user",
        },
    )
    await ctx.bus.publish_event(
        subject,
        {
            "type": "pending.created",
            "team_id": str(team_id),
            "session_id": str(session_id),
            "pending_id": str(pending_id),
            "message_id": str(message_out.id),
        },
    )

    task = asyncio.create_task(
        _drive_session_queue(
            ctx=ctx,
            team_id=team_id,
            session_id=session_id,
            permission_mode=effective_permission_mode,
        )
    )
    _pending_tasks.add(task)
    task.add_done_callback(_pending_tasks.discard)

    return message_out


# -- pending queue, interrupt/steer & manual compact (Step 5 Wave 5B Items 7 & 15) -----


@router.get(
    "/{team_id}/sessions/{session_id}/pending",
    response_model=list[PendingMessageOut],
)
async def get_pending_messages(
    ctx: Ctx, team_id: uuid.UUID, session_id: uuid.UUID, _gate: MemberGate
) -> list[PendingMessageOut]:
    """List queued messages awaiting dispatch for this session."""
    await _require_session(ctx, team_id, session_id)
    async with ctx.database.session() as db:
        rows = await pending_queue.list_pending(
            db, session_id=session_id, team_id=team_id
        )
        await db.commit()
    return [
        PendingMessageOut(
            id=r.id,
            session_id=r.session_id,
            user_id=r.user_id,
            message_id=r.message_id,
            content=r.content,
            attachments=list(r.attachments or []),
            status=r.status,
            priority=r.priority,
            created_at=r.created_at,
        )
        for r in rows
    ]


@router.delete(
    "/{team_id}/sessions/{session_id}/pending/{pending_id}",
    response_model=WithdrawPendingOut,
)
async def withdraw_pending_message(
    ctx: Ctx,
    team_id: uuid.UUID,
    session_id: uuid.UUID,
    pending_id: uuid.UUID,
    _gate: MemberGate,
) -> WithdrawPendingOut:
    """Atomically withdraw a still-queued message back into the composer (Edit)."""
    await _require_session(ctx, team_id, session_id)
    async with ctx.database.session() as db:
        deleted = await pending_queue.withdraw_pending(
            db,
            pending_id=pending_id,
            session_id=session_id,
            team_id=team_id,
            user_id=ctx.user.user_id,
        )
        if deleted is None:
            raise HTTPException(
                status_code=409,
                detail="pending message already dispatched or not found",
            )
        await db.commit()

    subject = team_session_events_subject(str(team_id), str(session_id))
    await ctx.bus.publish_event(
        subject,
        {
            "type": "pending.withdrawn",
            "team_id": str(team_id),
            "session_id": str(session_id),
            "pending_id": str(deleted.id),
        },
    )
    return WithdrawPendingOut(
        id=deleted.id,
        content=deleted.content,
        attachments=list(deleted.attachments or []),
    )


@router.post(
    "/{team_id}/sessions/{session_id}/pending/{pending_id}/interrupt",
    response_model=InterruptOut,
)
async def interrupt_with_pending(
    ctx: Ctx,
    team_id: uuid.UUID,
    session_id: uuid.UUID,
    pending_id: uuid.UUID,
    _gate: MemberGate,
) -> InterruptOut:
    """Promote a queued message and signal the active turn to yield at a safe boundary."""
    await _require_session(ctx, team_id, session_id)
    async with ctx.database.session() as db:
        updated = await pending_queue.mark_pending_interrupt(
            db,
            pending_id=pending_id,
            session_id=session_id,
            team_id=team_id,
            user_id=ctx.user.user_id,
        )
        if updated is None:
            raise HTTPException(
                status_code=409,
                detail="pending message already dispatched or not found",
            )
        await db.commit()

    ctrl = pending_queue.session_control_subject(
        ctx.settings.nats_prefix, team_id, session_id
    )
    await ctx.bus.publish_event(
        ctrl,
        {
            "type": "run.interrupt",
            "team_id": str(team_id),
            "session_id": str(session_id),
            "pending_id": str(pending_id),
        },
    )
    return InterruptOut(signalled=True, pending_id=pending_id)


@router.post(
    "/{team_id}/sessions/{session_id}/interrupt",
    response_model=InterruptOut,
)
async def interrupt_session_run(
    ctx: Ctx, team_id: uuid.UUID, session_id: uuid.UUID, _gate: MemberGate
) -> InterruptOut:
    """Signal the active turn (on any replica) to yield at the next safe boundary."""
    await _require_session(ctx, team_id, session_id)
    ctrl = pending_queue.session_control_subject(
        ctx.settings.nats_prefix, team_id, session_id
    )
    await ctx.bus.publish_event(
        ctrl,
        {
            "type": "run.interrupt",
            "team_id": str(team_id),
            "session_id": str(session_id),
        },
    )
    return InterruptOut(signalled=True, pending_id=None)


@router.post(
    "/{team_id}/sessions/{session_id}/compact",
    response_model=CompactSessionOut,
)
async def compact_session_endpoint(
    ctx: Ctx, team_id: uuid.UUID, session_id: uuid.UUID, _gate: MemberGate
) -> CompactSessionOut:
    """Manually compact session history via DeepAgents summarization."""
    from ovo_server.agent.model_router import build_chat_model

    await _require_session(ctx, team_id, session_id)
    async with ctx.database.session() as db:
        try:
            resolved = await resolve_model_config(
                db, ctx.settings, team_id=team_id, user_id=ctx.user.user_id
            )
        except ModelAccessDeniedError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from None
        except NoModelConfiguredError:
            raise HTTPException(
                status_code=422, detail="no model configured for this team"
            ) from None
        except TrialExhaustedError as exc:
            raise HTTPException(
                status_code=429,
                detail={"error": "trial exhausted", "reason": exc.reason},
            ) from None
    model = build_chat_model(resolved)
    runtime = AgentRuntime(ctx.database, ctx.bus, ctx.settings)
    request = RunRequest(
        team_id=team_id,
        session_id=session_id,
        user_id=ctx.user.user_id,
        content="",
        permission_mode="request_review",
    )
    result = await runtime.compact_session(request, model=model)
    return CompactSessionOut(
        compacted=bool(result["compacted"]),
        reason=result.get("reason"),
        messages_before=int(result["messages_before"]),
        summary_preview=result.get("summary_preview"),
    )


@router.post(
    "/{team_id}/sessions/{session_id}/read", status_code=status.HTTP_204_NO_CONTENT
)
async def mark_read(ctx: Ctx, team_id: uuid.UUID, session_id: uuid.UUID) -> None:
    """Move the caller's read cursor to now (multi-session sequential reads)."""
    await _require_session(ctx, team_id, session_id)
    async with ctx.database.session() as db:
        updated = await session_service.mark_session_read(
            db, team_id=team_id, session_id=session_id, user_id=ctx.user.user_id
        )
        await db.commit()
    if not updated:  # pragma: no cover — membership verified above
        raise HTTPException(status_code=404, detail="membership not found")


# -- approvals (HITL) ------------------------------------------------------------------


@router.get("/{team_id}/sessions/{session_id}/approvals", response_model=ApprovalOut)
async def get_approvals(
    ctx: Ctx, team_id: uuid.UUID, session_id: uuid.UUID, _gate: MemberGate
) -> ApprovalOut:
    """Pending HITL approvals, read from the PostgreSQL checkpointer."""
    await _require_session(ctx, team_id, session_id)
    runtime = AgentRuntime(ctx.database, ctx.bus, ctx.settings)
    pending = await runtime.get_pending_approval(session_id)

    if pending is None:
        return ApprovalOut(
            session_id=session_id, pending=False, actions=[], allowed_decisions=[]
        )
    return ApprovalOut(
        session_id=session_id,
        pending=True,
        actions=pending["actions"],
        allowed_decisions=pending["allowed_decisions"],
    )


@router.post(
    "/{team_id}/sessions/{session_id}/approvals/resolve", response_model=ApprovalOut
)
async def resolve_approval(
    ctx: Ctx,
    team_id: uuid.UUID,
    session_id: uuid.UUID,
    payload: ApprovalResolveRequest,
    _gate: MemberGate,
) -> ApprovalOut:
    """Approve/reject/respond/edit a pending tool call; resumes on THIS replica.

    The interrupt state lives in PostgreSQL, so resuming here works even when
    the original run was interrupted on a different replica.
    """
    await _require_session(ctx, team_id, session_id)
    runtime = AgentRuntime(ctx.database, ctx.bus, ctx.settings)

    pending = await runtime.get_pending_approval(session_id)
    if pending is None:
        raise HTTPException(status_code=409, detail="no pending approval")

    allowed = pending["allowed_decisions"]
    if payload.decision not in allowed:
        raise HTTPException(
            status_code=422,
            detail=f"decision '{payload.decision}' not allowed (allowed: {allowed})",
        )

    actions = pending["actions"]
    decisions: list[dict[str, object]] = []
    for _action in actions:
        decision: dict[str, object] = {"type": payload.decision}
        if payload.decision in ("reject", "respond") and payload.message:
            decision["message"] = payload.message
        decisions.append(decision)

    # Resolve the status of the most recent pending approval_request message.
    async with ctx.database.session() as db:
        from ovo_server.models import Message

        last_approval_stmt = (
            select(Message)
            .where(
                Message.team_id == team_id,
                Message.session_id == session_id,
                Message.kind == MessageKind.APPROVAL_REQUEST,
            )
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(1)
        )
        last_approval = (await db.execute(last_approval_stmt)).scalar_one_or_none()
        if last_approval is not None:
            last_approval.detail = {
                **(last_approval.detail or {}),
                "status": payload.decision,
                "resolved_by": str(ctx.user.user_id),
            }
        await record_audit(
            db,
            action="approvals.resolve",
            resource=f"sessions/{session_id}/approvals",
            user_id=ctx.user.user_id,
            team_id=team_id,
            session_id=session_id,
            detail={
                "decision": payload.decision,
                "actions": [a.get("name") for a in actions],
            },
        )
        caller = await db.get(User, ctx.user.user_id)
        member_row = await session_service.get_session_member(
            db, session_id=session_id, user_id=ctx.user.user_id
        )
        effective_permission_mode = (
            (member_row.permission_mode if member_row is not None else None)
            or (caller.default_permission_mode if caller is not None else None)
            or "request_review"
        )
        saved_conn_id = (
            (member_row.model_connection_id if member_row is not None else None)
            or (caller.last_model_connection_id if caller is not None else None)
        )
        saved_model_name = (
            (member_row.model_name if member_row is not None else None)
            or (caller.last_model_name if caller is not None else None)
        )
        saved_variant = (
            member_row.model_variant
            if member_row is not None and member_row.model_connection_id is not None
            else (caller.last_model_variant if caller is not None else None)
        )
        await db.commit()

    subject = team_session_events_subject(str(team_id), str(session_id))
    await ctx.bus.publish_event(
        subject,
        {
            "type": "approval.resolved",
            "team_id": str(team_id),
            "session_id": str(session_id),
            "decisions": [payload.decision],
        },
    )
    await ctx.bus.publish_event(
        subject,
        {
            "type": "run.started",
            "team_id": str(team_id),
            "session_id": str(session_id),
        },
    )

    task = asyncio.create_task(
        _resume_turn(
            ctx=ctx,
            team_id=team_id,
            session_id=session_id,
            permission_mode=effective_permission_mode,
            decisions=decisions,
            resolved_actions=actions,
            decision_type=payload.decision,
            connection_id=saved_conn_id,
            model_name=saved_model_name,
            variant=saved_variant,
        )
    )
    _pending_tasks.add(task)
    task.add_done_callback(_pending_tasks.discard)

    return ApprovalOut(
        session_id=session_id, pending=False, actions=[], allowed_decisions=[]
    )


# -- SSE event stream ------------------------------------------------------------------


@router.get("/{team_id}/sessions/{session_id}/events")
async def session_events(
    ctx: Ctx, request: Request, team_id: uuid.UUID, session_id: uuid.UUID
) -> StreamingResponse:
    """SSE subscription to the team-scoped NATS event subject (zero polling)."""
    await _require_session(ctx, team_id, session_id)

    subject = team_session_events_subject(str(team_id), str(session_id))
    queue: asyncio.Queue[dict[str, object]] = asyncio.Queue()

    async def _on_message(msg: Msg) -> None:
        try:
            payload = json.loads(msg.data.decode("utf-8"))
        except Exception:  # noqa: BLE001 — malformed frame: skip
            return
        queue.put_nowait(payload)

    subscription = await ctx.bus.subscribe(subject, _on_message)

    async def _stream() -> AsyncIterator[str]:
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=_SSE_KEEPALIVE_SECONDS)
                    yield f"data: {json.dumps(event)}\n\n"
                except TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            await subscription.unsubscribe()

    return StreamingResponse(
        _stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# -- background turn execution ----------------------------------------------------------


async def _drive_session_queue(
    *,
    ctx: Ctx,
    team_id: uuid.UUID,
    session_id: uuid.UUID,
    permission_mode: str,
) -> None:
    """Drain queued turns for one session under a PG session-level advisory lock."""
    import contextlib

    lock_name = f"session_turn:{session_id}"
    hitl_paused = False
    async with pending_queue.advisory_lock(ctx.database, lock_name, try_only=True) as acquired:
        if not acquired:
            return
        ctrl = pending_queue.session_control_subject(
            ctx.settings.nats_prefix, team_id, session_id
        )
        interrupt_event = asyncio.Event()

        async def _on_control(msg: Msg) -> None:
            try:
                data = json.loads(msg.data.decode("utf-8"))
            except Exception:  # noqa: BLE001
                return
            if data.get("type") == "run.interrupt":
                interrupt_event.set()

        sub = await ctx.bus.subscribe(ctrl, _on_control)
        try:
            runtime_check = AgentRuntime(ctx.database, ctx.bus, ctx.settings)
            while True:
                # Never drain or start a queued follow-up while HITL approval is
                # suspended — starting a new turn overwrites the pending checkpoint.
                if await runtime_check.get_pending_approval(session_id) is not None:
                    hitl_paused = True
                    break
                async with ctx.database.session() as db:
                    batch = await pending_queue.drain_next_batch(db, session_id=session_id)
                    await db.commit()
                if not batch:
                    break
                interrupt_event.clear()
                first = batch[0]
                merged_content, merged_attachments = pending_queue.merge_batch_content(batch)
                subject = team_session_events_subject(str(team_id), str(session_id))
                await ctx.bus.publish_event(
                    subject,
                    {
                        "type": "pending.dispatched",
                        "team_id": str(team_id),
                        "session_id": str(session_id),
                        "pending_ids": [str(item.id) for item in batch],
                        "message_ids": [
                            str(item.message_id) for item in batch if item.message_id is not None
                        ],
                    },
                )
                await ctx.bus.publish_event(
                    subject,
                    {
                        "type": "message.created",
                        "team_id": str(team_id),
                        "session_id": str(session_id),
                        "role": "user",
                    },
                )
                try:
                    async with ctx.database.session() as db:
                        resolved = await resolve_model_config(
                            db,
                            ctx.settings,
                            team_id=team_id,
                            user_id=first.user_id,
                            connection_id=first.connection_id,
                            model_name=first.model_name,
                            variant=first.variant,
                        )
                except Exception as exc:  # noqa: BLE001 — surface failure
                    await _fail_turn(ctx, subject, team_id, session_id, exc)
                    continue
                interrupted = await _execute_turn(
                    ctx=ctx,
                    team_id=team_id,
                    session_id=session_id,
                    content=merged_content,
                    attachments=merged_attachments,
                    permission_mode=permission_mode,
                    resolved=resolved,
                    invoker_user_id=first.user_id,
                    interrupt_event=interrupt_event,
                )
                if interrupted:
                    hitl_paused = True
                    break
        finally:
            with contextlib.suppress(Exception):
                await sub.unsubscribe()

    if hitl_paused:
        return

    # Re-check once after releasing the lock to avoid lost wakeups.
    async with ctx.database.session() as db:
        remaining = await pending_queue.list_pending(
            db, session_id=session_id, team_id=team_id
        )
        await db.commit()
    if remaining:
        await _drive_session_queue(
            ctx=ctx,
            team_id=team_id,
            session_id=session_id,
            permission_mode=permission_mode,
        )


async def _execute_turn(
    *,
    ctx: Ctx,
    team_id: uuid.UUID,
    session_id: uuid.UUID,
    content: str,
    attachments: list[str] | None = None,
    permission_mode: str,
    resolved: ResolvedModelConfig,
    invoker_user_id: uuid.UUID | None = None,
    interrupt_event: asyncio.Event | None = None,
) -> bool:
    """Run one agent turn on this replica; persist the outcome to PostgreSQL.

    QA P0-1 iron law: EVERY failure mode — model construction (e.g. a missing
    provider integration package), graph/backend setup or the stream itself —
    produces exactly one ``run.failed`` event AND a persisted error message,
    so the UI never hangs on "thinking" forever.
    """
    from ovo_server.agent.model_router import build_chat_model
    from ovo_server.agent.runtime import run_failed_published
    from ovo_server.agent.skills_loader import build_self_management_tools
    from ovo_server.services.agent_tools import (
        build_builtin_agent_tools,
        resolve_search_settings,
    )
    from ovo_server.services.attachments import build_multimodal_content

    effective_user_id = invoker_user_id or ctx.user.user_id
    runtime = AgentRuntime(ctx.database, ctx.bus, ctx.settings)
    callbacks = _build_callbacks(ctx)
    subject = team_session_events_subject(str(team_id), str(session_id))

    turn_content = await build_multimodal_content(
        content, list(attachments or ()), ctx.settings, team_id
    )
    request = RunRequest(
        team_id=team_id,
        session_id=session_id,
        user_id=effective_user_id,
        content=turn_content,
        permission_mode=permission_mode,
    )

    # Model construction lives INSIDE the failure boundary (QA P0-1): an
    # ImportError here used to escape the task entirely — no event, no message.
    try:
        model = build_chat_model(resolved)
    except Exception as exc:  # noqa: BLE001 — run.failed + persisted error
        logger.exception("model build failed: session=%s", session_id)
        await _fail_turn(ctx, subject, team_id, session_id, exc)
        return False

    mcp_tools = await _build_web_mcp_tools(ctx, team_id, user_id=effective_user_id)
    async with ctx.database.session() as db:
        search_on, searxng_url = await resolve_search_settings(
            db, ctx.settings, team_id=team_id, user_id=effective_user_id
        )
    builtin_tools = build_builtin_agent_tools(
        ctx.database,
        ctx.bus,
        ctx.settings,
        team_id=team_id,
        user_id=effective_user_id,
        native_search_enabled=search_on,
        searxng_url=searxng_url,
    )
    self_mgmt_tools = build_self_management_tools(
        ctx.database, ctx.settings, team_id=team_id, user_id=effective_user_id
    )
    all_tools = [*builtin_tools, *self_mgmt_tools, *mcp_tools]

    with trace_root(
        ctx.settings,
        name="ovo-chat-turn",
        input_payload={
            "content": content,
            "team_id": str(team_id),
            "session_id": str(session_id),
            "user_id": str(effective_user_id),
            "model_source": resolved.source,
        },
    ) as root:
        try:
            outcome = await runtime.run(
                request,
                model=model,
                tools=all_tools,
                callbacks=callbacks,
                interrupt_event=interrupt_event,
            )
        except Exception as exc:  # noqa: BLE001 — run.failed exactly once
            logger.exception("agent turn failed: session=%s", session_id)
            if root is not None:
                root.update(output={"error": str(exc)})
            await _fail_turn(
                ctx, subject, team_id, session_id, exc,
                already_published=run_failed_published(exc),
            )
            return False
        if root is not None:
            root.update(
                output={
                    "text": outcome.final_text,
                    "interrupted": outcome.interrupted,
                    "steer_interrupted": outcome.steer_interrupted,
                }
            )

    async with ctx.database.session() as db:
        if outcome.interrupted:
            approval_detail: dict[str, object] = {
                "actions": outcome.interrupt_payload.get("action_requests", []),
            }
            if outcome.trace:
                approval_detail["work_trace"] = outcome.trace
            if outcome.timeline:
                approval_detail["timeline"] = outcome.timeline
            await session_service.store_message(
                db,
                team_id=team_id,
                session_id=session_id,
                author_id=None,
                role=MessageRole.ASSISTANT,
                kind=MessageKind.APPROVAL_REQUEST,
                content=outcome.final_text or "Approval required",
                detail=approval_detail,
            )
        else:
            detail: dict[str, object] = {}
            if outcome.steer_interrupted:
                detail["interrupted"] = True
            if outcome.trace:
                detail["work_trace"] = outcome.trace
            if outcome.timeline:
                detail["timeline"] = outcome.timeline
            await session_service.store_message(
                db,
                team_id=team_id,
                session_id=session_id,
                author_id=None,
                role=MessageRole.ASSISTANT,
                kind=MessageKind.MESSAGE,
                content=outcome.final_text,
                detail=detail or None,
            )
            if resolved.source == MODEL_SOURCE_TRIAL:
                await record_trial_usage(db, user_id=effective_user_id, rounds=1)
        await record_llm_usage(
            db,
            resolved=resolved,
            invoker_user_id=effective_user_id,
            session_id=session_id,
            **(outcome.usage or {}),
        )
        await db.commit()

    await ctx.bus.publish_event(
        subject,
        {
            "type": "message.created",
            "team_id": str(team_id),
            "session_id": str(session_id),
            "role": "approval" if outcome.interrupted else "assistant",
        },
    )
    if not outcome.interrupted and outcome.final_text.strip():
        title_task = asyncio.create_task(
            _maybe_generate_session_title(
                ctx=ctx,
                team_id=team_id,
                session_id=session_id,
                resolved=resolved,
                user_text=content,
                assistant_text=outcome.final_text,
            )
        )
        _pending_tasks.add(title_task)
        title_task.add_done_callback(_pending_tasks.discard)
    return bool(outcome.interrupted)


async def _fail_turn(
    ctx: Ctx,
    subject: str,
    team_id: uuid.UUID,
    session_id: uuid.UUID,
    exc: BaseException,
    *,
    already_published: bool = False,
) -> None:
    """Persist the error message and guarantee a single ``run.failed`` event."""
    if not already_published:
        await ctx.bus.publish_event(
            subject,
            {
                "type": "run.failed",
                "team_id": str(team_id),
                "session_id": str(session_id),
                "error": str(exc),
            },
        )
    async with ctx.database.session() as db:
        await session_service.store_message(
            db,
            team_id=team_id,
            session_id=session_id,
            author_id=None,
            role=MessageRole.SYSTEM,
            kind=MessageKind.SYSTEM,
            content=f"run failed: {exc}",
        )
        await db.commit()


async def _resume_turn(
    *,
    ctx: Ctx,
    team_id: uuid.UUID,
    session_id: uuid.UUID,
    permission_mode: str,
    decisions: list[dict[str, object]],
    resolved_actions: list[dict[str, object]] | None = None,
    decision_type: str | None = None,
    connection_id: uuid.UUID | None = None,
    model_name: str | None = None,
    variant: str | None = None,
) -> None:
    """Resume an interrupted run on this replica (state comes from PostgreSQL).

    QA P0-1: resolution + model construction now live inside the failure
    boundary too — a deleted/rotated team config between interrupt and resume
    surfaces as ``run.failed`` + a persisted error instead of silence.
    """
    from ovo_server.agent.model_router import build_chat_model
    from ovo_server.agent.runtime import run_failed_published

    runtime = AgentRuntime(ctx.database, ctx.bus, ctx.settings)
    callbacks = _build_callbacks(ctx)
    subject = team_session_events_subject(str(team_id), str(session_id))

    try:
        async with ctx.database.session() as db:
            resolved = await resolve_model_config(
                db,
                ctx.settings,
                team_id=team_id,
                user_id=ctx.user.user_id,
                connection_id=connection_id,
                model_name=model_name,
                variant=variant,
            )
        model = build_chat_model(resolved)
    except Exception as exc:  # noqa: BLE001 — run.failed + persisted error
        logger.exception("agent resume setup failed: session=%s", session_id)
        await _fail_turn(ctx, subject, team_id, session_id, exc)
        return

    request = RunRequest(
        team_id=team_id,
        session_id=session_id,
        user_id=ctx.user.user_id,
        content="",  # resume carries no new user text
        permission_mode=permission_mode,
    )

    from ovo_server.agent.skills_loader import build_self_management_tools

    mcp_tools = await _build_web_mcp_tools(ctx, team_id, user_id=ctx.user.user_id)
    from ovo_server.services.agent_tools import (
        build_builtin_agent_tools,
        resolve_search_settings,
    )

    async with ctx.database.session() as db:
        search_on, searxng_url = await resolve_search_settings(
            db, ctx.settings, team_id=team_id, user_id=ctx.user.user_id
        )
    builtin_tools = build_builtin_agent_tools(
        ctx.database,
        ctx.bus,
        ctx.settings,
        team_id=team_id,
        user_id=ctx.user.user_id,
        native_search_enabled=search_on,
        searxng_url=searxng_url,
    )
    self_mgmt_tools = build_self_management_tools(
        ctx.database, ctx.settings, team_id=team_id, user_id=ctx.user.user_id
    )
    resume_tools = [*builtin_tools, *self_mgmt_tools, *mcp_tools]

    with trace_root(
        ctx.settings,
        name="ovo-agent-resume",
        input_payload={
            "decisions": [decision.get("type") for decision in decisions],
            "team_id": str(team_id),
            "session_id": str(session_id),
            "user_id": str(ctx.user.user_id),
        },
    ) as root:
        try:
            outcome = await runtime.resume(
                request,
                model=model,
                decisions=decisions,
                tools=resume_tools,
                callbacks=callbacks,
            )
        except Exception as exc:  # noqa: BLE001 — run.failed exactly once
            logger.exception("agent resume failed: session=%s", session_id)
            if root is not None:
                root.update(output={"error": str(exc)})
            await _fail_turn(
                ctx, subject, team_id, session_id, exc,
                already_published=run_failed_published(exc),
            )
            return
        if root is not None:
            root.update(
                output={"text": outcome.final_text, "interrupted": outcome.interrupted}
            )

    combined_timeline: list[dict[str, object]] = []
    if resolved_actions and decision_type:
        combined_timeline.append(
            {
                "kind": "approval",
                "decision": decision_type,
                "actions": [
                    {"name": a.get("name"), "args": a.get("args")}
                    for a in resolved_actions
                    if isinstance(a, dict)
                ],
            }
        )
    if outcome.timeline:
        combined_timeline.extend(outcome.timeline)

    async with ctx.database.session() as db:
        if outcome.interrupted:
            chained_detail: dict[str, object] = {
                "actions": outcome.interrupt_payload.get("action_requests", []),
            }
            if outcome.trace:
                chained_detail["work_trace"] = outcome.trace
            if combined_timeline:
                chained_detail["timeline"] = combined_timeline
            await session_service.store_message(
                db,
                team_id=team_id,
                session_id=session_id,
                author_id=None,
                role=MessageRole.ASSISTANT,
                kind=MessageKind.APPROVAL_REQUEST,
                content=outcome.final_text or "Approval required",
                detail=chained_detail,
            )
        else:
            resume_detail: dict[str, object] = {}
            if outcome.trace:
                resume_detail["work_trace"] = outcome.trace
            if combined_timeline:
                resume_detail["timeline"] = combined_timeline
            await session_service.store_message(
                db,
                team_id=team_id,
                session_id=session_id,
                author_id=None,
                role=MessageRole.ASSISTANT,
                kind=MessageKind.MESSAGE,
                content=outcome.final_text,
                detail=resume_detail or None,
            )
        await record_llm_usage(
            db,
            resolved=resolved,
            invoker_user_id=ctx.user.user_id,
            session_id=session_id,
            **(outcome.usage or {}),
        )
        await db.commit()

    await ctx.bus.publish_event(
        team_session_events_subject(str(team_id), str(session_id)),
        {
            "type": "message.created",
            "team_id": str(team_id),
            "session_id": str(session_id),
            "role": "approval" if outcome.interrupted else "assistant",
        },
    )
    if not outcome.interrupted:
        async with ctx.database.session() as db:
            remaining = await pending_queue.list_pending(
                db, session_id=session_id, team_id=team_id
            )
            await db.commit()
        if remaining:
            queue_task = asyncio.create_task(
                _drive_session_queue(
                    ctx=ctx,
                    team_id=team_id,
                    session_id=session_id,
                    permission_mode=permission_mode,
                )
            )
            _pending_tasks.add(queue_task)
            queue_task.add_done_callback(_pending_tasks.discard)


def _build_callbacks(ctx: Ctx) -> list[object]:
    """Langfuse CallbackHandler (or empty list in graceful no-op mode)."""
    handler = langfuse_callback(ctx.settings)
    return [handler] if handler is not None else []


async def _build_web_mcp_tools(
    ctx: Ctx, team_id: uuid.UUID, *, user_id: uuid.UUID | None = None
) -> list[object]:
    """Assemble speaker-isolated three-tier MCP tools for a web chat turn."""
    try:
        from ovo_server.agent.mcp_tools import build_agent_mcp_package

        return list(
            await build_agent_mcp_package(
                ctx.database,
                ctx.bus,
                ctx.settings,
                team_id=team_id,
                speaker_user_id=user_id or ctx.user.user_id,
            )
        )
    except Exception as exc:  # noqa: BLE001 — broken MCP must not block chat
        logger.warning("web MCP assembly failed: team=%s error=%s", team_id, exc)
        return []
