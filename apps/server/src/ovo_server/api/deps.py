"""Shared FastAPI dependencies: authentication and team ACL gates.

Authentication accepts either form:
- ``Authorization: Bearer <jwt>``            — interactive sessions
- ``Authorization: Bearer ovo_pat_...``      — headless clients / CI / webhooks

Both resolve to an ``AuthenticatedUser``; team gates additionally verify
membership and minimum role, mapping service errors to 403/404.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus
from ovo_server.core.security import decode_access_token
from ovo_server.models import Team, TeamRole, User
from ovo_server.services.auth_service import AuthenticatedUser, resolve_pat
from ovo_server.services.team_service import (
    TeamMembership,
    TeamNotFoundError,
    TeamPermissionError,
    get_membership,
    require_membership,
)


@dataclass(frozen=True)
class RequestContext:
    """Per-request handles assembled by the dependency graph."""

    settings: Settings
    database: Database
    bus: NatsBus
    user: AuthenticatedUser

    def session(self) -> AsyncSession:
        return self.database.session()


@dataclass(frozen=True)
class AppContext:
    """Settings + database for public (unauthenticated) endpoints."""

    settings: Settings
    database: Database
    bus: NatsBus

    def session(self) -> AsyncSession:
        return self.database.session()


async def get_app_context(request: Request) -> AppContext:
    """Public-endpoint context: no user resolution, just platform handles."""
    return AppContext(
        settings=request.app.state.settings,
        database=request.app.state.database,
        bus=request.app.state.bus,
    )


AppCtx = Annotated[AppContext, Depends(get_app_context)]


def _bearer_token(request: Request) -> str:
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token = header[7:].strip()
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="empty bearer token")
    return token


async def resolve_identity(
    session: AsyncSession, settings: Settings, token: str
) -> AuthenticatedUser | None:
    """Resolve a JWT or PAT to an authenticated user; None when invalid/expired.

    Shared by the HTTP dependency below and the device WebSocket gateway (which
    cannot use FastAPI header dependencies for its ``?token=`` handshake).
    """
    if token.startswith(settings.pat_prefix):
        user = await resolve_pat(session, token)
        # PATs bypass the JWT ``tv`` check: a password reset deletes every
        # ApiToken row for the user, so stale PATs fail by absence anyway.
    else:
        try:
            claims = decode_access_token(token, settings)
        except Exception:  # noqa: BLE001 — expired/malformed/tampered
            return None
        if claims.get("type") != "access":
            return None
        subject = claims.get("sub")
        if not subject:
            return None
        try:
            subject_uuid = uuid.UUID(str(subject))
        except (ValueError, TypeError):
            return None
        user = await session.get(User, subject_uuid)
        if user is not None and int(claims.get("tv", 0)) != int(user.token_version):
            # Step 7: password reset bumped ``token_version`` — revoke this JWT.
            return None

    if user is None:
        return None
    return AuthenticatedUser(
        user_id=user.id,
        email=user.email,
        display_name=user.display_name,
        is_platform_admin=user.is_platform_admin,
    )


async def get_request_context(request: Request) -> RequestContext:
    """Resolve JWT or PAT into an authenticated request context."""
    settings: Settings = request.app.state.settings
    database: Database = request.app.state.database
    token = _bearer_token(request)

    async with database.session() as session:
        user = await resolve_identity(session, settings, token)
        if user is None:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid token")

        return RequestContext(
            settings=settings,
            database=database,
            bus=request.app.state.bus,
            user=user,
        )


Ctx = Annotated[RequestContext, Depends(get_request_context)]


async def _gate_team(
    ctx: Ctx, team_id: uuid.UUID, minimum_role: TeamRole | None
) -> TeamMembership:
    """Shared membership gate: 404 unknown team, 403 missing role."""
    async with ctx.database.session() as session:
        team = await session.get(Team, team_id)
        if team is None:
            raise HTTPException(status_code=404, detail="team not found")
        try:
            return await require_membership(
                session, team_id=team_id, user_id=ctx.user.user_id, minimum_role=minimum_role
            )
        except TeamNotFoundError:  # pragma: no cover — resolved above
            raise HTTPException(status_code=404, detail="team not found") from None
        except TeamPermissionError:
            raise HTTPException(status_code=403, detail="insufficient team role") from None


def require_team_member(minimum_role: TeamRole | None = None) -> Callable[..., object]:
    """Dependency factory gating on the ``{team_id}`` path + role hierarchy.

    Usage in routers::

        @router.get("/teams/{team_id}/...")
        async def handler(ctx: Ctx, team_id: uuid.UUID,
                          membership: TeamMembership = Depends(require_team_member(TeamRole.ADMIN)):
    """

    async def dependency(ctx: Ctx, team_id: uuid.UUID) -> TeamMembership:
        return await _gate_team(ctx, team_id, minimum_role)

    return dependency


async def require_any_member(ctx: Ctx, team_id: uuid.UUID) -> TeamMembership:
    """Dependency for member-only access (no minimum role above member)."""
    async with ctx.database.session() as session:
        team = await session.get(Team, team_id)
        if team is None:
            raise HTTPException(status_code=404, detail="team not found")
        membership = await get_membership(session, team_id=team_id, user_id=ctx.user.user_id)
        if membership is None:
            raise HTTPException(status_code=403, detail="not a team member")
    return membership


AnyMember = Annotated[TeamMembership, Depends(require_any_member)]


async def require_platform_admin(ctx: Ctx) -> AuthenticatedUser:
    """Gate for instance-level administration endpoints."""
    if not ctx.user.is_platform_admin:
        raise HTTPException(status_code=403, detail="platform admin required")
    return ctx.user
