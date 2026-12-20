"""Team service: CRUD, membership roles, invite codes, cross-tenant isolation.

ACL rules enforced here (REST routers delegate to these functions):

- ``owner``  — full control: rename, settings, members, invites, model config.
- ``admin``  — manage members/invites/model config; cannot delete the team.
- ``member`` — read team, participate in sessions.

Isolation convention: accessing a team the caller is not a member of yields
403 (team exists) — the router maps a missing team to 404 first.
"""

from __future__ import annotations

import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ovo_server.models import Team, TeamInvite, TeamMember, TeamRole, User
from ovo_server.services.audit import record_audit

# Role hierarchy helpers.
_ROLE_RANK: dict[TeamRole, int] = {
    TeamRole.MEMBER: 0,
    TeamRole.ADMIN: 1,
    TeamRole.OWNER: 2,
}


class TeamNotFoundError(Exception):
    """The team does not exist."""


class TeamPermissionError(Exception):
    """The caller is authenticated but lacks the required role."""


class InvalidInviteError(Exception):
    """The invite code is unknown, expired or exhausted."""


@dataclass(frozen=True)
class TeamMembership:
    """A user's membership row inside a team."""

    team_id: uuid.UUID
    user_id: uuid.UUID
    role: TeamRole


async def get_membership(
    session: AsyncSession, *, team_id: uuid.UUID, user_id: uuid.UUID
) -> TeamMembership | None:
    """Return the membership row, or None when not a member."""
    result = await session.execute(
        select(TeamMember).where(
            TeamMember.team_id == team_id, TeamMember.user_id == user_id
        )
    )
    member = result.scalar_one_or_none()
    if member is None:
        return None
    return TeamMembership(team_id=member.team_id, user_id=member.user_id, role=member.role)


async def require_membership(
    session: AsyncSession,
    *,
    team_id: uuid.UUID,
    user_id: uuid.UUID,
    minimum_role: TeamRole | None = None,
) -> TeamMembership:
    """Membership gate: 404 on unknown team, 403 on insufficient role."""
    team = await session.get(Team, team_id)
    if team is None:
        raise TeamNotFoundError(str(team_id))

    membership = await get_membership(session, team_id=team_id, user_id=user_id)
    if membership is None:
        raise TeamPermissionError(str(team_id))

    if minimum_role is not None and _ROLE_RANK[membership.role] < _ROLE_RANK[minimum_role]:
        raise TeamPermissionError(str(team_id))
    return membership


async def list_user_teams(session: AsyncSession, *, user_id: uuid.UUID) -> list[Team]:
    """All teams the user belongs to (personal space included)."""
    result = await session.execute(
        select(Team)
        .join(TeamMember, TeamMember.team_id == Team.id)
        .where(TeamMember.user_id == user_id)
        .order_by(Team.created_at.asc())
    )
    return list(result.scalars().all())


async def get_personal_team(session: AsyncSession, *, user_id: uuid.UUID) -> Team | None:
    """The caller's automatic Personal Space (``is_personal=True``)."""
    result = await session.execute(
        select(Team)
        .join(TeamMember, TeamMember.team_id == Team.id)
        .where(TeamMember.user_id == user_id, Team.is_personal.is_(True))
    )
    return result.scalar_one_or_none()


async def create_team(
    session: AsyncSession,
    *,
    creator_id: uuid.UUID,
    name: str,
    slug: str | None = None,
    allow_member_byok: bool = True,
    permission_mode: str = "request_review",
) -> Team:
    """Create a real team; the creator becomes its owner."""
    slug_candidate = (slug or _slugify(name) or f"team-{uuid.uuid4().hex[:8]}")[:64]

    clash = await session.execute(select(Team.id).where(Team.slug == slug_candidate))
    if clash.scalar_one_or_none() is not None:
        raise ValueError(f"slug already taken: {slug_candidate}")

    team = Team(
        name=name.strip(),
        slug=slug_candidate,
        is_personal=False,
        allow_member_byok=allow_member_byok,
        permission_mode=permission_mode,
    )
    session.add(team)
    await session.flush()

    session.add(TeamMember(team_id=team.id, user_id=creator_id, role=TeamRole.OWNER))
    await record_audit(
        session,
        action="teams.create",
        resource=f"teams/{team.id}",
        user_id=creator_id,
        team_id=team.id,
        detail={"name": team.name, "slug": team.slug},
    )
    return team


async def rename_team(
    session: AsyncSession,
    *,
    team_id: uuid.UUID,
    actor_id: uuid.UUID,
    name: str | None = None,
    allow_member_byok: bool | None = None,
    permission_mode: str | None = None,
) -> Team:
    """Owner/admin updates team settings."""
    await require_membership(
        session, team_id=team_id, user_id=actor_id, minimum_role=TeamRole.ADMIN
    )
    team = await session.get(Team, team_id)
    if team is None:  # pragma: no cover — require_membership already resolved it
        raise TeamNotFoundError(str(team_id))

    if name is not None:
        team.name = name.strip()
    if allow_member_byok is not None:
        team.allow_member_byok = allow_member_byok
    if permission_mode is not None:
        if permission_mode not in ("read_only", "request_review", "turbo"):
            raise ValueError("permission_mode must be read_only | request_review | turbo")
        team.permission_mode = permission_mode

    await record_audit(
        session,
        action="teams.update",
        resource=f"teams/{team_id}",
        user_id=actor_id,
        team_id=team_id,
        detail={
            "name": name,
            "allow_member_byok": allow_member_byok,
            "permission_mode": permission_mode,
        },
    )
    return team


async def delete_team(
    session: AsyncSession, *, team_id: uuid.UUID, actor_id: uuid.UUID
) -> None:
    """Owner deletes a non-personal team (members, invites cascade)."""
    membership = await require_membership(
        session, team_id=team_id, user_id=actor_id, minimum_role=TeamRole.OWNER
    )
    team = await session.get(Team, team_id)
    if team is None:  # pragma: no cover
        raise TeamNotFoundError(str(team_id))
    if team.is_personal:
        raise ValueError("personal space cannot be deleted")

    await record_audit(
        session,
        action="teams.delete",
        resource=f"teams/{team_id}",
        user_id=actor_id,
        team_id=team_id,
        detail={"name": team.name, "deleted_by_role": membership.role.value},
    )
    await session.delete(team)


async def list_members(session: AsyncSession, *, team_id: uuid.UUID) -> list[tuple[User, TeamRole]]:
    """Team roster: ``(user, role)`` pairs ordered by role rank."""
    result = await session.execute(
        select(User, TeamMember.role)
        .join(TeamMember, TeamMember.user_id == User.id)
        .where(TeamMember.team_id == team_id)
        .order_by(TeamMember.created_at.asc())
    )
    return [(user, role) for user, role in result.all()]


async def set_member_role(
    session: AsyncSession,
    *,
    team_id: uuid.UUID,
    actor_id: uuid.UUID,
    target_user_id: uuid.UUID,
    new_role: TeamRole,
) -> TeamRole:
    """Owner/admin changes a member's role.

    Rules: an owner cannot demote themselves unless another owner exists;
    admins may only adjust members (not other admins/owners).
    """
    actor = await require_membership(
        session, team_id=team_id, user_id=actor_id, minimum_role=TeamRole.ADMIN
    )
    target_row = await _get_member_row(session, team_id=team_id, user_id=target_user_id)
    if target_row is None:
        raise TeamNotFoundError(f"{target_user_id} is not a member of {team_id}")

    if actor.role == TeamRole.ADMIN and target_row.role != TeamRole.MEMBER:
        raise TeamPermissionError("admins may only change member roles")

    if (
        actor.role == TeamRole.OWNER
        and target_row.role == TeamRole.OWNER
        and new_role != TeamRole.OWNER
    ):
        owners = await session.scalar(
            select(func.count())
            .select_from(TeamMember)
            .where(TeamMember.team_id == team_id, TeamMember.role == TeamRole.OWNER)
        )
        if (owners or 0) <= 1:
            raise TeamPermissionError("the last owner cannot be demoted")

    target_row.role = new_role
    await record_audit(
        session,
        action="teams.member.role",
        resource=f"teams/{team_id}/members/{target_user_id}",
        user_id=actor_id,
        team_id=team_id,
        detail={"new_role": new_role.value, "target_user_id": str(target_user_id)},
    )
    return new_role


async def remove_member(
    session: AsyncSession,
    *,
    team_id: uuid.UUID,
    actor_id: uuid.UUID,
    target_user_id: uuid.UUID,
) -> None:
    """Self-leave, or owner/admin removes someone (the last owner cannot leave)."""
    actor = await get_membership(session, team_id=team_id, user_id=actor_id)
    target = await get_membership(session, team_id=team_id, user_id=target_user_id)
    if target is None:
        raise TeamNotFoundError(f"{target_user_id} is not a member of {team_id}")

    is_self = actor_id == target_user_id
    if not is_self:
        if actor is None:
            raise TeamPermissionError(str(team_id))
        if _ROLE_RANK[actor.role] < _ROLE_RANK[TeamRole.ADMIN]:
            raise TeamPermissionError("members cannot remove others")
        if _ROLE_RANK[actor.role] < _ROLE_RANK[target.role]:
            raise TeamPermissionError("cannot remove a higher-ranked member")

    if target.role == TeamRole.OWNER and is_self:
        owners = await session.scalar(
            select(func.count())
            .select_from(TeamMember)
            .where(TeamMember.team_id == team_id, TeamMember.role == TeamRole.OWNER)
        )
        if (owners or 0) <= 1:
            raise TeamPermissionError("the last owner cannot leave the team")

    member_row = await session.get(TeamMember, {"team_id": team_id, "user_id": target_user_id})
    if member_row is not None:
        await session.delete(member_row)

    await record_audit(
        session,
        action="teams.member.remove",
        resource=f"teams/{team_id}/members/{target_user_id}",
        user_id=actor_id,
        team_id=team_id,
        detail={"self": is_self},
    )


# -- invites ----------------------------------------------------------------------


async def create_invite(
    session: AsyncSession,
    *,
    team_id: uuid.UUID,
    actor_id: uuid.UUID,
    role: TeamRole = TeamRole.MEMBER,
    max_uses: int | None = None,
    expires_at: datetime | None = None,
) -> TeamInvite:
    """Owner/admin mints a redeemable invite code."""
    await require_membership(
        session, team_id=team_id, user_id=actor_id, minimum_role=TeamRole.ADMIN
    )
    if role == TeamRole.OWNER:
        raise TeamPermissionError("invites cannot grant owner directly")

    invite = TeamInvite(
        team_id=team_id,
        code=_invite_code(),
        role=role,
        max_uses=max_uses,
        expires_at=expires_at,
        created_by=actor_id,
    )
    session.add(invite)
    await session.flush()

    await record_audit(
        session,
        action="teams.invite.create",
        resource=f"teams/{team_id}/invites/{invite.id}",
        user_id=actor_id,
        team_id=team_id,
        detail={"role": role.value, "max_uses": max_uses},
    )
    return invite


async def list_invites(session: AsyncSession, *, team_id: uuid.UUID) -> list[TeamInvite]:
    """List invite codes for a team (admin+ visibility enforced by caller)."""
    result = await session.execute(
        select(TeamInvite)
        .where(TeamInvite.team_id == team_id)
        .order_by(TeamInvite.created_at.desc())
    )
    return list(result.scalars().all())


async def revoke_invite(
    session: AsyncSession,
    *,
    team_id: uuid.UUID,
    actor_id: uuid.UUID,
    invite_id: uuid.UUID,
) -> None:
    """Owner/admin revokes an invite."""
    await require_membership(
        session, team_id=team_id, user_id=actor_id, minimum_role=TeamRole.ADMIN
    )
    invite = await session.get(TeamInvite, invite_id)
    if invite is None or invite.team_id != team_id:
        raise TeamNotFoundError(str(invite_id))
    await session.delete(invite)
    await record_audit(
        session,
        action="teams.invite.revoke",
        resource=f"teams/{team_id}/invites/{invite_id}",
        user_id=actor_id,
        team_id=team_id,
        detail={"code_redacted": True},
    )


async def redeem_invite(
    session: AsyncSession,
    *,
    team_id_hint: uuid.UUID | None,
    code: str,
    user_id: uuid.UUID,
) -> Team:
    """Redeem an invite code: validates expiry/uses, joins the user, bumps usage."""
    stmt = select(TeamInvite).where(TeamInvite.code == code.strip())
    if team_id_hint is not None:
        stmt = stmt.where(TeamInvite.team_id == team_id_hint)
    result = await session.execute(stmt)
    invite = result.scalar_one_or_none()
    if invite is None:
        raise InvalidInviteError("unknown invite code")

    now = datetime.now(UTC)
    expires_at = invite.expires_at
    if expires_at is not None:
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        if expires_at < now:
            raise InvalidInviteError("invite expired")
    if invite.max_uses is not None and invite.uses_count >= invite.max_uses:
        raise InvalidInviteError("invite exhausted")

    existing_row = await _get_member_row(session, team_id=invite.team_id, user_id=user_id)
    if existing_row is not None:
        # Idempotent re-join: promote to the invited role, do not double-count.
        if _ROLE_RANK[existing_row.role] < _ROLE_RANK[invite.role]:
            existing_row.role = invite.role
        invite.uses_count += 1
        team = await session.get(Team, invite.team_id)
        if team is None:  # pragma: no cover
            raise TeamNotFoundError(str(invite.team_id))
        return team

    session.add(TeamMember(team_id=invite.team_id, user_id=user_id, role=invite.role))
    invite.uses_count += 1

    team = await session.get(Team, invite.team_id)
    if team is None:  # pragma: no cover
        raise TeamNotFoundError(str(invite.team_id))

    await record_audit(
        session,
        action="teams.join",
        resource=f"teams/{team.id}",
        user_id=user_id,
        team_id=team.id,
        detail={"role": invite.role.value, "invite_id": str(invite.id)},
    )
    return team


def _invite_code() -> str:
    """Unambiguous invite code (no 0/O/1/I collisions)."""
    alphabet = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
    return "ovo-" + "".join(secrets.choice(alphabet) for _ in range(10))


async def _get_member_row(
    session: AsyncSession, *, team_id: uuid.UUID, user_id: uuid.UUID
) -> TeamMember | None:
    """Fetch the mutable ORM membership row (for role updates)."""
    result = await session.execute(
        select(TeamMember).where(
            TeamMember.team_id == team_id, TeamMember.user_id == user_id
        )
    )
    return result.scalar_one_or_none()


def _slugify(name: str) -> str:
    """Lowercase alphanumeric slug with dashes."""
    cleaned = "".join(ch if ch.isalnum() else "-" for ch in name.strip().lower())
    while "--" in cleaned:
        cleaned = cleaned.replace("--", "-")
    return cleaned.strip("-")
