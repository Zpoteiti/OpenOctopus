"""Append-only audit trail helper.

Every sensitive action (auth, PAT lifecycle, team/invite/role changes, model
config changes, trial policy changes) is recorded here. Audit ``detail``
payloads must never contain plaintext secrets — callers pass masked or
boolean representations only.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from ovo_server.models import AuditLog


async def record_audit(
    session: AsyncSession,
    *,
    action: str,
    resource: str,
    user_id: uuid.UUID | None = None,
    team_id: uuid.UUID | None = None,
    session_id: uuid.UUID | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    """Insert one audit row (committed by the caller's transaction)."""
    session.add(
        AuditLog(
            user_id=user_id,
            team_id=team_id,
            session_id=session_id,
            action=action,
            resource=resource,
            detail=detail,
        )
    )
