"""Auth endpoints: register/login/me, OAuth login (safe email linking),
email verification, and SMTP password reset with token_version revocation.

Step 7 security rules:

- Google login auto-links ONLY when the provider email is verified; any
  unverified/missing email (or Discord) NEVER auto-merges — it mints a
  short-lived ``oauth_pending`` token and asks the user to confirm the email.
- Linking into an EXISTING account always requires an emailed ownership
  verification (``oauth_email_link``); it never merges immediately.
- Password reset consumes its token atomically, bumps ``token_version``
  (instantly revoking every JWT) and deletes all PAT rows.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ovo_server.api.deps import AppCtx, Ctx
from ovo_server.api.schemas import (
    AuthResponse,
    ChangeEmailRequest,
    ChangePasswordRequest,
    DeleteAccountRequest,
    ForgotPasswordRequest,
    LoginRequest,
    OAuthCodeRequest,
    OAuthCompleteEmailRequest,
    OAuthStartOut,
    OAuthVerifyLinkRequest,
    OwnedResourcesOut,
    RegisterRequest,
    ResetPasswordRequest,
    SendChangeEmailCodeRequest,
    SendRegisterCodeRequest,
    SendRegisterCodeResponse,
    UserOut,
    UserPreferencesUpdateRequest,
    UserUpdateRequest,
    VerifyEmailRequest,
)
from ovo_server.core.config import Settings
from ovo_server.core.security import (
    create_access_token,
    hash_password,
    hash_token,
    verify_password,
)
from ovo_server.models import (
    ApiToken,
    AuthActionToken,
    OAuthIdentity,
    Team,
    TeamMember,
    TeamRole,
    User,
)
from ovo_server.services import oauth_service
from ovo_server.services.account_service import (
    UnresolvedResourcesError,
    delete_account_with_dispositions,
    list_owned_resources,
)
from ovo_server.services.audit import record_audit
from ovo_server.services.auth_service import (
    RegistrationConflictError,
    authenticate_user,
    register_user,
)
from ovo_server.services.email_service import (
    email_enabled,
    render_change_email_otp_email,
    render_oauth_link_email,
    render_register_otp_email,
    render_reset_password,
    render_verify_email,
    send_email,
)
from ovo_server.services.rate_limit import enforce_rate_limit
from ovo_server.services.timezone_utils import normalize_timezone
from ovo_server.services.turnstile import turnstile_enabled, verify_turnstile_token

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])

# Token lifetimes (seconds) — Step 7 spec.
_OAUTH_LOGIN_CODE_TTL = 60
_OAUTH_PENDING_TTL = 15 * 60
_OAUTH_EMAIL_LINK_TTL = 30 * 60
_EMAIL_VERIFY_TTL = 24 * 3600
_PASSWORD_RESET_TTL = 30 * 60
_REGISTER_OTP_TTL = 10 * 60
_REGISTER_OTP_COOLDOWN = 60
_REGISTER_OTP_MAX_ATTEMPTS = 5

# Sliding-window abuse limits (M4): (per-IP limit, window s, per-subject limit).
# The per-subject bucket keys on the normalized email so one address cannot
# be hammered from many IPs, and the per-IP bucket stops address spraying.
_LOGIN_IP_LIMIT = (20, 60)
_LOGIN_EMAIL_LIMIT = (10, 60)
_REGISTER_IP_LIMIT = (10, 300)
_REGISTER_CODE_IP_LIMIT = (5, 300)
_REGISTER_CODE_EMAIL_LIMIT = (3, 300)
_FORGOT_PASSWORD_IP_LIMIT = (5, 300)
_FORGOT_PASSWORD_EMAIL_LIMIT = (3, 300)


def _enforce_signup_invite_code(settings: Settings, submitted: str) -> None:
    """Gate registration when ``OVO_SIGNUP_INVITE_CODE`` is configured.

    Empty/unset keeps the historic open-signup behavior. When set, the
    submitted code must match (constant-time, trimming surrounding whitespace).
    """
    expected = settings.signup_invite_code.strip()
    if not expected:
        return
    actual = (submitted or "").strip()
    if not hmac.compare_digest(actual.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error": "invalid_invite_code",
                "message": "A valid invite code is required to sign up.",
            },
        )


def _otp_code_hash(settings: Settings, email: str, code: str) -> str:
    """Keyed SHA-256 digest binding a 6-digit OTP to its normalized email."""
    return hmac.new(
        settings.jwt_secret.encode("utf-8"),
        f"register_otp:{email}:{code}".encode(),
        hashlib.sha256,
    ).hexdigest()


def _change_email_otp_hash(
    settings: Settings, user_id: uuid.UUID, new_email: str, code: str
) -> str:
    """Keyed SHA-256 digest binding an email-change OTP to user + new email."""
    return hmac.new(
        settings.jwt_secret.encode("utf-8"),
        f"change_email_otp:{user_id}:{new_email}:{code}".encode(),
        hashlib.sha256,
    ).hexdigest()


def _user_out(user: User) -> UserOut:
    raw_favs = getattr(user, "favorite_models", None)
    favorites = (
        [str(item) for item in raw_favs if isinstance(item, str) and item.strip()]
        if isinstance(raw_favs, list)
        else []
    )
    return UserOut(
        id=user.id,
        email=user.email,
        display_name=user.display_name,
        timezone=user.timezone,
        enable_native_search=bool(user.enable_native_search),
        email_verified=bool(user.email_verified),
        default_permission_mode=user.default_permission_mode or "request_review",
        last_model_connection_id=user.last_model_connection_id,
        last_model_name=user.last_model_name,
        last_model_variant=user.last_model_variant,
        favorite_models=favorites,
    )


def _mint_action_token(
    db: AsyncSession,
    *,
    kind: str,
    email: str,
    payload: dict[str, Any] | None,
    ttl_seconds: int,
    user_id: uuid.UUID | None = None,
) -> str:
    """Mint a single-use action token; returns the raw (plaintext) token.

    Only the SHA-256 hash is persisted; the raw token travels in the emailed
    link or the redirect fragment and is never stored.
    """
    raw = secrets.token_urlsafe(32)
    db.add(
        AuthActionToken(
            user_id=user_id,
            kind=kind,
            email=email,
            token_hash=hash_token(raw),
            payload=payload,
            expires_at=datetime.now(UTC) + timedelta(seconds=ttl_seconds),
        )
    )
    return raw


async def _consume_action_token(
    db: AsyncSession, *, token_hash: str, kind: str, now: datetime
) -> AuthActionToken | None:
    """Atomically consume a single-use token; None when invalid/used/expired."""
    row = (
        await db.execute(
            update(AuthActionToken)
            .where(
                AuthActionToken.token_hash == token_hash,
                AuthActionToken.kind == kind,
                AuthActionToken.used_at.is_(None),
                AuthActionToken.expires_at > now,
            )
            .values(used_at=now)
            .returning(AuthActionToken)
        )
    ).scalar_one_or_none()
    return row


async def _get_user_by_email(db: AsyncSession, email: str) -> User | None:
    result = await db.execute(select(User).where(User.email == email))
    return result.scalar_one_or_none()


async def _create_user_with_personal_space(
    db: AsyncSession,
    *,
    email: str,
    display_name: str,
    email_verified: bool,
) -> User:
    """Create a user + Personal Space atomically (shared by OAuth flows).

    The password is an unguessable random Argon2 hash (no human ever knows
    it); login happens through the provider.
    """
    clean_name = (display_name or "").strip()[:128] or email.split("@")[0]
    user = User(
        email=email,
        password_hash=hash_password(secrets.token_urlsafe(32)),
        display_name=clean_name,
        email_verified=email_verified,
    )
    db.add(user)
    await db.flush()

    personal_team = Team(
        name=f"{clean_name}'s space",
        slug=f"personal-{uuid.uuid4().hex[:12]}",
        is_personal=True,
    )
    db.add(personal_team)
    await db.flush()
    db.add(TeamMember(team_id=personal_team.id, user_id=user.id, role=TeamRole.OWNER))
    return user


def _auth_response(
    user: User, settings: Settings, *, is_new_user: bool = False
) -> AuthResponse:
    token = create_access_token(
        user.id, user.email, settings, token_version=user.token_version
    )
    return AuthResponse(
        access_token=token, user=_user_out(user), is_new_user=is_new_user
    )


# -- register / login / me ----------------------------------------------------------


@router.get("/config")
async def auth_config(ctx: AppCtx) -> dict[str, object]:
    """Public auth capabilities consumed by the login/register UI."""
    return {
        "invite_code_required": bool(ctx.settings.signup_invite_code.strip()),
        "turnstile_site_key": (
            ctx.settings.turnstile_site_key.strip()
            if turnstile_enabled(ctx.settings)
            else ""
        ),
    }


@router.post("/register/send-code", response_model=SendRegisterCodeResponse)
async def send_register_code(
    payload: SendRegisterCodeRequest, request: Request, ctx: AppCtx
) -> SendRegisterCodeResponse:
    """Send a 6-digit registration OTP when email delivery is enabled.

    Anti-enumeration: returns ``sent=True`` even when the email already belongs
    to an account (while still applying the cooldown marker and sending nothing).
    Never holds a DB session open across SMTP/HTTP delivery.
    """
    # Rate limit BEFORE the email-enabled check: otherwise a deployment without
    # email delivery would advertise an unlimited endpoint.
    enforce_rate_limit(request, "auth:register-code:ip", *_REGISTER_CODE_IP_LIMIT)
    enforce_rate_limit(
        request,
        "auth:register-code:email",
        *_REGISTER_CODE_EMAIL_LIMIT,
        extra_key=payload.email,
    )
    _enforce_signup_invite_code(ctx.settings, payload.invite_code)
    await verify_turnstile_token(
        request, ctx.settings, payload.turnstile_token, expected_action="send_register_code"
    )
    if not email_enabled(ctx.settings):
        return SendRegisterCodeResponse(sent=False, cooldown_seconds=0, expires_in_seconds=0)

    email = payload.email.strip().lower()
    now = datetime.now(UTC)
    rendered: tuple[str, str] | None = None
    otp_row_id: uuid.UUID | None = None

    async with ctx.database.session() as db:
        latest = (
            await db.execute(
                select(AuthActionToken)
                .where(
                    AuthActionToken.kind == "register_otp",
                    AuthActionToken.email == email,
                )
                .order_by(AuthActionToken.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if latest is not None:
            created_at = latest.created_at
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=UTC)
            elapsed = (now - created_at).total_seconds()
            if elapsed < _REGISTER_OTP_COOLDOWN:
                retry_after = max(1, int(_REGISTER_OTP_COOLDOWN - elapsed))
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail={
                        "error": "otp_cooldown",
                        "message": f"Please wait {retry_after}s before requesting another code.",
                        "retry_after": retry_after,
                    },
                    headers={"Retry-After": str(retry_after)},
                )

        existing = await _get_user_by_email(db, email)
        if existing is not None:
            db.add(
                AuthActionToken(
                    user_id=None,
                    kind="register_otp",
                    email=email,
                    token_hash=hash_token(secrets.token_urlsafe(24)),
                    payload=None,
                    expires_at=now,
                    used_at=now,
                )
            )
            await db.commit()
        else:
            await db.execute(
                update(AuthActionToken)
                .where(
                    AuthActionToken.kind == "register_otp",
                    AuthActionToken.email == email,
                    AuthActionToken.used_at.is_(None),
                )
                .values(used_at=now)
            )
            code = f"{secrets.randbelow(1_000_000):06d}"
            otp_row = AuthActionToken(
                user_id=None,
                kind="register_otp",
                email=email,
                token_hash=hash_token(secrets.token_urlsafe(24)),
                payload={
                    "code_hash": _otp_code_hash(ctx.settings, email, code),
                    "attempts": 0,
                },
                expires_at=now + timedelta(seconds=_REGISTER_OTP_TTL),
            )
            db.add(otp_row)
            await db.flush()
            otp_row_id = otp_row.id
            rendered = render_register_otp_email(ctx.settings, email=email, code=code)
            await db.commit()

    if rendered is not None:
        ok = await send_email(ctx.settings, to=email, subject=rendered[0], html_body=rendered[1])
        if not ok:
            if otp_row_id is not None:
                async with ctx.database.session() as db:
                    await db.execute(
                        delete(AuthActionToken).where(AuthActionToken.id == otp_row_id)
                    )
                    await db.commit()
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "error": "email_delivery_failed",
                    "message": (
                        "Unable to send verification email right now. Please try again shortly."
                    ),
                },
            )

    return SendRegisterCodeResponse(
        sent=True,
        cooldown_seconds=_REGISTER_OTP_COOLDOWN,
        expires_in_seconds=_REGISTER_OTP_TTL,
    )


@router.post("/register", response_model=AuthResponse, status_code=status.HTTP_201_CREATED)
async def register(
    payload: RegisterRequest, request: Request, ctx: AppCtx
) -> AuthResponse:
    """Create the account + personal space atomically; returns a JWT."""
    enforce_rate_limit(request, "auth:register:ip", *_REGISTER_IP_LIMIT)
    _enforce_signup_invite_code(ctx.settings, payload.invite_code)
    await verify_turnstile_token(
        request, ctx.settings, payload.turnstile_token, expected_action="register"
    )
    require_otp = email_enabled(ctx.settings)
    if require_otp:
        code = (payload.verification_code or "").strip()
        if len(code) != 6 or not code.isdigit():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": "verification_code_required",
                    "message": "Please enter the 6-digit verification code sent to your email.",
                },
            )

    async with ctx.database.session() as session:
        if require_otp:
            email_norm = payload.email.strip().lower()
            now = datetime.now(UTC)
            row = (
                await session.execute(
                    select(AuthActionToken)
                    .where(
                        AuthActionToken.kind == "register_otp",
                        AuthActionToken.email == email_norm,
                        AuthActionToken.used_at.is_(None),
                    )
                    .order_by(AuthActionToken.created_at.desc())
                    .limit(1)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            expires_at = row.expires_at if row is not None else None
            if expires_at is not None and expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=UTC)
            if row is None or expires_at is None or expires_at < now:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "error": "invalid_verification_code",
                        "message": (
                            "Verification code is invalid or expired. Please request a new code."
                        ),
                    },
                )
            row_payload = dict(row.payload or {})
            expected_hash = str(row_payload.get("code_hash") or "")
            raw_attempts = row_payload.get("attempts")
            attempts = raw_attempts if isinstance(raw_attempts, int) else 0
            actual_hash = _otp_code_hash(ctx.settings, email_norm, code)
            if not hmac.compare_digest(expected_hash, actual_hash):
                attempts += 1
                row.payload = {**row_payload, "attempts": attempts}
                if attempts >= _REGISTER_OTP_MAX_ATTEMPTS:
                    row.used_at = now
                    await session.commit()
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail={
                            "error": "verification_code_exhausted",
                            "message": (
                                "Too many incorrect attempts. "
                                "Please request a new verification code."
                            ),
                        },
                    )
                await session.commit()
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "error": "invalid_verification_code",
                        "message": "Incorrect verification code. Please try again.",
                    },
                )
            row.used_at = now

        try:
            result = await register_user(
                session,
                ctx.settings,
                email=payload.email,
                password=payload.password,
                display_name=payload.display_name,
                email_verified=require_otp,
            )
        except RegistrationConflictError:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail="email already registered"
            ) from None
        await session.commit()

    return AuthResponse(
        access_token=result.access_token,
        user=_user_out(result.user),
        is_new_user=True,
    )


@router.post("/login", response_model=AuthResponse)
async def login(
    payload: LoginRequest, request: Request, ctx: AppCtx
) -> AuthResponse:
    """Verify credentials; returns a JWT.

    Rate limited per IP and per email BEFORE password verification (Argon2 is
    deliberately expensive — an unthrottled login is a CPU DoS vector).
    """
    enforce_rate_limit(request, "auth:login:ip", *_LOGIN_IP_LIMIT)
    enforce_rate_limit(
        request, "auth:login:email", *_LOGIN_EMAIL_LIMIT, extra_key=payload.email
    )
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

    return AuthResponse(access_token=token, user=_user_out(user))


@router.get("/me", response_model=UserOut)
async def me(ctx: Ctx) -> UserOut:
    """The authenticated user's own profile."""
    async with ctx.database.session() as session:
        user = await session.get(User, ctx.user.user_id)
        if user is None:  # pragma: no cover — token resolved from the DB
            raise HTTPException(status_code=401, detail="user not found")
        await session.commit()

    return _user_out(user)


@router.patch("/me", response_model=UserOut)
async def update_me(payload: UserUpdateRequest, ctx: Ctx) -> UserOut:
    """Update the caller's profile fields (currently: timezone).

    Uses ``model_fields_set`` so an omitted field leaves the stored value
    untouched, while an explicit ``""`` or ``null`` clears the timezone.
    """
    async with ctx.database.session() as session:
        user = await session.get(User, ctx.user.user_id)
        if user is None:
            raise HTTPException(status_code=404, detail="user not found")
        if "timezone" in payload.model_fields_set:
            raw_timezone = payload.timezone
            try:
                normalized = normalize_timezone(raw_timezone)
            except ValueError:
                raise HTTPException(
                    status_code=422, detail=f"invalid timezone: {raw_timezone}"
                ) from None
            user.timezone = normalized
        await session.flush()
        out = _user_out(user)
        await session.commit()
    return out


@router.patch("/me/preferences", response_model=UserOut)
async def update_my_preferences(payload: UserPreferencesUpdateRequest, ctx: Ctx) -> UserOut:
    """Update the caller's personal preferences (native search + HITL default)."""
    async with ctx.database.session() as session:
        user = await session.get(User, ctx.user.user_id)
        if user is None:
            raise HTTPException(status_code=404, detail="user not found")
        if payload.enable_native_search is not None:
            user.enable_native_search = payload.enable_native_search
        if payload.default_permission_mode is not None:
            user.default_permission_mode = payload.default_permission_mode
        if payload.favorite_models is not None:
            deduped: list[str] = []
            seen: set[str] = set()
            for item in payload.favorite_models:
                cleaned = item.strip()
                if not cleaned or len(cleaned) > 256 or cleaned in seen:
                    continue
                seen.add(cleaned)
                deduped.append(cleaned)
                if len(deduped) >= 200:
                    break
            user.favorite_models = deduped
        await session.flush()
        out = _user_out(user)
        await session.commit()
    return out


@router.post("/me/change-password", response_model=AuthResponse)
async def change_password(payload: ChangePasswordRequest, ctx: Ctx) -> AuthResponse:
    """Change the authenticated user's password and rotate token_version."""
    async with ctx.database.session() as session:
        user = await session.get(User, ctx.user.user_id)
        if user is None:
            raise HTTPException(status_code=404, detail="user not found")
        if not user.password_hash or not verify_password(
            user.password_hash, payload.current_password
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={
                    "error": "invalid_credentials",
                    "message": "Current password is incorrect.",
                },
            )
        user.password_hash = hash_password(payload.new_password)
        user.token_version = int(user.token_version) + 1
        await session.execute(delete(ApiToken).where(ApiToken.user_id == user.id))
        await record_audit(
            session,
            action="auth.password_changed",
            resource=f"users/{user.id}",
            user_id=user.id,
        )
        await session.flush()
        fresh_token = create_access_token(
            user.id, user.email, ctx.settings, token_version=int(user.token_version)
        )
        user_out = _user_out(user)
        await session.commit()
    return AuthResponse(access_token=fresh_token, user=user_out)


@router.post("/me/change-email/send-code", response_model=SendRegisterCodeResponse)
async def send_change_email_code(
    payload: SendChangeEmailCodeRequest, ctx: Ctx
) -> SendRegisterCodeResponse:
    """Send a 6-digit OTP to confirm changing the caller's email address."""
    new_email = payload.new_email.strip().lower()
    now = datetime.now(UTC)
    rendered: tuple[str, str] | None = None
    otp_row_id: uuid.UUID | None = None

    async with ctx.database.session() as session:
        user = await session.get(User, ctx.user.user_id)
        if user is None:
            raise HTTPException(status_code=404, detail="user not found")
        if not user.password_hash or not verify_password(
            user.password_hash, payload.current_password
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={
                    "error": "invalid_credentials",
                    "message": "Current password is incorrect.",
                },
            )
        if new_email == user.email.strip().lower():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": "email_unchanged",
                    "message": "New email matches your current email.",
                },
            )
        existing = await _get_user_by_email(session, new_email)
        if existing is not None and existing.id != user.id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": "email_already_in_use",
                    "message": "This email address is already in use.",
                },
            )
        if not email_enabled(ctx.settings):
            return SendRegisterCodeResponse(
                sent=False, cooldown_seconds=0, expires_in_seconds=0
            )
        latest = (
            await session.execute(
                select(AuthActionToken)
                .where(
                    AuthActionToken.kind == "change_email_otp",
                    AuthActionToken.user_id == user.id,
                )
                .order_by(AuthActionToken.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if latest is not None:
            created_at = latest.created_at
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=UTC)
            elapsed = (now - created_at).total_seconds()
            if elapsed < _REGISTER_OTP_COOLDOWN:
                retry_after = max(1, int(_REGISTER_OTP_COOLDOWN - elapsed))
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail={
                        "error": "otp_cooldown",
                        "message": f"Please wait {retry_after}s before requesting another code.",
                        "retry_after": retry_after,
                    },
                    headers={"Retry-After": str(retry_after)},
                )
        await session.execute(
            update(AuthActionToken)
            .where(
                AuthActionToken.kind == "change_email_otp",
                AuthActionToken.user_id == user.id,
                AuthActionToken.used_at.is_(None),
            )
            .values(used_at=now)
        )
        code = f"{secrets.randbelow(1_000_000):06d}"
        otp_row = AuthActionToken(
            user_id=user.id,
            kind="change_email_otp",
            email=new_email,
            token_hash=hash_token(secrets.token_urlsafe(24)),
            payload={
                "code_hash": _change_email_otp_hash(ctx.settings, user.id, new_email, code),
                "attempts": 0,
            },
            expires_at=now + timedelta(seconds=_REGISTER_OTP_TTL),
        )
        session.add(otp_row)
        await session.flush()
        otp_row_id = otp_row.id
        rendered = render_change_email_otp_email(ctx.settings, new_email=new_email, code=code)
        await session.commit()

    if rendered is not None:
        ok = await send_email(
            ctx.settings, to=new_email, subject=rendered[0], html_body=rendered[1]
        )
        if not ok:
            if otp_row_id is not None:
                async with ctx.database.session() as session:
                    await session.execute(
                        delete(AuthActionToken).where(AuthActionToken.id == otp_row_id)
                    )
                    await session.commit()
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "error": "email_delivery_failed",
                    "message": (
                        "Unable to send verification email right now. Please try again shortly."
                    ),
                },
            )
    return SendRegisterCodeResponse(
        sent=True,
        cooldown_seconds=_REGISTER_OTP_COOLDOWN,
        expires_in_seconds=_REGISTER_OTP_TTL,
    )


@router.post("/me/change-email", response_model=UserOut)
async def change_email(payload: ChangeEmailRequest, ctx: Ctx) -> UserOut:
    """Change the authenticated user's email address (OTP-verified when email is enabled)."""
    new_email = payload.new_email.strip().lower()
    require_otp = email_enabled(ctx.settings)
    code = (payload.verification_code or "").strip()
    if require_otp and (len(code) != 6 or not code.isdigit()):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": "verification_code_required",
                "message": "Please enter the 6-digit verification code sent to your new email.",
            },
        )

    now = datetime.now(UTC)
    async with ctx.database.session() as session:
        user = await session.get(User, ctx.user.user_id)
        if user is None:
            raise HTTPException(status_code=404, detail="user not found")
        if not user.password_hash or not verify_password(
            user.password_hash, payload.current_password
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={
                    "error": "invalid_credentials",
                    "message": "Current password is incorrect.",
                },
            )
        if new_email == user.email.strip().lower():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": "email_unchanged",
                    "message": "New email matches your current email.",
                },
            )
        existing = await _get_user_by_email(session, new_email)
        if existing is not None and existing.id != user.id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": "email_already_in_use",
                    "message": "This email address is already in use.",
                },
            )
        if require_otp:
            row = (
                await session.execute(
                    select(AuthActionToken)
                    .where(
                        AuthActionToken.kind == "change_email_otp",
                        AuthActionToken.user_id == user.id,
                        AuthActionToken.email == new_email,
                        AuthActionToken.used_at.is_(None),
                    )
                    .order_by(AuthActionToken.created_at.desc())
                    .limit(1)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            expires_at = row.expires_at if row is not None else None
            if expires_at is not None and expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=UTC)
            if row is None or expires_at is None or expires_at < now:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "error": "invalid_verification_code",
                        "message": (
                            "Verification code is invalid or expired. Please request a new code."
                        ),
                    },
                )
            row_payload = dict(row.payload or {})
            expected_hash = str(row_payload.get("code_hash") or "")
            raw_attempts = row_payload.get("attempts")
            attempts = raw_attempts if isinstance(raw_attempts, int) else 0
            actual_hash = _change_email_otp_hash(ctx.settings, user.id, new_email, code)
            if not hmac.compare_digest(expected_hash, actual_hash):
                attempts += 1
                row.payload = {**row_payload, "attempts": attempts}
                if attempts >= _REGISTER_OTP_MAX_ATTEMPTS:
                    row.used_at = now
                    await session.commit()
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail={
                            "error": "verification_code_exhausted",
                            "message": (
                                "Too many incorrect attempts. "
                                "Please request a new verification code."
                            ),
                        },
                    )
                await session.commit()
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "error": "invalid_verification_code",
                        "message": "Incorrect verification code. Please try again.",
                    },
                )
            row.used_at = now
            user.email_verified = True

        old_email = user.email
        user.email = new_email
        await record_audit(
            session,
            action="auth.email_changed",
            resource=f"users/{user.id}",
            user_id=user.id,
            detail={"old_email": old_email, "new_email": new_email},
        )
        await session.flush()
        user_out = _user_out(user)
        await session.commit()
    return user_out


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


# -- OAuth providers / start / callback (Step 7) ------------------------------------


@router.get("/oauth/providers")
async def oauth_providers(ctx: AppCtx) -> dict[str, object]:
    """Configured OAuth providers + whether email delivery is enabled."""
    return {
        "providers": oauth_service.list_configured_oauth_providers(ctx.settings),
        "email_enabled": email_enabled(ctx.settings),
    }


@router.get("/oauth/{provider}/start", response_model=OAuthStartOut)
async def oauth_start(
    provider: str, ctx: AppCtx, redirect: bool = False
) -> Response | OAuthStartOut:
    """Begin an OAuth flow: 302 to the provider, or JSON with the authorize URL."""
    if provider not in oauth_service.SUPPORTED_OAUTH_PROVIDERS:
        raise HTTPException(
            status_code=404, detail={"error": "unknown_provider", "provider": provider}
        )
    if provider not in oauth_service.list_configured_oauth_providers(ctx.settings):
        raise HTTPException(
            status_code=400,
            detail={"error": "provider_not_configured", "provider": provider},
        )

    state = oauth_service.create_oauth_state(provider, ctx.settings)
    redirect_uri = oauth_service.provider_redirect_uri(provider, ctx.settings)
    authorize_url = oauth_service.build_authorize_url(provider, state, redirect_uri, ctx.settings)

    if redirect:
        return RedirectResponse(authorize_url, status_code=status.HTTP_302_FOUND)
    return OAuthStartOut(authorize_url=authorize_url, state=state)


@router.get("/oauth/{provider}/callback")
async def oauth_callback(
    provider: str, code: str, state: str, ctx: AppCtx
) -> RedirectResponse:
    """Provider redirect target: safe email linking, then hand off to the SPA.

    - Existing ``OAuthIdentity``            -> mint 60s ``oauth_login_code`` (302).
    - Google + verified email              -> attach/create user, mint 60s code (302).
    - Discord or unverified/missing email  -> mint 15-min ``oauth_pending`` (302);
      NEVER auto-merged into an existing user.
    """
    if provider not in oauth_service.SUPPORTED_OAUTH_PROVIDERS:
        raise HTTPException(
            status_code=404, detail={"error": "unknown_provider", "provider": provider}
        )
    try:
        oauth_service.validate_oauth_state(state, ctx.settings, provider)
    except oauth_service.InvalidOAuthStateError:
        raise HTTPException(
            status_code=400,
            detail={"error": "invalid_state", "message": "OAuth state is invalid or expired"},
        ) from None

    redirect_uri = oauth_service.provider_redirect_uri(provider, ctx.settings)
    try:
        profile = await oauth_service.fetch_oauth_profile(
            provider, code, redirect_uri, ctx.settings
        )
    except (oauth_service.OAuthExchangeError, httpx.HTTPError) as exc:
        raise HTTPException(
            status_code=400,
            detail={"error": "profile_exchange_failed", "message": str(exc)},
        ) from None

    if not profile.provider_user_id:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "missing_provider_user_id",
                "message": "provider returned empty user id",
            },
        )

    async with ctx.database.session() as db:
        # 1) Already-linked identity: straight login via a single-use code.
        identity = (
            await db.execute(
                select(OAuthIdentity).where(
                    OAuthIdentity.provider == provider,
                    OAuthIdentity.provider_user_id == profile.provider_user_id,
                )
            )
        ).scalar_one_or_none()
        if identity is not None:
            user = await db.get(User, identity.user_id)
            if user is None:  # pragma: no cover — FK cascade keeps this consistent
                raise HTTPException(status_code=404, detail="user not found")
            raw_code = _mint_action_token(
                db,
                kind="oauth_login_code",
                email=user.email,
                payload={"provider": provider, "is_new_user": False},
                ttl_seconds=_OAUTH_LOGIN_CODE_TTL,
                user_id=user.id,
            )
            await db.commit()
            return _complete_code_redirect(raw_code, ctx.settings)

        # 2) Safe auto-link path: Google with a provider-verified email only.
        email = (profile.email or "").strip().lower()
        auto_link = provider == "google" and bool(email) and profile.email_verified is True
        if not auto_link:
            raw_pending = _mint_action_token(
                db,
                kind="oauth_pending",
                email=email,
                payload={
                    "provider": provider,
                    "provider_user_id": profile.provider_user_id,
                    "display_name": profile.display_name,
                    "suggested_email": email,
                },
                ttl_seconds=_OAUTH_PENDING_TTL,
            )
            await db.commit()
            from urllib.parse import quote

            base = ctx.settings.public_base_url.rstrip("/")
            return RedirectResponse(
                f"{base}/#/oauth/complete?pending={quote(raw_pending, safe='')}",
                status_code=status.HTTP_302_FOUND,
            )

        existing_user = await _get_user_by_email(db, email)
        if existing_user is not None:
            # Verified email match: attach the identity, mark the account verified.
            user = existing_user
            db.add(
                OAuthIdentity(
                    user_id=user.id,
                    provider=provider,
                    provider_user_id=profile.provider_user_id,
                    provider_email=email,
                    provider_email_verified=True,
                )
            )
            user.email_verified = True
            linked_existing = True
        else:
            user = await _create_user_with_personal_space(
                db, email=email, display_name=profile.display_name, email_verified=True
            )
            db.add(
                OAuthIdentity(
                    user_id=user.id,
                    provider=provider,
                    provider_user_id=profile.provider_user_id,
                    provider_email=email,
                    provider_email_verified=True,
                )
            )
            linked_existing = False

        raw_code = _mint_action_token(
            db,
            kind="oauth_login_code",
            email=email,
            payload={"provider": provider, "is_new_user": not linked_existing},
            ttl_seconds=_OAUTH_LOGIN_CODE_TTL,
            user_id=user.id,
        )
        await record_audit(
            db,
            action="auth.oauth.login",
            resource=f"users/{user.id}",
            user_id=user.id,
            detail={"provider": provider, "linked_existing": linked_existing},
        )
        await db.commit()
        return _complete_code_redirect(raw_code, ctx.settings)


def _complete_code_redirect(raw_code: str, settings: Settings) -> RedirectResponse:
    from urllib.parse import quote

    base = settings.public_base_url.rstrip("/")
    return RedirectResponse(
        f"{base}/#/oauth/complete?code={quote(raw_code, safe='')}",
        status_code=status.HTTP_302_FOUND,
    )


@router.post("/oauth/exchange", response_model=AuthResponse)
async def oauth_exchange(payload: OAuthCodeRequest, ctx: AppCtx) -> AuthResponse:
    """Atomically consume a 60s ``oauth_login_code``; returns the session JWT."""
    token_hash = hash_token(payload.code)
    now = datetime.now(UTC)
    async with ctx.database.session() as db:
        row = await _consume_action_token(
            db, token_hash=token_hash, kind="oauth_login_code", now=now
        )
        if row is None:
            raise HTTPException(
                status_code=400,
                detail={"error": "invalid_login_code", "message": "invalid, used, or expired"},
            )
        user = await db.get(User, row.user_id) if row.user_id is not None else None
        if user is None:
            raise HTTPException(
                status_code=404, detail={"error": "user_not_found", "message": "user not found"}
            )
        await db.commit()

    is_new_user = bool((row.payload or {}).get("is_new_user"))
    return _auth_response(user, ctx.settings, is_new_user=is_new_user)


@router.post("/oauth/complete-email")
async def oauth_complete_email(
    payload: OAuthCompleteEmailRequest, ctx: AppCtx
) -> dict[str, object]:
    """Confirm the email for an ``oauth_pending`` OAuth flow.

    Existing account  -> verification email (NEVER merges immediately; requires
    email delivery, else 400 ``email_verification_required``).
    New account + email enabled -> verification email.
    New account + email disabled -> create an unverified user now and sign in.
    """
    email = payload.email.strip().lower()
    pending_hash = hash_token(payload.pending_token)
    now = datetime.now(UTC)

    email_to_send: tuple[str, str] | None = None
    authenticated_user: User | None = None

    async with ctx.database.session() as db:
        # Peek first — the pending token is NOT consumed until validation passes.
        pending = (
            await db.execute(
                select(AuthActionToken).where(
                    AuthActionToken.token_hash == pending_hash,
                    AuthActionToken.kind == "oauth_pending",
                )
            )
        ).scalar_one_or_none()
        if pending is None or pending.used_at is not None or pending.expires_at <= now:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "invalid_pending_token",
                    "message": "invalid, used, or expired pending token",
                },
            )

        data = pending.payload or {}
        provider = str(data.get("provider") or "")
        provider_user_id = str(data.get("provider_user_id") or "")
        display_name = (payload.display_name or str(data.get("display_name") or "")).strip()

        existing_user = await _get_user_by_email(db, email)

        if existing_user is not None:
            # SECURITY RULE: never merge into an existing account immediately.
            if not email_enabled(ctx.settings):
                raise HTTPException(
                    status_code=400,
                    detail={
                        "error": "email_verification_required",
                        "message": (
                            "An account with this email already exists. Email delivery "
                            "must be enabled to verify ownership before linking."
                        ),
                    },
                )
            consumed = await _consume_action_token(
                db, token_hash=pending_hash, kind="oauth_pending", now=now
            )
            if consumed is None:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "error": "invalid_pending_token",
                        "message": "invalid, used, or expired pending token",
                    },
                )
            raw_link = _mint_action_token(
                db,
                kind="oauth_email_link",
                email=email,
                payload={
                    "provider": provider,
                    "provider_user_id": provider_user_id,
                    "email": email,
                    "display_name": display_name,
                },
                ttl_seconds=_OAUTH_EMAIL_LINK_TTL,
                user_id=existing_user.id,
            )
            email_to_send = render_oauth_link_email(
                ctx.settings, email=email, display_name=existing_user.display_name, token=raw_link
            )
            await db.commit()
        elif email_enabled(ctx.settings):
            # No account for this email yet; verify email ownership before creation.
            consumed = await _consume_action_token(
                db, token_hash=pending_hash, kind="oauth_pending", now=now
            )
            if consumed is None:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "error": "invalid_pending_token",
                        "message": "invalid, used, or expired pending token",
                    },
                )
            raw_link = _mint_action_token(
                db,
                kind="oauth_email_link",
                email=email,
                payload={
                    "provider": provider,
                    "provider_user_id": provider_user_id,
                    "email": email,
                    "display_name": display_name,
                },
                ttl_seconds=_OAUTH_EMAIL_LINK_TTL,
            )
            email_to_send = render_oauth_link_email(
                ctx.settings, email=email, display_name=display_name, token=raw_link
            )
            await db.commit()
        else:
            # Email disabled: create the (unverified) account now and sign in.
            consumed = await _consume_action_token(
                db, token_hash=pending_hash, kind="oauth_pending", now=now
            )
            if consumed is None:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "error": "invalid_pending_token",
                        "message": "invalid, used, or expired pending token",
                    },
                )
            user = await _create_user_with_personal_space(
                db, email=email, display_name=display_name, email_verified=False
            )
            db.add(
                OAuthIdentity(
                    user_id=user.id,
                    provider=provider,
                    provider_user_id=provider_user_id,
                    provider_email=email,
                    provider_email_verified=False,
                )
            )
            await record_audit(
                db,
                action="auth.oauth.link",
                resource=f"users/{user.id}",
                user_id=user.id,
                detail={"provider": provider, "email": email, "email_verified": False},
            )
            await db.commit()
            authenticated_user = user

    if email_to_send is not None:
        subject, html_body = email_to_send
        await send_email(ctx.settings, to=email, subject=subject, html_body=html_body)
        return {"status": "verification_sent", "email": email}

    assert authenticated_user is not None
    return {
        "status": "authenticated",
        "is_new_user": True,
        "auth": _auth_response(authenticated_user, ctx.settings, is_new_user=True),
    }


@router.post("/oauth/verify-link", response_model=AuthResponse)
async def oauth_verify_link(payload: OAuthVerifyLinkRequest, ctx: AppCtx) -> AuthResponse:
    """Consume a 30-min ``oauth_email_link`` token: attach identity + sign in."""
    token_hash = hash_token(payload.token)
    now = datetime.now(UTC)
    async with ctx.database.session() as db:
        row = await _consume_action_token(
            db, token_hash=token_hash, kind="oauth_email_link", now=now
        )
        if row is None:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "invalid_link_token",
                    "message": "invalid, used, or expired link token",
                },
            )

        data = row.payload or {}
        provider = str(data.get("provider") or "")
        provider_user_id = str(data.get("provider_user_id") or "")
        email = str(data.get("email") or "").strip().lower()
        display_name = str(data.get("display_name") or "")

        identity = (
            await db.execute(
                select(OAuthIdentity).where(
                    OAuthIdentity.provider == provider,
                    OAuthIdentity.provider_user_id == provider_user_id,
                )
            )
        ).scalar_one_or_none()

        if row.user_id is not None:
            user = await db.get(User, row.user_id)
        else:
            user = await _get_user_by_email(db, email)

        # Duplicate guard: 409 when the provider identity is already linked to
        # a different user (or the target user cannot be reconciled).
        if identity is not None and (user is None or identity.user_id != user.id):
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "identity_already_linked",
                    "message": "this provider identity is already linked to another user",
                },
            )

        if user is None:
            user = await _create_user_with_personal_space(
                db, email=email, display_name=display_name, email_verified=True
            )
            created_new = True
        else:
            user.email_verified = True
            created_new = False

        if identity is None:
            db.add(
                OAuthIdentity(
                    user_id=user.id,
                    provider=provider,
                    provider_user_id=provider_user_id,
                    provider_email=email,
                    provider_email_verified=True,
                )
            )

        await record_audit(
            db,
            action="auth.oauth.link",
            resource=f"users/{user.id}",
            user_id=user.id,
            detail={"provider": provider, "email": email, "email_verified": True},
        )
        await db.commit()

    return _auth_response(user, ctx.settings, is_new_user=created_new)


# -- email verification (Step 7) ----------------------------------------------------


@router.post("/verify-email")
async def verify_email(payload: VerifyEmailRequest, ctx: AppCtx) -> dict[str, object]:
    """Atomically consume an ``email_verify`` token; mark the account verified."""
    token_hash = hash_token(payload.token)
    now = datetime.now(UTC)
    async with ctx.database.session() as db:
        row = await _consume_action_token(
            db, token_hash=token_hash, kind="email_verify", now=now
        )
        if row is None:
            raise HTTPException(
                status_code=400,
                detail={"error": "invalid_token", "message": "invalid, used, or expired"},
            )
        user = await db.get(User, row.user_id) if row.user_id is not None else None
        if user is None:
            raise HTTPException(
                status_code=404, detail={"error": "user_not_found", "message": "user not found"}
            )
        user.email_verified = True
        await record_audit(
            db,
            action="auth.email_verify",
            resource=f"users/{user.id}",
            user_id=user.id,
            detail={"email": user.email},
        )
        await db.commit()

    return {"verified": True, "email": user.email}


@router.post("/resend-verification")
async def resend_verification(ctx: Ctx) -> dict[str, object]:
    """Re-send the verification email for the caller (best-effort)."""
    recipient = ""
    rendered: tuple[str, str] | None = None
    async with ctx.database.session() as db:
        user = await db.get(User, ctx.user.user_id)
        if user is None:  # pragma: no cover — token resolved from the DB
            raise HTTPException(status_code=404, detail="user not found")
        if user.email_verified:
            return {"sent": False, "already_verified": True}
        if not email_enabled(ctx.settings):
            return {"sent": False, "email_enabled": False}

        raw_token = _mint_action_token(
            db,
            kind="email_verify",
            email=user.email,
            payload=None,
            ttl_seconds=_EMAIL_VERIFY_TTL,
            user_id=user.id,
        )
        recipient = user.email
        rendered = render_verify_email(
            ctx.settings, email=user.email, display_name=user.display_name, token=raw_token
        )
        await db.commit()

    subject, html_body = rendered
    await send_email(ctx.settings, to=recipient, subject=subject, html_body=html_body)
    return {"sent": True}


# -- password reset (Step 7) ---------------------------------------------------------


@router.post("/forgot-password", status_code=status.HTTP_202_ACCEPTED)
async def forgot_password(
    payload: ForgotPasswordRequest, request: Request, ctx: AppCtx
) -> dict[str, object]:
    """Anti-enumeration: the same 202 whether the email exists or delivery is on."""
    enforce_rate_limit(request, "auth:forgot-password:ip", *_FORGOT_PASSWORD_IP_LIMIT)
    enforce_rate_limit(
        request,
        "auth:forgot-password:email",
        *_FORGOT_PASSWORD_EMAIL_LIMIT,
        extra_key=payload.email,
    )
    await verify_turnstile_token(
        request, ctx.settings, payload.turnstile_token, expected_action="forgot_password"
    )
    email = payload.email.strip().lower()
    rendered: tuple[str, str] | None = None
    async with ctx.database.session() as db:
        user = await _get_user_by_email(db, email)
        if user is not None and email_enabled(ctx.settings):
            raw_token = _mint_action_token(
                db,
                kind="password_reset",
                email=email,
                payload=None,
                ttl_seconds=_PASSWORD_RESET_TTL,
                user_id=user.id,
            )
            rendered = render_reset_password(
                ctx.settings, email=email, display_name=user.display_name, token=raw_token
            )
            await db.commit()

    if rendered is not None:
        subject, html_body = rendered
        try:
            await send_email(ctx.settings, to=email, subject=subject, html_body=html_body)
        except Exception as exc:  # noqa: BLE001 — never leak delivery state
            logger.warning("password reset email failed for %s: %s", email, exc)

    return {
        "ok": True,
        "message": "If an account exists for this email, a reset link has been sent.",
    }


@router.post("/reset-password", status_code=status.HTTP_204_NO_CONTENT)
async def reset_password(payload: ResetPasswordRequest, ctx: AppCtx) -> None:
    """Consume the reset token: new password + token_version bump + PAT purge."""
    token_hash = hash_token(payload.token)
    now = datetime.now(UTC)
    async with ctx.database.session() as db:
        row = await _consume_action_token(
            db, token_hash=token_hash, kind="password_reset", now=now
        )
        if row is None:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "invalid_reset_token",
                    "message": "invalid, used, or expired reset token",
                },
            )
        user = await db.get(User, row.user_id) if row.user_id is not None else None
        if user is None:
            raise HTTPException(
                status_code=404, detail={"error": "user_not_found", "message": "user not found"}
            )

        user.password_hash = hash_password(payload.new_password)
        user.token_version = int(user.token_version) + 1
        # Every PAT dies with the reset: headless clients must re-authenticate.
        await db.execute(delete(ApiToken).where(ApiToken.user_id == user.id))

        await record_audit(
            db,
            action="auth.password_reset",
            resource=f"users/{user.id}",
            user_id=user.id,
            detail={"tokens_revoked": True},
        )
        await db.commit()
