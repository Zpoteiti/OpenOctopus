import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, NoReturn
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.db.models import Message
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import ChatError

_RESTART_TEXT = (
    "[server restart: tool execution outcome is unknown because the OpenOctopus "
    "server restarted before recording its result]"
)

# Project only tool_use / tool_result IDs inside PostgreSQL so multi-MB text/image
# payloads are never transferred or locked across the entire session history.
_TOOL_PAIRING_QUERY = text("""
    SELECT
        m.id,
        m.message_kind,
        m.created_at,
        jsonb_array_length(m.content) AS block_count,
        CASE
            WHEN m.message_kind = 'assistant' THEN (
                SELECT COALESCE(jsonb_agg(b.value->>'id' ORDER BY b.n), '[]'::jsonb)
                FROM jsonb_array_elements(m.content) WITH ORDINALITY AS b(value, n)
                WHERE b.value->>'type' = 'tool_use'
                  AND jsonb_typeof(b.value->'id') = 'string'
            )
            WHEN m.message_kind IN ('tool_result', 'synthetic_tool_result') THEN (
                SELECT COALESCE(
                    jsonb_agg(
                        jsonb_build_object(
                            'type', b.value->>'type',
                            'tool_use_id',
                            CASE
                                WHEN jsonb_typeof(b.value->'tool_use_id') = 'string'
                                THEN b.value->>'tool_use_id'
                                ELSE NULL
                            END
                        )
                        ORDER BY b.n
                    ),
                    '[]'::jsonb
                )
                FROM jsonb_array_elements(m.content) WITH ORDINALITY AS b(value, n)
            )
            ELSE '[]'::jsonb
        END AS tool_blocks
    FROM messages m
    WHERE m.session_id = :session_id
    ORDER BY m.created_at, m.id
""")


async def repair_unpaired_tool_uses(
    db: AsyncSession,
    *,
    session_id: UUID,
) -> list[Message]:
    try:
        await _advisory_lock(db, session_id)
        rows = (await db.execute(_TOOL_PAIRING_QUERY, {"session_id": session_id})).mappings().all()
        missing = _tail_missing_tool_uses_from_rows(rows)
        if not missing:
            await db.commit()
            return []

        created_at = max(
            datetime.now(UTC),
            rows[-1]["created_at"] + timedelta(microseconds=1),
        )
        repaired: list[Message] = []
        for index, tool_id in enumerate(missing):
            message = Message(
                id=uuid.uuid4(),
                session_id=session_id,
                message_kind="synthetic_tool_result",
                content=[
                    synthetic_tool_result(
                        tool_id,
                        code=ErrorCode.TOOL_EXECUTION_OUTCOME_UNKNOWN.value,
                        text=_RESTART_TEXT,
                    )
                ],
                delivery_refs=[],
                created_at=created_at + timedelta(microseconds=index),
            )
            db.add(message)
            repaired.append(message)
        await db.commit()
        return repaired
    except Exception:
        await db.rollback()
        raise


def synthetic_tool_result(tool_id: str, *, code: str, text: str) -> dict[str, Any]:
    return {
        "type": "tool_result",
        "tool_use_id": tool_id,
        "content": [{"type": "text", "text": text}],
        "is_error": True,
        "code": code,
    }


def _tail_missing_tool_uses_from_rows(rows: Any) -> list[str]:
    unresolved: list[str] = []
    for row in rows:
        kind = row["message_kind"]
        blocks = row["tool_blocks"] or []
        if kind == "assistant":
            if unresolved:
                _invalid_history()
            unresolved = [item for item in blocks if isinstance(item, str)]
            continue
        if kind in {"tool_result", "synthetic_tool_result"}:
            if not row["block_count"] or not unresolved:
                _invalid_history()
            for block in blocks:
                tool_id = block.get("tool_use_id") if isinstance(block, dict) else None
                if (
                    not isinstance(block, dict)
                    or block.get("type") != "tool_result"
                    or not isinstance(tool_id, str)
                    or tool_id not in unresolved
                ):
                    _invalid_history()
                unresolved.remove(tool_id)
            continue
        if unresolved:
            _invalid_history()
    return unresolved


def _invalid_history() -> NoReturn:
    raise ChatError(
        ErrorCode.PROVIDER_PROTOCOL_ERROR,
        "Invalid persisted history: incomplete tool batch is not at the active tail",
    )


async def _advisory_lock(db: AsyncSession, session_id: UUID) -> None:
    key = session_id.int & ((1 << 63) - 1)
    await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})
