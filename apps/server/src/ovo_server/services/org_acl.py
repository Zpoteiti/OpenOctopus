"""Fine-grained organization resource ACL resolution (OrgGroup Option A).

Members of an organization inherit access to org-owned / org-shared devices,
workspaces, and model connections as capped by their ``OrgGroup`` memberships:
- ``admin`` / ``owner`` always keep their full ``max_role``.
- Plain members NOT assigned to any group in the org keep default ``max_role``.
- Members assigned to one or more groups take the **union / highest role** across
  those groups; ``access="none"`` denies; ``allowed_*_ids=None`` means all org
  resources of that kind; an explicit list restricts access strictly to listed IDs.
"""

from __future__ import annotations

import uuid
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ovo_server.models import OrgGroup, OrgGroupMember, TeamMember, TeamRole

_RANK: dict[str, int] = {"none": 0, "viewer": 1, "editor": 2, "owner": 3}


def _cap_role(access: str, max_role: str) -> str | None:
    effective_rank = min(_RANK.get(access, 0), _RANK.get(max_role, 0))
    for name, rank in _RANK.items():
        if rank == effective_rank:
            return None if name == "none" else name
    return None


def _higher(current: str | None, candidate: str | None) -> str | None:
    if candidate is None:
        return current
    if current is None:
        return candidate
    return candidate if _RANK.get(candidate, 0) > _RANK.get(current, 0) else current


async def resolve_org_resource_role(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    kind: Literal["device", "workspace"],
    resource_id: uuid.UUID,
    max_role: str = "editor",
) -> str | None:
    """Return the effective role for ``(org_id, user_id, kind, resource_id)``."""
    role = (
        await session.execute(
            select(TeamMember.role).where(
                TeamMember.team_id == org_id, TeamMember.user_id == user_id
            )
        )
    ).scalar_one_or_none()
    if role is None:
        return None
    if role in (TeamRole.ADMIN, TeamRole.OWNER):
        return max_role

    group_rows = (
        await session.execute(
            select(OrgGroup)
            .join(OrgGroupMember, OrgGroupMember.group_id == OrgGroup.id)
            .where(OrgGroupMember.user_id == user_id, OrgGroup.team_id == org_id)
        )
    ).scalars().all()
    if not group_rows:
        return max_role

    rid_str = str(resource_id)
    best: str | None = None
    for group in group_rows:
        access = group.device_access if kind == "device" else group.workspace_access
        allowed = group.allowed_device_ids if kind == "device" else group.allowed_workspace_ids
        if access == "none":
            continue
        if allowed is not None and rid_str not in {str(item) for item in allowed}:
            continue
        best = _higher(best, _cap_role(access, max_role))
    return best
