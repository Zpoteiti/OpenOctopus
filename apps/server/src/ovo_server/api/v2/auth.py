"""Auth endpoints: register (with automatic Personal Space), login, me."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, status

from ovo_server.api.deps import AppCtx, Ctx
from ovo_server.api.schemas import AuthResponse, LoginRequest, RegisterRequest, UserOut
from ovo_server.models import User
from ovo_server.services.auth_service import (
    RegistrationConflictError,
    authenticate_user,
    register_user,
)

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/register", response_model=AuthResponse, status_code=status.HTTP_201_CREATED)
async def register(payload: RegisterRequest, ctx: AppCtx) -> AuthResponse:
    """Create the account + personal space atomically; returns a JWT."""
    async with ctx.database.session() as session:
        try:
            result = await register_user(
                session,
                ctx.settings,
                email=payload.email,
                password=payload.password,
                display_name=payload.display_name,
            )
        except RegistrationConflictError:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail="email already registered"
            ) from None
        await session.commit()

    return AuthResponse(
        access_token=result.access_token,
        user=UserOut(
            id=result.user.id,
            email=result.user.email,
            display_name=result.user.display_name,
            is_platform_admin=result.user.is_platform_admin,
        ),
    )


@router.post("/login", response_model=AuthResponse)
async def login(payload: LoginRequest, ctx: AppCtx) -> AuthResponse:
    """Verify credentials; returns a JWT."""
    async with ctx.database.session() as session:
        try:
            user, token = await authenticate_user(
                session, ctx.settings, email=payload.email, password=payload.password
            )
        except LookupError:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid credentials"
            ) from None
        except PermissionError:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid credentials"
            ) from None
        await session.commit()

    return AuthResponse(
        access_token=token,
        user=UserOut(
            id=user.id,
            email=user.email,
            display_name=user.display_name,
            is_platform_admin=user.is_platform_admin,
        ),
    )


@router.get("/me", response_model=UserOut)
async def me(ctx: Ctx) -> UserOut:
    """The authenticated user's own profile."""
    async with ctx.database.session() as session:
        user = await session.get(User, ctx.user.user_id)
        if user is None:  # pragma: no cover — token resolved from the DB
            raise HTTPException(status_code=401, detail="user not found")
        await session.commit()

    return UserOut(
        id=user.id,
        email=user.email,
        display_name=user.display_name,
        is_platform_admin=user.is_platform_admin,
    )
