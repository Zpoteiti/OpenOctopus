import logging
from datetime import UTC, datetime

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.auth.cookies import COOKIE_NAME, clear_auth_cookie, set_auth_cookie
from openctopus_server.auth.dependencies import get_optional_current_user
from openctopus_server.auth.jwt import create_jwt
from openctopus_server.auth.password import hash_password_async, verify_password_async
from openctopus_server.config import get_settings, resolve_public_base_url
from openctopus_server.db.models import User
from openctopus_server.db.session import get_db
from openctopus_server.dto.user import UserResponse
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import AuthError
from openctopus_server.services import auth_tokens, identities, users
from openctopus_server.services import email as email_service
from openctopus_server.services.system_config import get_config_view
from openctopus_server.workspace.service import WorkspaceService, get_workspace_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth", tags=["Auth"])


async def _send_email_quietly(to: str, payload: email_service.EmailPayload) -> None:
    try:
        await email_service.send_email(to, payload)
    except Exception:
        logger.warning("Could not send account email", exc_info=True)


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8)
    name: str
    admin_token: str | None = None


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class AuthResponse(BaseModel):
    jwt: str
    user: UserResponse


class OAuthProvidersResponse(BaseModel):
    discord: bool
    slack: bool
    email_enabled: bool = False
    require_email_verification: bool = False


class VerifyEmailRequest(BaseModel):
    token: str = Field(min_length=1, max_length=512)


class EmailActionResponse(BaseModel):
    accepted: bool = True


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class ResendVerificationRequest(BaseModel):
    email: EmailStr | None = None


class ResetPasswordRequest(BaseModel):
    token: str = Field(min_length=1, max_length=512)
    new_password: str = Field(min_length=8)


@router.get("/oauth-providers", response_model=OAuthProvidersResponse)
async def list_oauth_providers(db: AsyncSession = Depends(get_db)) -> OAuthProvidersResponse:
    providers = await identities.get_oauth_providers(db)
    settings = get_settings()
    return OAuthProvidersResponse(
        discord=providers["discord"],
        slack=providers["slack"],
        email_enabled=email_service.email_enabled(),
        require_email_verification=settings.require_email_verification,
    )


@router.post("/register", response_model=AuthResponse, status_code=201)
async def register(
    body: RegisterRequest,
    background: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    workspace: WorkspaceService = Depends(get_workspace_service),
) -> JSONResponse:
    config = await get_config_view(db)
    user = await users.create_user(
        db,
        email=body.email,
        password=body.password,
        name=body.name,
        admin_token=body.admin_token,
    )
    await workspace.write(
        db,
        user_id=user.id,
        path="SOUL.md",
        data=config.default_soul.encode(),
        if_none_match=True,
    )
    settings = get_settings()
    if email_service.email_enabled():
        verification_token = await auth_tokens.issue_token(
            db, user=user, purpose="verify_email", cooldown=False
        )
        if verification_token is not None:
            background.add_task(
                _send_email_quietly,
                user.email,
                email_service.verification_email(
                    resolve_public_base_url(), verification_token
                ),
            )

    token = create_jwt(user.id)
    if settings.require_email_verification:
        # Strong verification: the account exists, but no usable session is
        # issued until the email link is consumed.
        return JSONResponse(
            status_code=201,
            content={
                "jwt": "",
                "user": UserResponse.model_validate(user).model_dump(mode="json"),
            },
        )
    response = JSONResponse(
        status_code=201,
        content={"jwt": token, "user": UserResponse.model_validate(user).model_dump(mode="json")},
    )
    set_auth_cookie(response, token)
    return response


@router.post("/login", response_model=AuthResponse)
async def login(body: LoginRequest, db: AsyncSession = Depends(get_db)) -> JSONResponse:
    user = await users.get_user_by_email(db, body.email)
    if user is None or not await verify_password_async(body.password, user.password_hash):
        raise AuthError(ErrorCode.AUTH_INVALID_CREDENTIALS, "Invalid email or password")
    if get_settings().require_email_verification and user.email_verified_at is None:
        raise AuthError(
            ErrorCode.AUTH_EMAIL_UNVERIFIED,
            "Verify your email before signing in",
        )
    token = create_jwt(user.id)
    response = JSONResponse(
        status_code=200,
        content={"jwt": token, "user": UserResponse.model_validate(user).model_dump(mode="json")},
    )
    set_auth_cookie(response, token)
    return response


@router.post("/logout", status_code=204)
async def logout(request: Request) -> Response:
    supervisor = getattr(request.app.state, "server_mcp_supervisor", None)
    token = request.cookies.get(COOKIE_NAME)
    if token and supervisor and supervisor.connections:
        await supervisor.connections.cancel_browser(token)
    response = Response(status_code=204)
    clear_auth_cookie(response)
    return response


@router.post("/verify-email", response_model=EmailActionResponse)
async def verify_email(
    body: VerifyEmailRequest,
    db: AsyncSession = Depends(get_db),
) -> EmailActionResponse:
    user_id = await auth_tokens.consume_token(
        db, token=body.token, purpose="verify_email"
    )
    if user_id is None:
        raise AuthError(
            ErrorCode.AUTH_EMAIL_TOKEN_INVALID,
            "This verification link is invalid or expired",
        )
    user = await db.get(User, user_id)
    if user is None:
        raise AuthError(
            ErrorCode.AUTH_EMAIL_TOKEN_INVALID,
            "This verification link is invalid or expired",
        )
    if user.email_verified_at is None:
        user.email_verified_at = datetime.now(UTC)
    await db.commit()
    return EmailActionResponse()


@router.post(
    "/resend-verification", response_model=EmailActionResponse, status_code=202
)
async def resend_verification(
    background: BackgroundTasks,
    body: ResendVerificationRequest | None = None,
    user: User | None = Depends(get_optional_current_user),
    db: AsyncSession = Depends(get_db),
) -> EmailActionResponse:
    """Resend the verification email for the signed-in account or an anonymous address.

    Anonymous callers must supply ``email``; the response is always 202 and
    never reveals whether the address exists or is already verified, matching
    the forgot-password enumeration policy. The per-user 60-second resend
    cooldown bounds bursts for both flows.
    """
    if not email_service.email_enabled():
        return EmailActionResponse()
    if user is None:
        if body is None or body.email is None:
            raise AuthError(
                ErrorCode.AUTH_UNAUTHORIZED,
                "Email is required when not signed in",
            )
        user = await users.get_user_by_email(db, body.email)
    if user is None or user.email_verified_at is not None:
        return EmailActionResponse()
    token = await auth_tokens.issue_token(db, user=user, purpose="verify_email")
    if token is not None:
        background.add_task(
            _send_email_quietly,
            user.email,
            email_service.verification_email(resolve_public_base_url(), token),
        )
    return EmailActionResponse()


@router.post(
    "/forgot-password", response_model=EmailActionResponse, status_code=202
)
async def forgot_password(
    body: ForgotPasswordRequest,
    background: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
) -> EmailActionResponse:
    # Always accepted: the response must not reveal whether the email exists.
    if email_service.email_enabled():
        user = await users.get_user_by_email(db, body.email)
        if user is not None:
            token = await auth_tokens.issue_token(
                db, user=user, purpose="reset_password"
            )
            if token is not None:
                background.add_task(
                    _send_email_quietly,
                    user.email,
                    email_service.password_reset_email(
                        resolve_public_base_url(), token
                    ),
                )
    return EmailActionResponse()


@router.post("/reset-password", status_code=204)
async def reset_password(
    body: ResetPasswordRequest,
    db: AsyncSession = Depends(get_db),
) -> Response:
    user_id = await auth_tokens.consume_token(
        db, token=body.token, purpose="reset_password"
    )
    if user_id is None:
        raise AuthError(
            ErrorCode.AUTH_EMAIL_TOKEN_INVALID,
            "This reset link is invalid or expired",
        )
    user = await db.get(User, user_id)
    if user is None:
        raise AuthError(
            ErrorCode.AUTH_EMAIL_TOKEN_INVALID,
            "This reset link is invalid or expired",
        )
    user.password_hash = await hash_password_async(body.new_password)
    await auth_tokens.invalidate_tokens(db, user_id=user.id, purpose="reset_password")
    await db.commit()
    return Response(status_code=204)
