"""Authorized database adapters for Harness recall and tool-output storage."""

import hashlib
from uuid import UUID

from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai_harness.step_persistence import RunRecord
from sqlalchemy import delete, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.chat.scope import active_run
from openctopus_server.db.models import Session, ToolOverflow

_TOOLS_OVERFLOW_SINGLE_FILE_BYTES = 16 * 1024 * 1024
_TOOLS_OVERFLOW_SESSION_TOTAL_BYTES = 64 * 1024 * 1024


class ConversationHistory:
    async def list_runs(self) -> list[RunRecord]:
        scope = active_run.get()
        async with AsyncSession(scope.runtime.engine) as db:
            session = await db.scalar(select(Session).where(
                Session.id == scope.turn.session_id,
                or_(Session.scope == "channel", Session.user_id == scope.user_id),
            ))
        if session is None:
            return []
        return [RunRecord(run_id=str(session.id), conversation_id=str(session.id), started_at=session.created_at)]

    async def run_history(self, *, run_id: str) -> list[ModelMessage]:
        scope = active_run.get()
        if run_id != str(scope.turn.session_id):
            return []
        # Extract searchable text inside PostgreSQL. Attachment bytes and opaque
        # thinking never enter the corpus; the SDK bounds ranked search output.
        query = text("""
            SELECT m.id, m.message_kind, b.value->>'text' AS body
            FROM messages m JOIN sessions s ON s.id=m.session_id
            CROSS JOIN LATERAL jsonb_array_elements(m.content) WITH ORDINALITY AS b(value, n)
            WHERE m.session_id=:session AND (s.scope='channel' OR s.user_id=:owner) AND b.value->>'type'='text'
              AND (:owner_full OR (m.message_kind='human' AND m.ingress_tool_profile='message_only'))
            ORDER BY m.created_at, m.id, b.n
        """)
        async with AsyncSession(scope.runtime.engine) as db:
            rows = (await db.execute(query, {"session": scope.turn.session_id, "owner": scope.user_id, "owner_full": scope.turn.tool_profile == "owner_full"})).all()
        result: list[ModelMessage] = []
        for row in rows:
            content = f"[message {row.id}] {row.body}"
            result.append(ModelResponse([TextPart(content)]) if row.message_kind == "assistant"
                          else ModelRequest([UserPromptPart(content)]))
        return result


class ToolOutputStore:
    """Per-session overflow storage for spilled tool output.

    M5-PR4 quota story: one file is capped at 16 MiB and the whole session at
    64 MiB; writes evict the oldest spilled handles first so a long session can
    never fill the VPS disk. Rows are reclaimed by ``ON DELETE CASCADE`` when
    the session itself is deleted.
    """

    async def write(self, key: str, data: bytes) -> str:
        scope = active_run.get()
        if len(data) > _TOOLS_OVERFLOW_SINGLE_FILE_BYTES:
            raise ValueError("Tool output exceeds the 16 MiB storage limit")
        handle = hashlib.sha256(key.encode() + b"\x00" + data).hexdigest()
        async with AsyncSession(scope.runtime.engine) as db:
            session = await db.get(Session, scope.turn.session_id)
            if session is None or (
                session.scope == "personal" and session.user_id != scope.user_id
            ):
                raise PermissionError("Conversation no longer available")
            await _evict_for_quota(db, session_id=scope.turn.session_id, incoming=len(data))
            await db.execute(insert(ToolOverflow).values(
                session_id=scope.turn.session_id, handle=handle, data=data,
            ).on_conflict_do_nothing())
            await db.commit()
        return handle

    async def read(self, handle: str) -> bytes:
        scope = active_run.get()
        async with AsyncSession(scope.runtime.engine) as db:
            data = await db.scalar(select(ToolOverflow.data).join(Session).where(
                ToolOverflow.session_id == scope.turn.session_id,
                or_(Session.scope == "channel", Session.user_id == scope.user_id),
                ToolOverflow.handle == handle,
            ))
        if data is None:
            raise FileNotFoundError("Tool result not found in this conversation")
        return data


async def _evict_for_quota(
    db: AsyncSession, *, session_id: UUID, incoming: int
) -> None:
    """Keep the session's spilled-output total within the hard quota."""

    total = await db.scalar(
        select(func.coalesce(func.sum(func.octet_length(ToolOverflow.data)), 0)).where(
            ToolOverflow.session_id == session_id
        )
    )
    current = int(total or 0)
    while current + incoming > _TOOLS_OVERFLOW_SESSION_TOTAL_BYTES:
        oldest = (
            await db.execute(
                select(ToolOverflow.handle, func.octet_length(ToolOverflow.data))
                .where(ToolOverflow.session_id == session_id)
                .order_by(ToolOverflow.created_at, ToolOverflow.handle)
                .limit(1)
            )
        ).first()
        if oldest is None:
            return
        current -= int(oldest[1] or 0)
        await db.execute(
            delete(ToolOverflow).where(
                ToolOverflow.session_id == session_id,
                ToolOverflow.handle == oldest[0],
            )
        )
