"""Self-service audit read API (Step 6 enabler).

- ``GET /api/v2/me/audit``          — the caller's own audit trail.
- ``GET /api/v2/teams/{id}/audit``  — a team's audit trail (member-gated).

Rows are ordered ``created_at DESC, id DESC``; ``action_prefix`` narrows by
action prefix (e.g. ``auth.``). Read-only: audit rows are append-only.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select

from ovo_server.api.deps import Ctx, require_team_member
from ovo_server.api.schemas import AuditLogOut
from ovo_server.models import AuditLog

router = APIRouter(tags=["audit"])

MemberGate = Annotated[None, Depends(require_team_member(None))]


def _audit_out(row: AuditLog) -> AuditLogOut:
    return AuditLogOut(
        id=row.id,
        team_id=row.team_id,
        user_id=row.user_id,
        session_id=row.session_id,
        action=row.action,
        resource=row.resource,
        detail=row.detail,
        created_at=row.created_at,
    )


@router.get("/me/audit", response_model=list[AuditLogOut])
async def my_audit(
    ctx: Ctx,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    action_prefix: str | None = None,
) -> list[AuditLogOut]:
    """The caller's own audit trail (newest first)."""
    async with ctx.database.session() as db:
        stmt = select(AuditLog).where(AuditLog.user_id == ctx.user.user_id)
        if action_prefix:
            stmt = stmt.where(AuditLog.action.startswith(action_prefix))
        stmt = stmt.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(limit)
        rows = (await db.execute(stmt)).scalars().all()
        out = [_audit_out(row) for row in rows]
        await db.commit()
    return out


@router.get("/teams/{team_id}/audit", response_model=list[AuditLogOut])
async def team_audit(
    ctx: Ctx,
    team_id: uuid.UUID,
    _gate: MemberGate,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    action_prefix: str | None = None,
) -> list[AuditLogOut]:
    """The team's audit trail (member-gated; newest first)."""
    async with ctx.database.session() as db:
        stmt = select(AuditLog).where(AuditLog.team_id == team_id)
        if action_prefix:
            stmt = stmt.where(AuditLog.action.startswith(action_prefix))
        stmt = stmt.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(limit)
        rows = (await db.execute(stmt)).scalars().all()
        out = [_audit_out(row) for row in rows]
        await db.commit()
    return out
