"""Auth service: registration (with automatic Personal Space), login, PATs.

Registration is transactional: one user, one personal team
(``is_personal=True``), one owner membership — created together or not at all.
The first registered user becomes the platform administrator (bootstrap).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ovo_server.core.config import Settings
from ovo_server.core.security import (
    create_access_token,
    generate_pat,
    hash_password,
    hash_token,
)
from ovo_server.models import ApiToken, Team, TeamMember, TeamRole, User
from ovo_server.services.audit import record_audit


@dataclass(frozen=True)
class AuthenticatedUser:
    """The resolved identity behind a request (JWT or PAT)."""

    user_id: uuid.UUID
    email: str
    display_name: str
    is_platform_admin: bool


@dataclass(frozen=True)
class RegistrationResult:
    """Outcome of a successful registration."""

    user: User
    personal_team: Team
    access_token: str


class RegistrationConflictError(Exception):
    """Raised when the email is already registered."""


async def register_user(
    session: AsyncSession,
    settings: Settings,
    *,
    email: str,
    password: str,
    display_name: str,
    email_verified: bool = False,
) -> RegistrationResult:
    """Create user + personal space atomically; returns the user and a JWT."""
    email_normalized = email.strip().lower()

    existing = await session.execute(select(User.id).where(User.email == email_normalized))
    if existing.scalar_one_or_none() is not None:
        raise RegistrationConflictError(email_normalized)

    # Bootstrap: the very first user in the instance becomes platform admin.
    user_count = await session.scalar(select(func.count()).select_from(User))
    is_first_user = (user_count or 0) == 0

    user = User(
        email=email_normalized,
        password_hash=hash_password(password),
        display_name=display_name.strip(),
        is_platform_admin=is_first_user,
        email_verified=email_verified,
    )
    session.add(user)
    await session.flush()  # assign user.id

    personal_team = Team(
        name=f"{display_name.strip()}'s space",
        slug=f"personal-{uuid.uuid4().hex[:12]}",
        is_personal=True,
    )
    session.add(personal_team)
    await session.flush()

    session.add(TeamMember(team_id=personal_team.id, user_id=user.id, role=TeamRole.OWNER))

    from ovo_server.services import session_service

    await session_service.get_or_create_main_session(
        session, user_id=user.id, fallback_team_id=personal_team.id
    )

    await record_audit(
        session,
        action="auth.register",
        resource=f"users/{user.id}",
        user_id=user.id,
        team_id=personal_team.id,
        detail={"email": email_normalized, "personal_space": True},
    )

    access_token = create_access_token(
        user.id, user.email, settings, token_version=user.token_version
    )
    return RegistrationResult(user=user, personal_team=personal_team, access_token=access_token)


async def authenticate_user(
    session: AsyncSession,
    settings: Settings,
    *,
    email: str,
    password: str,
) -> tuple[User, str]:
    """Verify credentials; returns ``(user, access_token)``.

    Raises ``LookupError`` when the email is unknown, ``PermissionError`` on
    a bad password (callers map both to 401).
    """
    from ovo_server.core.security import verify_password

    email_normalized = email.strip().lower()
    user = await _get_user_by_email(session, email_normalized)
    if user is None:
        raise LookupError(email_normalized)
    if not verify_password(user.password_hash, password):
        raise PermissionError(email_normalized)

    await record_audit(
        session,
        action="auth.login",
        resource=f"users/{user.id}",
        user_id=user.id,
        detail={"method": "password"},
    )
    return user, create_access_token(
        user.id, user.email, settings, token_version=user.token_version
    )


async def _get_user_by_email(session: AsyncSession, email: str) -> User | None:
    result = await session.execute(select(User).where(User.email == email))
    return result.scalar_one_or_none()


# -- personal access tokens ------------------------------------------------------


@dataclass(frozen=True)
class CreatedPat:
    """A PAT at creation time: the plaintext is shown exactly once."""

    token_id: uuid.UUID
    name: str
    plaintext: str
    expires_at: datetime | None


async def create_pat(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    name: str,
    expires_at: datetime | None = None,
) -> CreatedPat:
    """Issue a new PAT; only its SHA-256 hash is persisted."""
    plaintext, token_hash = generate_pat("ovo_pat_")
    token = ApiToken(
        user_id=user_id,
        name=name.strip(),
        token_hash=token_hash,
        expires_at=expires_at,
    )
    session.add(token)
    await session.flush()

    await record_audit(
        session,
        action="tokens.create",
        resource=f"api_tokens/{token.id}",
        user_id=user_id,
        detail={"name": token.name, "prefix": "ovo_pat_"},
    )
    return CreatedPat(
        token_id=token.id,
        name=token.name,
        plaintext=plaintext,
        expires_at=expires_at,
    )


async def list_pats(session: AsyncSession, *, user_id: uuid.UUID) -> list[ApiToken]:
    """List the user's PAT metadata (never the plaintext — it is not stored)."""
    result = await session.execute(
        select(ApiToken)
        .where(ApiToken.user_id == user_id)
        .order_by(ApiToken.created_at.desc())
    )
    return list(result.scalars().all())


async def delete_pat(session: AsyncSession, *, user_id: uuid.UUID, token_id: uuid.UUID) -> bool:
    """Delete a PAT owned by the user; returns False when not found."""
    token = await session.get(ApiToken, token_id)
    if token is None or token.user_id != user_id:
        return False
    await session.delete(token)
    await record_audit(
        session,
        action="tokens.revoke",
        resource=f"api_tokens/{token_id}",
        user_id=user_id,
        detail={"name": token.name},
    )
    return True


async def resolve_pat(session: AsyncSession, plaintext: str) -> User | None:
    """Resolve a PAT to its user; returns None when unknown/expired."""
    token_hash = hash_token(plaintext)
    result = await session.execute(select(ApiToken).where(ApiToken.token_hash == token_hash))
    token = result.scalar_one_or_none()
    if token is None:
        return None
    now = datetime.now(UTC)
    expires_at = token.expires_at
    if expires_at is not None:
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        if expires_at < now:
            return None
    token.last_used_at = now
    return await session.get(User, token.user_id)
