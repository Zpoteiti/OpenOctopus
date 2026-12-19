"""Self-management audit trail: writes from ``@ovo``/``ovo`` and user reads.

Every self-management action (success, hard denial, or failure) lands in
``agent_self_audit_logs`` so the owner can always retrace what their assistant
did on their behalf. Summaries must never contain credentials or token
material. Device execution rows (``action="device.exec"``) share the same
trail and are filterable by category.
"""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.db.models import AgentSelfAuditLog
from openctopus_server.dto.audit import AuditEntry, AuditListResponse

ActorKind = Literal["agent", "cli", "api"]
AuditStatus = Literal["ok", "denied", "failed"]
AuditCategory = Literal["all", "self_manage", "device_exec"]

DEVICE_EXEC_ACTION = "device.exec"


async def record(
    db: AsyncSession,
    *,
    user_id: UUID,
    session_id: UUID | None,
    actor_kind: ActorKind,
    action: str,
    target_type: str,
    target_id: str | None,
    summary: str,
    status: AuditStatus,
) -> AuditEntry:
    row = AgentSelfAuditLog(
        user_id=user_id,
        session_id=session_id,
        actor_kind=actor_kind,
        action=action,
        target_type=target_type,
        target_id=target_id,
        summary=summary,
        status=status,
    )
    db.add(row)
    await db.commit()
    return AuditEntry.model_validate(row)


async def list_recent(
    db: AsyncSession,
    *,
    user_id: UUID,
    limit: int,
    offset: int,
    all_users: bool = False,
    category: AuditCategory = "all",
) -> AuditListResponse:
    statement = select(AgentSelfAuditLog)
    if not all_users:
        statement = statement.where(AgentSelfAuditLog.user_id == user_id)
    if category == "device_exec":
        statement = statement.where(AgentSelfAuditLog.action == DEVICE_EXEC_ACTION)
    elif category == "self_manage":
        statement = statement.where(AgentSelfAuditLog.action != DEVICE_EXEC_ACTION)
    rows = (
        (
            await db.execute(
                statement.order_by(AgentSelfAuditLog.created_at.desc(), AgentSelfAuditLog.id.desc())
                .offset(offset)
                .limit(limit + 1)
            )
        )
        .scalars()
        .all()
    )
    has_more = len(rows) > limit
    page = rows[:limit]
    return AuditListResponse(
        items=[AuditEntry.model_validate(row) for row in page],
        next_offset=offset + len(page) if has_more else None,
    )
