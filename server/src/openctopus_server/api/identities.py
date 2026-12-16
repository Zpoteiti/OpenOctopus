from __future__ import annotations

from typing import cast
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.api.auth import AuthResponse
from openctopus_server.auth.cookies import COOKIE_NAME, set_auth_cookie
from openctopus_server.auth.dependencies import get_current_user
from openctopus_server.auth.jwt import create_jwt
from openctopus_server.channels.types import ExternalChannel
from openctopus_server.config import resolve_public_base_url
from openctopus_server.db.models import User, UserPlatformIdentity
from openctopus_server.db.session import get_db
from openctopus_server.dto.error import ErrorResponse
from openctopus_server.dto.identity import (
    ClaimTokenConsumeRequest,
    ClaimTokenInspectResponse,
    ClaimTokenRegisterRequest,
    PendingOAuthAuthResponse,
    PendingOAuthInspectResponse,
    PendingOAuthLinkRequest,
    PendingOAuthLinkResponse,
    PendingOAuthRegisterRequest,
    PlatformIdentityResponse,
)
from openctopus_server.dto.user import UserResponse
from openctopus_server.errors.exceptions import AuthError
from openctopus_server.services import identities
from openctopus_server.services.identities import (
    ChannelOAuthClient,
    DefaultChannelOAuthClient,
)
from openctopus_server.workspace.service import WorkspaceService, get_workspace_service

router = APIRouter(tags=["Identities"])
_DEFAULT_OAUTH_CLIENT = DefaultChannelOAuthClient()


def get_channel_oauth_client(request: Request) -> ChannelOAuthClient:
    client = getattr(request.app.state, "channel_oauth_client", None)
    return cast(
        ChannelOAuthClient,
        client if client is not None else _DEFAULT_OAUTH_CLIENT,
    )


def _optional_authenticated_user_id(request: Request) -> UUID | None:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.lower().startswith("bearer "):
            token = auth_header[7:]
    if not token:
        return None
    try:
        from openctopus_server.auth.jwt import verify_jwt

        return verify_jwt(token)
    except AuthError:
        return None


def _identity_response(row: UserPlatformIdentity) -> PlatformIdentityResponse:
    return PlatformIdentityResponse(
        platform=cast(ExternalChannel, row.platform),
        platform_user_id=row.platform_user_id,
        platform_username=row.platform_username,
        dm_chat_id=row.dm_chat_id,
        linked_at=row.linked_at,
    )


@router.get("/api/me/identities", response_model=list[PlatformIdentityResponse])
async def list_my_identities(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[PlatformIdentityResponse]:
    user_id = user.id
    rows = await identities.list_user_identities(db, user_id=user_id)
    return [_identity_response(row) for row in rows]


@router.delete(
    "/api/me/identities/{platform}",
    status_code=204,
    response_model=None,
    responses={
        400: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
    },
)
async def delete_my_identity(
    platform: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    user_id = user.id
    await identities.unlink_user_identity(db, user_id=user_id, platform=platform)
    return Response(status_code=204)


@router.get(
    "/api/identities/claim",
    response_model=ClaimTokenInspectResponse,
    responses={
        400: {"model": ErrorResponse},
        410: {"model": ErrorResponse},
    },
)
async def inspect_claim_token(
    token: str = Query(..., min_length=1, max_length=256),
    db: AsyncSession = Depends(get_db),
) -> ClaimTokenInspectResponse:
    inspection = await identities.inspect_claim_token(db, raw_token=token)
    return ClaimTokenInspectResponse(
        platform=inspection.platform,
        platform_username=inspection.platform_username,
        expires_at=inspection.expires_at,
        oauth_configured=inspection.oauth_configured,
        already_linked=inspection.already_linked,
    )


@router.post(
    "/api/identities/claim",
    response_model=PlatformIdentityResponse,
    responses={
        400: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        410: {"model": ErrorResponse},
    },
)
async def consume_claim_token(
    body: ClaimTokenConsumeRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PlatformIdentityResponse:
    user_id = user.id
    row = await identities.consume_claim_token(
        db,
        raw_token=body.token,
        user_id=user_id,
    )
    return _identity_response(row)


@router.post(
    "/api/identities/claim/register",
    response_model=AuthResponse,
    status_code=201,
    responses={
        400: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        410: {"model": ErrorResponse},
    },
)
async def register_with_claim_token(
    body: ClaimTokenRegisterRequest,
    db: AsyncSession = Depends(get_db),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
) -> JSONResponse:
    user = await identities.register_and_claim_token(
        db,
        raw_token=body.token,
        email=body.email,
        password=body.password,
        name=body.name,
        workspace_service=workspace_service,
    )
    token = create_jwt(user.id)
    response = JSONResponse(
        status_code=201,
        content={
            "jwt": token,
            "user": UserResponse.model_validate(user).model_dump(mode="json"),
        },
    )
    set_auth_cookie(response, token)
    return response


@router.get(
    "/api/identities/oauth/pending",
    response_model=PendingOAuthInspectResponse,
    responses={
        400: {"model": ErrorResponse},
        410: {"model": ErrorResponse},
    },
)
async def inspect_pending_oauth(
    token: str = Query(..., min_length=1, max_length=2048),
    db: AsyncSession = Depends(get_db),
) -> PendingOAuthInspectResponse:
    inspection = await identities.inspect_pending_oauth(db, raw_token=token)
    return PendingOAuthInspectResponse(
        platform=inspection.platform,
        platform_username=inspection.platform_username,
        suggested_name=inspection.suggested_name,
        suggested_email=inspection.suggested_email,
        email_exists=inspection.email_exists,
        expires_at=inspection.expires_at,
        already_linked=inspection.already_linked,
        redirect_path=inspection.redirect_path,
    )


@router.post(
    "/api/identities/oauth/complete",
    response_model=PendingOAuthAuthResponse,
    status_code=201,
    responses={
        400: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        410: {"model": ErrorResponse},
    },
)
async def complete_pending_oauth_register(
    body: PendingOAuthRegisterRequest,
    db: AsyncSession = Depends(get_db),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
) -> JSONResponse:
    user, redirect_path = await identities.complete_pending_oauth_register(
        db,
        raw_token=body.token,
        email=body.email,
        name=body.name,
        password=body.password,
        admin_token=body.admin_token,
        workspace_service=workspace_service,
    )
    token = create_jwt(user.id)
    response = JSONResponse(
        status_code=201,
        content={
            "jwt": token,
            "user": UserResponse.model_validate(user).model_dump(mode="json"),
            "redirect_path": redirect_path,
        },
    )
    set_auth_cookie(response, token)
    return response


@router.post(
    "/api/identities/oauth/link",
    response_model=PendingOAuthLinkResponse,
    responses={
        400: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        410: {"model": ErrorResponse},
    },
)
async def complete_pending_oauth_link(
    body: PendingOAuthLinkRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PendingOAuthLinkResponse:
    user_id = user.id
    row, redirect_path = await identities.complete_pending_oauth_link(
        db,
        raw_token=body.token,
        user_id=user_id,
    )
    return PendingOAuthLinkResponse(
        identity=_identity_response(row),
        redirect_path=redirect_path,
    )


@router.get(
    "/api/channels/{platform}/oauth/start",
    status_code=302,
    response_class=RedirectResponse,
    responses={
        400: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
    },
)
async def start_channel_oauth(
    platform: str,
    request: Request,
    redirect_path: str = Query("/account"),
    db: AsyncSession = Depends(get_db),
) -> RedirectResponse:
    user_id = _optional_authenticated_user_id(request)
    base_url = resolve_public_base_url(str(request.base_url))
    authorize_url = await identities.start_oauth(
        db,
        platform=platform,
        user_id=user_id,
        redirect_path=redirect_path,
        base_url=base_url,
    )
    return RedirectResponse(url=authorize_url, status_code=302)


@router.get(
    "/api/channels/{platform}/oauth/callback",
    status_code=302,
    response_class=RedirectResponse,
    responses={
        400: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        410: {"model": ErrorResponse},
        502: {"model": ErrorResponse},
    },
)
async def complete_channel_oauth(
    platform: str,
    request: Request,
    code: str = Query(..., min_length=1),
    state: str = Query(..., min_length=1),
    db: AsyncSession = Depends(get_db),
    oauth_client: ChannelOAuthClient = Depends(get_channel_oauth_client),
) -> RedirectResponse:
    base_url = resolve_public_base_url(str(request.base_url))
    user, redirect_path, should_set_cookie = await identities.complete_oauth(
        db,
        platform=platform,
        code=code,
        state=state,
        base_url=base_url,
        oauth_client=oauth_client,
    )
    response = RedirectResponse(url=redirect_path, status_code=302)
    if should_set_cookie and user is not None:
        set_auth_cookie(response, create_jwt(user.id))
    return response
