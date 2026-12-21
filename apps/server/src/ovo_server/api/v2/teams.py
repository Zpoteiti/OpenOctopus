"""Team endpoints: CRUD, membership, invites, join-by-code, personal space.

Isolation convention: unknown team -> 404; known team but caller not a member
(or insufficient role) -> 403. Never leaks cross-tenant data.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status

from ovo_server.api.deps import Ctx, require_team_member
from ovo_server.api.schemas import (
    InviteCreateRequest,
    InviteOut,
    JoinTeamRequest,
    SetMemberRoleRequest,
    TeamCreateRequest,
    TeamMemberOut,
    TeamOut,
    TeamUpdateRequest,
)
from ovo_server.models import Team, TeamRole, User
from ovo_server.services.team_service import (
    InvalidInviteError,
    TeamNotFoundError,
    TeamPermissionError,
    create_invite,
    create_team,
    delete_team,
    get_membership,
    get_personal_team,
    list_invites,
    list_members,
    list_user_teams,
    redeem_invite,
    remove_member,
    rename_team,
    revoke_invite,
    set_member_role,
)

router = APIRouter(prefix="/teams", tags=["teams"])

AdminGate = Annotated[TeamRole, Depends(require_team_member(TeamRole.ADMIN))]
OwnerGate = Annotated[TeamRole, Depends(require_team_member(TeamRole.OWNER))]


def _team_out(team: Team) -> TeamOut:
    return TeamOut(
        id=team.id,
        name=team.name,
        slug=team.slug,
        is_personal=team.is_personal,
        allow_member_byok=team.allow_member_byok,
        permission_mode=team.permission_mode,
        created_at=team.created_at,
        enable_native_search=bool(team.enable_native_search),
        searxng_url=team.searxng_url,
        share_org_models=bool(team.share_org_models),
    )


@router.get("", response_model=list[TeamOut])
async def list_teams(ctx: Ctx) -> list[TeamOut]:
    """Every team the caller belongs to (personal space included)."""
    async with ctx.database.session() as session:
        teams = await list_user_teams(session, user_id=ctx.user.user_id)
        out = [_team_out(t) for t in teams]
        await session.commit()
    return out


@router.post("", response_model=TeamOut, status_code=status.HTTP_201_CREATED)
async def create_team_endpoint(payload: TeamCreateRequest, ctx: Ctx) -> TeamOut:
    """Create a real organization; the caller becomes its owner."""
    from sqlalchemy import select

    from ovo_server.models import InstanceTrialPolicy

    async with ctx.database.session() as session:
        policy = (
            await session.execute(select(InstanceTrialPolicy).limit(1))
        ).scalar_one_or_none()
        allow_creation = (
            policy.allow_user_org_creation
            if policy is not None
            else ctx.settings.allow_user_org_creation
        )
        if not allow_creation and not ctx.user.is_platform_admin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="organization creation is disabled by administrator",
            )
        try:
            team = await create_team(
                session,
                creator_id=ctx.user.user_id,
                name=payload.name,
                slug=payload.slug,
                allow_member_byok=payload.allow_member_byok,
                permission_mode=payload.permission_mode,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        await session.commit()
    return _team_out(team)


@router.get("/me/space", response_model=TeamOut)
async def my_personal_space(ctx: Ctx) -> TeamOut:
    """The caller's automatic Personal Space (``is_personal=True`` team)."""
    async with ctx.database.session() as session:
        team = await get_personal_team(session, user_id=ctx.user.user_id)
        await session.commit()
    if team is None:  # pragma: no cover — created at registration
        raise HTTPException(status_code=404, detail="personal space not found")
    return _team_out(team)


@router.post("/join", response_model=TeamOut)
async def join_team(payload: JoinTeamRequest, ctx: Ctx) -> TeamOut:
    """Redeem an invite code to join a team."""
    async with ctx.database.session() as session:
        try:
            team = await redeem_invite(
                session, team_id_hint=None, code=payload.code, user_id=ctx.user.user_id
            )
        except InvalidInviteError as exc:
            raise HTTPException(status_code=410, detail=str(exc)) from None
        await session.commit()
    return _team_out(team)


@router.get("/{team_id}", response_model=TeamOut)
async def get_team(ctx: Ctx, team_id: uuid.UUID) -> TeamOut:
    """Team detail (member-only)."""
    async with ctx.database.session() as session:
        team = await session.get(Team, team_id)
        if team is None:
            raise HTTPException(status_code=404, detail="team not found")
        membership = await get_membership(session, team_id=team_id, user_id=ctx.user.user_id)
        if membership is None:
            raise HTTPException(status_code=403, detail="not a team member")
        out = _team_out(team)
        await session.commit()
    return out


@router.patch("/{team_id}", response_model=TeamOut)
async def update_team(
    ctx: Ctx,
    team_id: uuid.UUID,
    payload: TeamUpdateRequest,
    _gate: AdminGate,
) -> TeamOut:
    """Owner/admin updates team settings."""
    async with ctx.database.session() as session:
        try:
            team = await rename_team(
                session,
                team_id=team_id,
                actor_id=ctx.user.user_id,
                name=payload.name,
                allow_member_byok=payload.allow_member_byok,
                permission_mode=payload.permission_mode,
            )
            if payload.enable_native_search is not None:
                team.enable_native_search = payload.enable_native_search
            if payload.searxng_url is not None:
                team.searxng_url = payload.searxng_url.strip() or None
            if payload.share_org_models is not None:
                team.share_org_models = payload.share_org_models
        except TeamPermissionError:
            raise HTTPException(status_code=403, detail="insufficient team role") from None
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        await session.commit()
    return _team_out(team)


@router.delete("/{team_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_team_endpoint(
    ctx: Ctx,
    team_id: uuid.UUID,
    _gate: OwnerGate,
) -> None:
    """Owner deletes a non-personal team."""
    async with ctx.database.session() as session:
        try:
            await delete_team(session, team_id=team_id, actor_id=ctx.user.user_id)
        except TeamPermissionError:
            raise HTTPException(status_code=403, detail="insufficient team role") from None
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        await session.commit()


# -- members ------------------------------------------------------------------------


@router.get("/{team_id}/members", response_model=list[TeamMemberOut])
async def list_team_members(
    ctx: Ctx,
    team_id: uuid.UUID,
    _gate: AdminGate,
) -> list[TeamMemberOut]:
    """Team roster with roles."""
    async with ctx.database.session() as session:
        rows = await list_members(session, team_id=team_id)
        out = [
            TeamMemberOut(
                user_id=user.id,
                email=user.email,
                display_name=user.display_name,
                role=role.value,
            )
            for user, role in rows
        ]
        await session.commit()
    return out


@router.patch("/{team_id}/members/{user_id}", response_model=TeamMemberOut)
async def change_member_role(
    ctx: Ctx,
    team_id: uuid.UUID,
    user_id: uuid.UUID,
    payload: SetMemberRoleRequest,
    _gate: AdminGate,
) -> TeamMemberOut:
    """Owner/admin changes a member's role."""
    async with ctx.database.session() as session:
        try:
            role = await set_member_role(
                session,
                team_id=team_id,
                actor_id=ctx.user.user_id,
                target_user_id=user_id,
                new_role=TeamRole(payload.role),
            )
            target = await session.get(User, user_id)
        except TeamPermissionError:
            raise HTTPException(status_code=403, detail="insufficient team role") from None
        except TeamNotFoundError:
            raise HTTPException(status_code=404, detail="member not found") from None
        await session.commit()

    return TeamMemberOut(
        user_id=user_id,
        email=target.email if target else "",
        display_name=target.display_name if target else "",
        role=role.value,
    )


@router.delete("/{team_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_team_member(
    ctx: Ctx,
    team_id: uuid.UUID,
    user_id: uuid.UUID,
) -> None:
    """Self-leave, or owner/admin removes a member."""
    async with ctx.database.session() as session:
        try:
            await remove_member(
                session, team_id=team_id, actor_id=ctx.user.user_id, target_user_id=user_id
            )
        except TeamPermissionError:
            raise HTTPException(status_code=403, detail="insufficient team role") from None
        except TeamNotFoundError:
            raise HTTPException(status_code=404, detail="member not found") from None
        await session.commit()


# -- invites ------------------------------------------------------------------------


@router.get("/{team_id}/invites", response_model=list[InviteOut])
async def list_team_invites(
    ctx: Ctx,
    team_id: uuid.UUID,
    _gate: AdminGate,
) -> list[InviteOut]:
    """Active invite codes for the team (admin+)."""
    async with ctx.database.session() as session:
        invites = await list_invites(session, team_id=team_id)
        out = [
            InviteOut(
                id=i.id,
                team_id=i.team_id,
                code=i.code,
                role=i.role.value,
                max_uses=i.max_uses,
                uses_count=i.uses_count,
                expires_at=i.expires_at,
                created_at=i.created_at,
            )
            for i in invites
        ]
        await session.commit()
    return out


@router.post("/{team_id}/invites", response_model=InviteOut, status_code=status.HTTP_201_CREATED)
async def create_team_invite(
    ctx: Ctx,
    team_id: uuid.UUID,
    payload: InviteCreateRequest,
    _gate: AdminGate,
) -> InviteOut:
    """Mint an invite code granting ``role`` (admin or member)."""
    async with ctx.database.session() as session:
        try:
            invite = await create_invite(
                session,
                team_id=team_id,
                actor_id=ctx.user.user_id,
                role=TeamRole(payload.role),
                max_uses=payload.max_uses,
                expires_at=payload.expires_at,
            )
        except TeamPermissionError:
            raise HTTPException(status_code=403, detail="insufficient team role") from None
        await session.commit()

    return InviteOut(
        id=invite.id,
        team_id=invite.team_id,
        code=invite.code,
        role=invite.role.value,
        max_uses=invite.max_uses,
        uses_count=invite.uses_count,
        expires_at=invite.expires_at,
        created_at=invite.created_at,
    )


@router.delete("/{team_id}/invites/{invite_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_team_invite(
    ctx: Ctx,
    team_id: uuid.UUID,
    invite_id: uuid.UUID,
    _gate: AdminGate,
) -> None:
    """Revoke an invite code (admin+)."""
    async with ctx.database.session() as session:
        try:
            await revoke_invite(
                session, team_id=team_id, actor_id=ctx.user.user_id, invite_id=invite_id
            )
        except TeamPermissionError:
            raise HTTPException(status_code=403, detail="insufficient team role") from None
        await session.commit()
