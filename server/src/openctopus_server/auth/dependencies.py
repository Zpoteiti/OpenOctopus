from collections.abc import Awaitable, Callable
from uuid import UUID

from fastapi import Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.auth.cookies import COOKIE_NAME
from openctopus_server.auth.jwt import verify_jwt
from openctopus_server.db.engine import get_engine
from openctopus_server.db.models import User
from openctopus_server.db.session import get_db
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import AuthError
from openctopus_server.services.user_api_tokens import PAT_PREFIX, authenticate_pat


async def _presented_token(request: Request) -> str | None:
    token = request.cookies.get(COOKIE_NAME)
    if token:
        return token
    auth_header = request.headers.get("Authorization", "")
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:]
    return None


async def get_current_user_id(request: Request, db: AsyncSession = Depends(get_db)) -> UUID:
    token = await _presented_token(request)
    if not token:
        raise AuthError(ErrorCode.AUTH_UNAUTHORIZED, "Not authenticated")
    if token.startswith(PAT_PREFIX):
        pat = await authenticate_pat(db, token)
        if pat is None:
            raise AuthError(ErrorCode.AUTH_UNAUTHORIZED, "Invalid or expired token")
        request.state.token_scopes = list(pat.scopes)
        return pat.user_id
    return verify_jwt(token)


async def get_current_user(
    user_id: UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
) -> User:
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if user is None:
        raise AuthError(ErrorCode.AUTH_UNAUTHORIZED, "User not found")
    return user


async def get_current_user_short(
    user_id: UUID = Depends(get_current_user_id),
) -> User:
    """Authenticate user using a short-lived DB session released before the route runs."""
    async with AsyncSession(get_engine(), expire_on_commit=False) as db:
        result = await db.execute(select(User).where(User.id == user_id))
        user = result.scalar_one_or_none()
    if user is None:
        raise AuthError(ErrorCode.AUTH_UNAUTHORIZED, "User not found")
    return user


async def get_optional_current_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> User | None:
    """Return the authenticated user when valid credentials are present.

    Unlike ``get_current_user`` this never rejects anonymous callers; a missing
    or invalid token is treated as anonymous. Used by endpoints that serve both
    signed-in users and the public, such as anonymous verification resend.
    """
    token = await _presented_token(request)
    if not token:
        return None
    if token.startswith(PAT_PREFIX):
        pat = await authenticate_pat(db, token)
        if pat is None:
            return None
        request.state.token_scopes = list(pat.scopes)
        return await db.scalar(select(User).where(User.id == pat.user_id))
    try:
        user_id = verify_jwt(token)
    except AuthError:
        return None
    return await db.scalar(select(User).where(User.id == user_id))


def require_scope(scope: str) -> Callable[[Request], Awaitable[None]]:
    """Dependency factory enforcing one Personal Access Token scope.

    JWT sessions carry the caller's full account permissions and always pass.
    PATs must have been issued with ``scope``; otherwise the request is
    rejected with ``auth_forbidden``.
    """

    async def _check(request: Request) -> None:
        scopes = getattr(request.state, "token_scopes", None)
        if scopes is None:
            return
        if scope not in scopes:
            raise AuthError(ErrorCode.AUTH_FORBIDDEN, f"Token is missing the '{scope}' scope")

    return _check


def _pat_requires_admin_scope(request: Request) -> bool:
    scopes = getattr(request.state, "token_scopes", None)
    return scopes is not None and "admin" not in scopes


async def require_admin(request: Request, user: User = Depends(get_current_user)) -> User:
    if not user.is_admin:
        raise AuthError(ErrorCode.AUTH_FORBIDDEN, "Admin access required")
    if _pat_requires_admin_scope(request):
        raise AuthError(ErrorCode.AUTH_FORBIDDEN, "Admin scope required")
    return user


async def require_admin_short(
    request: Request, user: User = Depends(get_current_user_short)
) -> User:
    """Require admin using a short-lived DB session released before the route runs."""
    if not user.is_admin:
        raise AuthError(ErrorCode.AUTH_FORBIDDEN, "Admin access required")
    if _pat_requires_admin_scope(request):
        raise AuthError(ErrorCode.AUTH_FORBIDDEN, "Admin scope required")
    return user
