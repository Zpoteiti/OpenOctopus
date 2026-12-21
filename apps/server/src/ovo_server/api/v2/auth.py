"""Auth endpoints: register (with automatic Personal Space), login, me."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, status

from ovo_server.api.deps import AppCtx, Ctx
from ovo_server.api.schemas import (
    AuthResponse,
    DeleteAccountRequest,
    LoginRequest,
    OwnedResourcesOut,
    RegisterRequest,
    UserOut,
    UserPreferencesUpdateRequest,
)
from ovo_server.models import User
from ovo_server.services.account_service import (
    UnresolvedResourcesError,
    delete_account_with_dispositions,
    list_owned_resources,
)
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
        enable_native_search=bool(user.enable_native_search),
    )


@router.patch("/me/preferences", response_model=UserOut)
async def update_my_preferences(payload: UserPreferencesUpdateRequest, ctx: Ctx) -> UserOut:
    """Update the caller's personal preferences (e.g. native SearXNG toggle)."""
    async with ctx.database.session() as session:
        user = await session.get(User, ctx.user.user_id)
        if user is None:
            raise HTTPException(status_code=404, detail="user not found")
        if payload.enable_native_search is not None:
            user.enable_native_search = payload.enable_native_search
        await session.flush()
        out = UserOut(
            id=user.id,
            email=user.email,
            display_name=user.display_name,
            is_platform_admin=user.is_platform_admin,
            enable_native_search=bool(user.enable_native_search),
        )
        await session.commit()
    return out


@router.get("/me/owned-resources", response_model=OwnedResourcesOut)
async def get_my_owned_resources(ctx: Ctx) -> OwnedResourcesOut:
    """List owned devices/workspaces that must be disposed before deletion."""
    async with ctx.database.session() as session:
        data = await list_owned_resources(session, user_id=ctx.user.user_id)
    return OwnedResourcesOut(**data)


@router.post("/me/delete", status_code=status.HTTP_204_NO_CONTENT)
async def delete_my_account(payload: DeleteAccountRequest, ctx: Ctx) -> None:
    """Zero-orphan account deletion: transfer or delete every owned resource first."""
    async with ctx.database.session() as session:
        try:
            await delete_account_with_dispositions(
                session,
                user_id=ctx.user.user_id,
                password=payload.password,
                device_dispositions=payload.device_dispositions,
                workspace_dispositions=payload.workspace_dispositions,
            )
        except PermissionError:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid credentials"
            ) from None
        except UnresolvedResourcesError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": "unresolved_resources",
                    "message": str(exc),
                    "unresolved_devices": exc.unresolved_devices,
                    "unresolved_workspaces": exc.unresolved_workspaces,
                },
            ) from None
        await session.commit()
