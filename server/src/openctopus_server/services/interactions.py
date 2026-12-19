"""Durable human-in-the-loop interactions: tool approvals and AskUser questions.

Every pending decision persists in ``turn_interactions`` so a Server restart
never loses it. Resolutions are idempotent and safe to replay: the runtime
re-reads the stored response when a turn recovers.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.db.models import Session, TurnInteraction

InteractionKind = Literal["tool_approval", "ask_user"]
InteractionStatus = Literal["pending", "resolved", "expired", "cancelled"]

TOOL_APPROVAL_TTL_SECONDS = 30 * 60
ASK_USER_TTL_SECONDS = 60 * 60


async def create_pending(
    db: AsyncSession,
    *,
    session_id: UUID,
    turn_id: UUID,
    user_id: UUID | None,
    kind: InteractionKind,
    payload: dict[str, Any],
    ttl_seconds: int,
) -> TurnInteraction:
    """Insert one pending interaction unless an identical pending row exists."""

    existing = await find_pending_for_tool(db, turn_id=turn_id, tool_use_id=_payload_tool_use_id(payload))
    if existing is not None:
        return existing
    row = TurnInteraction(
        session_id=session_id,
        turn_id=turn_id,
        user_id=user_id,
        kind=kind,
        status="pending",
        payload=payload,
        expires_at=datetime.now(UTC) + timedelta(seconds=ttl_seconds),
    )
    db.add(row)
    await db.commit()
    return row


def _payload_tool_use_id(payload: dict[str, Any]) -> str | None:
    value = payload.get("tool_use_id")
    return value if isinstance(value, str) else None


async def find_pending_for_tool(
    db: AsyncSession,
    *,
    turn_id: UUID,
    tool_use_id: str | None,
) -> TurnInteraction | None:
    if tool_use_id is None:
        return None
    return await db.scalar(
        select(TurnInteraction)
        .where(
            TurnInteraction.turn_id == turn_id,
            TurnInteraction.status == "pending",
            TurnInteraction.payload["tool_use_id"].as_string() == tool_use_id,
        )
        .limit(1)
    )


async def get(db: AsyncSession, *, interaction_id: UUID) -> TurnInteraction | None:
    return await db.get(TurnInteraction, interaction_id)


async def list_pending_for_session(
    db: AsyncSession,
    *,
    session_id: UUID,
) -> list[TurnInteraction]:
    rows = (
        (
            await db.execute(
                select(TurnInteraction)
                .where(
                    TurnInteraction.session_id == session_id,
                    TurnInteraction.status == "pending",
                )
                .order_by(TurnInteraction.created_at)
            )
        )
        .scalars()
        .all()
    )
    return list(rows)


async def resolve(
    db: AsyncSession,
    *,
    interaction: TurnInteraction,
    response: dict[str, Any],
    status: InteractionStatus = "resolved",
) -> TurnInteraction:
    """Store one decision; resolving twice keeps the first recorded response."""

    if interaction.status == "pending":
        interaction.status = status
        interaction.response = response
        interaction.resolved_at = datetime.now(UTC)
        await db.commit()
    return interaction


async def expire_if_stale(
    db: AsyncSession,
    *,
    interaction: TurnInteraction,
) -> TurnInteraction:
    if interaction.status == "pending" and interaction.expires_at <= datetime.now(UTC):
        interaction.status = "expired"
        await db.commit()
    return interaction


async def add_approved_prefix(
    db: AsyncSession,
    *,
    session: Session,
    prefix_tokens: tuple[str, ...],
    max_prefixes: int = 64,
) -> None:
    """Remember one session-wide prefix approval (bounded list)."""

    current = list(session.session_approved_prefixes or [])
    entry = list(prefix_tokens)
    if entry not in current:
        current.append(entry)
        session.session_approved_prefixes = current[-max_prefixes:]
        await db.commit()


async def remove_session(db: AsyncSession, *, session_id: UUID) -> None:
    """Cancel every pending interaction of one session (session deleted)."""

    rows = await list_pending_for_session(db, session_id=session_id)
    for row in rows:
        row.status = "cancelled"
        row.resolved_at = datetime.now(UTC)
    if rows:
        await db.commit()


def response_for_request(kind: str, request: Any) -> dict[str, Any]:
    """Project a validated respond request onto the durable response payload."""

    from openctopus_server.dto.session import InteractionRespondRequest

    if not isinstance(request, InteractionRespondRequest):  # pragma: no cover
        raise TypeError("request must be an InteractionRespondRequest")
    if kind == "tool_approval":
        if request.decision not in {"approve", "approve_prefix", "deny"}:
            raise ValueError("tool approvals accept approve, approve_prefix, or deny")
        return {"decision": request.decision}
    if request.answers is not None:
        answers = [
            {
                "header": answer.header,
                "selected": list(answer.selected),
                "custom_answer": answer.custom_answer,
            }
            for answer in request.answers
        ]
        return {"answers": answers}
    if request.decision == "skip":
        return {"cancelled": True}
    raise ValueError("ask_user interactions accept answers or skip")


async def respond(
    db: AsyncSession,
    *,
    interaction: TurnInteraction,
    request: Any,
) -> TurnInteraction:
    """Validate and store one decision for a pending interaction."""

    if interaction.status != "pending":
        return interaction
    response = response_for_request(interaction.kind, request)
    return await resolve(db, interaction=interaction, response=response)
