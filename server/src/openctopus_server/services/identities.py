from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol
from urllib.parse import urlencode
from uuid import UUID

import httpx
import jwt
from sqlalchemy import delete, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.auth.password import hash_password_async
from openctopus_server.channels.types import ExternalChannel
from openctopus_server.config import get_settings
from openctopus_server.db.advisory import lock_uuid_identity
from openctopus_server.db.models import (
    CronJob,
    DiscordConfig,
    PlatformLinkToken,
    PlatformOAuthState,
    Session,
    SlackConfig,
    User,
    UserPlatformIdentity,
)
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import AuthError, OpenOctopusError
from openctopus_server.http_client import get_shared_http_client
from openctopus_server.services.channels import SINGLETON_BOT_ROW_ID
from openctopus_server.services.system_config import get_config_view
from openctopus_server.workspace.service import WorkspaceService

CLAIM_TOKEN_TTL = timedelta(minutes=5)
CLAIM_NOTICE_COOLDOWN = timedelta(minutes=5)
OAUTH_STATE_TTL = timedelta(minutes=10)
OAUTH_PENDING_TTL = timedelta(minutes=10)
OAUTH_PENDING_SOURCE_CHAT_ID = "oauth_pending"
_OAUTH_PENDING_JWT_PURPOSE = "oauth_pending_signup"
_OAUTH_PENDING_JWT_ALGORITHM = "HS256"


@dataclass(frozen=True, slots=True)
class _PendingOAuthPayload:
    jti: str
    platform: ExternalChannel
    platform_user_id: str
    platform_username: str | None
    display_name: str | None
    email: str | None
    redirect_path: str


@dataclass(frozen=True, slots=True)
class PendingOAuthInspection:
    platform: ExternalChannel
    platform_username: str | None
    suggested_name: str
    suggested_email: str | None
    email_exists: bool
    expires_at: datetime
    already_linked: bool
    redirect_path: str


@dataclass(frozen=True, slots=True)
class ChannelOAuthProfile:
    platform_user_id: str
    platform_username: str | None
    display_name: str | None = None
    email: str | None = None


class ChannelOAuthClient(Protocol):
    async def exchange_discord(
        self,
        *,
        client_id: str,
        client_secret: str,
        code: str,
        redirect_uri: str,
        code_verifier: str,
    ) -> ChannelOAuthProfile: ...

    async def exchange_slack(
        self,
        *,
        client_id: str,
        client_secret: str,
        code: str,
        redirect_uri: str,
        code_verifier: str,
    ) -> ChannelOAuthProfile: ...


class DefaultChannelOAuthClient:
    """Standard OAuth2 code-exchange client for Discord and Slack."""

    def __init__(self, *, http_client: httpx.AsyncClient | None = None) -> None:
        self._http_client = http_client

    async def exchange_discord(
        self,
        *,
        client_id: str,
        client_secret: str,
        code: str,
        redirect_uri: str,
        code_verifier: str,
    ) -> ChannelOAuthProfile:
        client = self._http_client or get_shared_http_client()
        try:
            token_resp = await client.post(
                "https://discord.com/api/v10/oauth2/token",
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": redirect_uri,
                    "code_verifier": code_verifier,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=15.0,
            )
            if token_resp.status_code < 200 or token_resp.status_code >= 300:
                raise OpenOctopusError(
                    ErrorCode.CHANNEL_OAUTH_FAILED,
                    "Discord OAuth token exchange failed",
                )
            access_token = token_resp.json().get("access_token")
            if not isinstance(access_token, str) or not access_token:
                raise OpenOctopusError(
                    ErrorCode.CHANNEL_OAUTH_FAILED,
                    "Discord OAuth response did not include an access token",
                )
            me_resp = await client.get(
                "https://discord.com/api/v10/users/@me",
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=15.0,
            )
            if me_resp.status_code < 200 or me_resp.status_code >= 300:
                raise OpenOctopusError(
                    ErrorCode.CHANNEL_OAUTH_FAILED,
                    "Discord user profile lookup failed",
                )
            me = me_resp.json()
            user_id = me.get("id")
            if not isinstance(user_id, str) or not user_id:
                raise OpenOctopusError(
                    ErrorCode.CHANNEL_OAUTH_FAILED,
                    "Discord OAuth profile did not include a user ID",
                )
            username = me.get("username")
            global_name = me.get("global_name")
            email = me.get("email") if me.get("verified") is True else None
            return ChannelOAuthProfile(
                platform_user_id=user_id,
                platform_username=username if isinstance(username, str) else None,
                display_name=(
                    global_name
                    if isinstance(global_name, str) and global_name
                    else username
                    if isinstance(username, str)
                    else None
                ),
                email=email if isinstance(email, str) and email else None,
            )
        except OpenOctopusError:
            raise
        except (httpx.HTTPError, TimeoutError, OSError, ValueError, TypeError) as exc:
            raise OpenOctopusError(
                ErrorCode.CHANNEL_OAUTH_FAILED,
                "Discord OAuth exchange failed",
            ) from exc

    async def exchange_slack(
        self,
        *,
        client_id: str,
        client_secret: str,
        code: str,
        redirect_uri: str,
        code_verifier: str,
    ) -> ChannelOAuthProfile:
        del code_verifier
        client = self._http_client or get_shared_http_client()
        try:
            token_resp = await client.post(
                "https://slack.com/api/openid.connect.token",
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": redirect_uri,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=15.0,
            )
            token_body = token_resp.json() if 200 <= token_resp.status_code < 300 else {}
            if not isinstance(token_body, dict) or token_body.get("ok") is not True:
                raise OpenOctopusError(
                    ErrorCode.CHANNEL_OAUTH_FAILED,
                    "Slack OAuth token exchange failed",
                )
            access_token = token_body.get("access_token")
            if not isinstance(access_token, str) or not access_token:
                raise OpenOctopusError(
                    ErrorCode.CHANNEL_OAUTH_FAILED,
                    "Slack OAuth response did not include an access token",
                )
            me_resp = await client.get(
                "https://slack.com/api/openid.connect.userInfo",
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=15.0,
            )
            me = me_resp.json() if 200 <= me_resp.status_code < 300 else {}
            if not isinstance(me, dict) or me.get("ok") is not True:
                raise OpenOctopusError(
                    ErrorCode.CHANNEL_OAUTH_FAILED,
                    "Slack user profile lookup failed",
                )
            user_id = me.get("https://slack.com/user_id") or me.get("sub")
            if not isinstance(user_id, str) or not user_id:
                raise OpenOctopusError(
                    ErrorCode.CHANNEL_OAUTH_FAILED,
                    "Slack OAuth profile did not include a user ID",
                )
            name = me.get("name")
            email = me.get("email") if me.get("email_verified") is True else None
            return ChannelOAuthProfile(
                platform_user_id=user_id,
                platform_username=name if isinstance(name, str) and name else None,
                display_name=name if isinstance(name, str) and name else None,
                email=email if isinstance(email, str) and email else None,
            )
        except OpenOctopusError:
            raise
        except (httpx.HTTPError, TimeoutError, OSError, ValueError, TypeError) as exc:
            raise OpenOctopusError(
                ErrorCode.CHANNEL_OAUTH_FAILED,
                "Slack OAuth exchange failed",
            ) from exc


def external_channel_name(platform: str) -> ExternalChannel:
    if platform == "discord":
        return "discord"
    if platform == "telegram":
        return "telegram"
    if platform == "slack":
        return "slack"
    if platform == "wecom":
        return "wecom"
    raise OpenOctopusError(ErrorCode.CHANNEL_NOT_SUPPORTED, "Channel is not supported")


def _sha256_digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def normalize_redirect_path(redirect_path: str | None) -> str:
    if not redirect_path or not redirect_path.startswith("/") or redirect_path.startswith("//"):
        return "/account"
    return redirect_path


async def list_user_identities(
    db: AsyncSession,
    *,
    user_id: UUID,
) -> list[UserPlatformIdentity]:
    rows = (
        await db.scalars(
            select(UserPlatformIdentity)
            .where(UserPlatformIdentity.user_id == user_id)
            .order_by(UserPlatformIdentity.platform, UserPlatformIdentity.linked_at)
        )
    ).all()
    return list(rows)


async def unlink_user_identity(
    db: AsyncSession,
    *,
    user_id: UUID,
    platform: str,
) -> None:
    channel = external_channel_name(platform)
    result = await db.execute(
        delete(UserPlatformIdentity).where(
            UserPlatformIdentity.user_id == user_id,
            UserPlatformIdentity.platform == channel,
        )
    )
    await db.commit()
    if (result.rowcount or 0) == 0:  # type: ignore[attr-defined]
        raise OpenOctopusError(
            ErrorCode.IDENTITY_NOT_FOUND,
            "Linked platform identity not found",
        )


async def resolve_linked_identity(
    db: AsyncSession,
    *,
    platform: ExternalChannel,
    platform_user_id: str,
) -> UserPlatformIdentity | None:
    return await db.scalar(
        select(UserPlatformIdentity).where(
            UserPlatformIdentity.platform == platform,
            UserPlatformIdentity.platform_user_id == platform_user_id,
        )
    )


async def issue_claim_link(
    db: AsyncSession,
    *,
    platform: ExternalChannel,
    platform_user_id: str,
    platform_username: str | None,
    source_chat_id: str,
    dm_chat_id: str | None,
    now: datetime | None = None,
) -> tuple[str, datetime] | None:
    """Issue a 5-minute single-use claim token if not within the cooldown window."""
    current = now or datetime.now(UTC)
    cooldown_cutoff = current - CLAIM_NOTICE_COOLDOWN
    await db.execute(
        text(
            "SELECT pg_advisory_xact_lock("
            "hashtextextended('claim_notice:' || :p || ':' || :u || ':' || :c, 0))"
        ),
        {"p": platform, "u": platform_user_id, "c": source_chat_id},
    )
    recent = await db.scalar(
        select(PlatformLinkToken.id).where(
            PlatformLinkToken.platform == platform,
            PlatformLinkToken.platform_user_id == platform_user_id,
            PlatformLinkToken.source_chat_id == source_chat_id,
            PlatformLinkToken.created_at > cooldown_cutoff,
        )
    )
    if recent is not None:
        return None

    raw_token = secrets.token_urlsafe(32)
    expires_at = current + CLAIM_TOKEN_TTL
    db.add(
        PlatformLinkToken(
            id=uuid.uuid4(),
            token_hash=_sha256_digest(raw_token),
            platform=platform,
            platform_user_id=platform_user_id,
            platform_username=platform_username,
            dm_chat_id=dm_chat_id,
            source_chat_id=source_chat_id,
            expires_at=expires_at,
            created_at=current,
        )
    )
    await db.flush()
    return raw_token, expires_at


@dataclass(frozen=True, slots=True)
class ClaimInspection:
    platform: ExternalChannel
    platform_username: str | None
    expires_at: datetime
    oauth_configured: bool
    already_linked: bool


async def inspect_claim_token(
    db: AsyncSession,
    *,
    raw_token: str,
    now: datetime | None = None,
) -> ClaimInspection:
    current = now or datetime.now(UTC)
    token_row = await _load_valid_claim_token(db, raw_token=raw_token, now=current, for_update=False)
    platform = external_channel_name(token_row.platform)
    oauth_configured = await _is_oauth_configured(db, platform)
    existing = await resolve_linked_identity(
        db,
        platform=platform,
        platform_user_id=token_row.platform_user_id,
    )
    return ClaimInspection(
        platform=platform,
        platform_username=token_row.platform_username,
        expires_at=token_row.expires_at,
        oauth_configured=oauth_configured,
        already_linked=existing is not None,
    )


async def consume_claim_token(
    db: AsyncSession,
    *,
    raw_token: str,
    user_id: UUID,
    now: datetime | None = None,
) -> UserPlatformIdentity:
    current = now or datetime.now(UTC)
    if db.in_transaction():
        await db.rollback()
    try:
        async with db.begin():
            token_row = await _load_valid_claim_token(
                db,
                raw_token=raw_token,
                now=current,
                for_update=True,
            )
            platform = external_channel_name(token_row.platform)
            identity = await _link_identity_locked(
                db,
                user_id=user_id,
                platform=platform,
                platform_user_id=token_row.platform_user_id,
                platform_username=token_row.platform_username,
                dm_chat_id=token_row.dm_chat_id,
                now=current,
            )
            token_row.consumed_at = current
            token_row.consumed_by_user_id = user_id
            await db.flush()
            return identity
    except IntegrityError as exc:
        await db.rollback()
        raise OpenOctopusError(
            ErrorCode.IDENTITY_ALREADY_LINKED,
            "This chat account or OpenOctopus account is already linked on this platform",
        ) from exc


async def register_and_claim_token(
    db: AsyncSession,
    *,
    raw_token: str,
    email: str,
    password: str,
    name: str,
    workspace_service: WorkspaceService,
    now: datetime | None = None,
) -> User:
    current = now or datetime.now(UTC)
    config = await get_config_view(db)
    if db.in_transaction():
        await db.rollback()
    try:
        async with db.begin():
            token_row = await _load_valid_claim_token(
                db,
                raw_token=raw_token,
                now=current,
                for_update=True,
            )
            existing_user = await db.scalar(select(User.id).where(User.email == email))
            if existing_user is not None:
                raise AuthError(ErrorCode.AUTH_EMAIL_TAKEN, "Email already in use")

            user = await _create_user_locked(
                db,
                email=email,
                password=password,
                name=name,
            )
            platform = external_channel_name(token_row.platform)
            await _link_identity_locked(
                db,
                user_id=user.id,
                platform=platform,
                platform_user_id=token_row.platform_user_id,
                platform_username=token_row.platform_username,
                dm_chat_id=token_row.dm_chat_id,
                now=current,
            )
            token_row.consumed_at = current
            token_row.consumed_by_user_id = user.id
            await db.flush()
            user_id = user.id
    except IntegrityError as exc:
        await db.rollback()
        raise OpenOctopusError(
            ErrorCode.IDENTITY_ALREADY_LINKED,
            "This chat account is already linked to another user",
        ) from exc

    await workspace_service.write(
        db,
        user_id=user_id,
        path="SOUL.md",
        data=config.default_soul.encode(),
        if_none_match=True,
    )
    created = await db.get(User, user_id)
    assert created is not None
    return created


async def get_oauth_providers(db: AsyncSession) -> dict[str, bool]:
    """Return unauthenticated OAuth availability flags per external channel."""
    return {
        "discord": await _is_oauth_configured(db, "discord"),
        "slack": await _is_oauth_configured(db, "slack"),
    }


def _encode_pending_oauth_token(
    *,
    payload: _PendingOAuthPayload,
    expires_at: datetime,
) -> str:
    settings = get_settings()
    claims = {
        "purpose": _OAUTH_PENDING_JWT_PURPOSE,
        "jti": payload.jti,
        "platform": payload.platform,
        "platform_user_id": payload.platform_user_id,
        "platform_username": payload.platform_username,
        "display_name": payload.display_name,
        "email": payload.email,
        "redirect_path": payload.redirect_path,
        "exp": int(expires_at.timestamp()),
    }
    return jwt.encode(claims, settings.jwt_secret, algorithm=_OAUTH_PENDING_JWT_ALGORITHM)


def _decode_pending_oauth_token(raw_token: str) -> _PendingOAuthPayload:
    if not raw_token or len(raw_token) > 2048:
        raise OpenOctopusError(
            ErrorCode.IDENTITY_LINK_INVALID,
            "OAuth signup token is invalid",
        )
    settings = get_settings()
    try:
        claims = jwt.decode(
            raw_token,
            settings.jwt_secret,
            algorithms=[_OAUTH_PENDING_JWT_ALGORITHM],
        )
    except jwt.ExpiredSignatureError as exc:
        raise OpenOctopusError(
            ErrorCode.IDENTITY_LINK_EXPIRED,
            "OAuth signup token has expired",
        ) from exc
    except jwt.PyJWTError as exc:
        raise OpenOctopusError(
            ErrorCode.IDENTITY_LINK_INVALID,
            "OAuth signup token is invalid",
        ) from exc

    if claims.get("purpose") != _OAUTH_PENDING_JWT_PURPOSE:
        raise OpenOctopusError(
            ErrorCode.IDENTITY_LINK_INVALID,
            "OAuth signup token is invalid",
        )
    jti = claims.get("jti")
    raw_platform = claims.get("platform")
    platform_user_id = claims.get("platform_user_id")
    if (
        not isinstance(jti, str)
        or not jti
        or not isinstance(raw_platform, str)
        or not isinstance(platform_user_id, str)
        or not platform_user_id
    ):
        raise OpenOctopusError(
            ErrorCode.IDENTITY_LINK_INVALID,
            "OAuth signup token is invalid",
        )
    platform = external_channel_name(raw_platform)
    platform_username = claims.get("platform_username")
    display_name = claims.get("display_name")
    email = claims.get("email")
    redirect_path = claims.get("redirect_path")
    return _PendingOAuthPayload(
        jti=jti,
        platform=platform,
        platform_user_id=platform_user_id,
        platform_username=platform_username if isinstance(platform_username, str) else None,
        display_name=display_name if isinstance(display_name, str) else None,
        email=email if isinstance(email, str) else None,
        redirect_path=normalize_redirect_path(redirect_path if isinstance(redirect_path, str) else None),
    )


async def _load_valid_pending_oauth_token(
    db: AsyncSession,
    *,
    raw_token: str,
    now: datetime,
    for_update: bool,
) -> tuple[PlatformLinkToken, _PendingOAuthPayload]:
    payload = _decode_pending_oauth_token(raw_token)
    stmt = select(PlatformLinkToken).where(
        PlatformLinkToken.token_hash == _sha256_digest(payload.jti),
        PlatformLinkToken.source_chat_id == OAUTH_PENDING_SOURCE_CHAT_ID,
    )
    if for_update:
        stmt = stmt.with_for_update()
    row = await db.scalar(stmt)
    if (
        row is None
        or row.consumed_at is not None
        or row.platform != payload.platform
        or row.platform_user_id != payload.platform_user_id
    ):
        raise OpenOctopusError(
            ErrorCode.IDENTITY_LINK_INVALID,
            "OAuth signup token is invalid or has already been used",
        )
    if row.expires_at <= now:
        raise OpenOctopusError(
            ErrorCode.IDENTITY_LINK_EXPIRED,
            "OAuth signup token has expired",
        )
    return row, payload


async def start_oauth(
    db: AsyncSession,
    *,
    platform: str,
    user_id: UUID | None,
    redirect_path: str | None,
    base_url: str,
    now: datetime | None = None,
) -> str:
    channel = external_channel_name(platform)
    client_id, _client_secret = await _load_oauth_credentials(db, channel)
    if db.in_transaction():
        await db.rollback()
    current = now or datetime.now(UTC)
    raw_state = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(48)
    clean_redirect = normalize_redirect_path(redirect_path)
    async with db.begin():
        db.add(
            PlatformOAuthState(
                state_hash=_sha256_digest(raw_state),
                platform=channel,
                user_id=user_id,
                code_verifier=code_verifier,
                redirect_path=clean_redirect,
                expires_at=current + OAUTH_STATE_TTL,
                created_at=current,
            )
        )
    redirect_uri = f"{base_url}/api/channels/{channel}/oauth/callback"
    if channel == "discord":
        query = urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "scope": "identify email",
                "state": raw_state,
                "redirect_uri": redirect_uri,
                "code_challenge": _pkce_challenge(code_verifier),
                "code_challenge_method": "S256",
            }
        )
        return f"https://discord.com/oauth2/authorize?{query}"

    query = urlencode(
        {
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "client_id": client_id,
            "scope": "openid email profile",
            "state": raw_state,
        }
    )
    return f"https://slack.com/openid/connect/authorize?{query}"


async def complete_oauth(
    db: AsyncSession,
    *,
    platform: str,
    code: str,
    state: str,
    base_url: str,
    oauth_client: ChannelOAuthClient,
    now: datetime | None = None,
) -> tuple[User | None, str, bool]:
    """Complete OAuth callback and return (user, redirect_path, should_set_cookie)."""
    channel = external_channel_name(platform)
    current = now or datetime.now(UTC)
    state_hash = _sha256_digest(state)
    if db.in_transaction():
        await db.rollback()
    async with db.begin():
        oauth_state = await db.scalar(
            select(PlatformOAuthState)
            .where(PlatformOAuthState.state_hash == state_hash)
            .with_for_update()
        )
        if oauth_state is None or oauth_state.platform != channel:
            raise OpenOctopusError(
                ErrorCode.IDENTITY_LINK_INVALID,
                "OAuth state is invalid",
            )
        state_user_id = oauth_state.user_id
        code_verifier = oauth_state.code_verifier
        redirect_path = normalize_redirect_path(oauth_state.redirect_path)
        expires_at = oauth_state.expires_at
        await db.delete(oauth_state)
    if expires_at <= current:
        raise OpenOctopusError(
            ErrorCode.IDENTITY_LINK_EXPIRED,
            "OAuth state has expired",
        )

    client_id, client_secret = await _load_oauth_credentials(db, channel)
    await db.rollback()
    redirect_uri = f"{base_url}/api/channels/{channel}/oauth/callback"
    if channel == "discord":
        profile = await oauth_client.exchange_discord(
            client_id=client_id,
            client_secret=client_secret,
            code=code,
            redirect_uri=redirect_uri,
            code_verifier=code_verifier,
        )
    elif channel == "slack":
        profile = await oauth_client.exchange_slack(
            client_id=client_id,
            client_secret=client_secret,
            code=code,
            redirect_uri=redirect_uri,
            code_verifier=code_verifier,
        )
    else:
        raise OpenOctopusError(
            ErrorCode.CHANNEL_OAUTH_NOT_CONFIGURED,
            "Telegram does not support OAuth",
        )

    if state_user_id is not None:
        if db.in_transaction():
            await db.rollback()
        try:
            async with db.begin():
                user = await db.get(User, state_user_id)
                if user is None:
                    raise AuthError(ErrorCode.AUTH_UNAUTHORIZED, "User not found")
                await _link_identity_locked(
                    db,
                    user_id=state_user_id,
                    platform=channel,
                    platform_user_id=profile.platform_user_id,
                    platform_username=profile.platform_username,
                    dm_chat_id=None,
                    now=current,
                )
        except IntegrityError as exc:
            await db.rollback()
            raise OpenOctopusError(
                ErrorCode.IDENTITY_ALREADY_LINKED,
                "This chat account or OpenOctopus account is already linked on this platform",
            ) from exc
        resolved_user = await db.get(User, state_user_id)
        assert resolved_user is not None
        return resolved_user, redirect_path, False

    existing = await resolve_linked_identity(
        db,
        platform=channel,
        platform_user_id=profile.platform_user_id,
    )
    if existing is not None:
        existing_user_id = existing.user_id
        if profile.platform_username is not None and (
            existing.platform_username != profile.platform_username
        ):
            existing.platform_username = profile.platform_username
            await db.commit()
        else:
            await db.rollback()
        resolved = await db.get(User, existing_user_id)
        if resolved is None:
            raise AuthError(ErrorCode.USER_NOT_FOUND, "User not found")
        return resolved, redirect_path, True

    jti = secrets.token_urlsafe(32)
    expires_at = current + OAUTH_PENDING_TTL
    if db.in_transaction():
        await db.rollback()
    async with db.begin():
        db.add(
            PlatformLinkToken(
                id=uuid.uuid4(),
                token_hash=_sha256_digest(jti),
                platform=channel,
                platform_user_id=profile.platform_user_id,
                platform_username=profile.platform_username,
                source_chat_id=OAUTH_PENDING_SOURCE_CHAT_ID,
                dm_chat_id=None,
                expires_at=expires_at,
                created_at=current,
            )
        )
    pending_payload = _PendingOAuthPayload(
        jti=jti,
        platform=channel,
        platform_user_id=profile.platform_user_id,
        platform_username=profile.platform_username,
        display_name=profile.display_name,
        email=profile.email,
        redirect_path=redirect_path,
    )
    raw_pending_token = _encode_pending_oauth_token(
        payload=pending_payload,
        expires_at=expires_at,
    )
    return None, f"/oauth/complete?{urlencode({'token': raw_pending_token})}", False


async def inspect_pending_oauth(
    db: AsyncSession,
    *,
    raw_token: str,
    now: datetime | None = None,
) -> PendingOAuthInspection:
    current = now or datetime.now(UTC)
    _row, payload = await _load_valid_pending_oauth_token(
        db,
        raw_token=raw_token,
        now=current,
        for_update=False,
    )
    already_linked = (
        await resolve_linked_identity(
            db,
            platform=payload.platform,
            platform_user_id=payload.platform_user_id,
        )
    ) is not None
    email_exists = False
    if payload.email:
        email_exists = (
            await db.scalar(select(User.id).where(User.email == payload.email))
        ) is not None
    suggested_name = (
        payload.display_name
        or payload.platform_username
        or f"{payload.platform.capitalize()} User"
    )[:120]
    return PendingOAuthInspection(
        platform=payload.platform,
        platform_username=payload.platform_username,
        suggested_name=suggested_name,
        suggested_email=payload.email,
        email_exists=email_exists,
        expires_at=_row.expires_at,
        already_linked=already_linked,
        redirect_path=payload.redirect_path,
    )


async def complete_pending_oauth_register(
    db: AsyncSession,
    *,
    raw_token: str,
    email: str,
    name: str,
    password: str | None,
    admin_token: str | None,
    workspace_service: WorkspaceService,
    now: datetime | None = None,
) -> tuple[User, str]:
    current = now or datetime.now(UTC)
    config = await get_config_view(db)
    if db.in_transaction():
        await db.rollback()
    try:
        async with db.begin():
            row, payload = await _load_valid_pending_oauth_token(
                db,
                raw_token=raw_token,
                now=current,
                for_update=True,
            )
            existing_email = await db.scalar(select(User.id).where(User.email == email))
            if existing_email is not None:
                raise AuthError(ErrorCode.AUTH_EMAIL_TAKEN, "Email already in use")

            is_admin = False
            if admin_token is not None:
                settings = get_settings()
                is_admin = hmac.compare_digest(
                    admin_token.encode("utf-8"),
                    settings.admin_token.encode("utf-8"),
                )
            effective_password = password if password else secrets.token_urlsafe(32)
            created_user = await _create_user_locked(
                db,
                email=email,
                password=effective_password,
                name=name,
                is_admin=is_admin,
            )
            created_user_id = created_user.id
            await _link_identity_locked(
                db,
                user_id=created_user_id,
                platform=payload.platform,
                platform_user_id=payload.platform_user_id,
                platform_username=payload.platform_username,
                dm_chat_id=None,
                now=current,
            )
            row.consumed_at = current
            row.consumed_by_user_id = created_user_id
            await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        existing_email = await db.scalar(select(User.id).where(User.email == email))
        if existing_email is not None:
            raise AuthError(ErrorCode.AUTH_EMAIL_TAKEN, "Email already in use") from exc
        raise OpenOctopusError(
            ErrorCode.IDENTITY_ALREADY_LINKED,
            "This chat account is already linked to another user",
        ) from exc

    await workspace_service.write(
        db,
        user_id=created_user_id,
        path="SOUL.md",
        data=config.default_soul.encode(),
        if_none_match=True,
    )
    user = await db.get(User, created_user_id)
    assert user is not None
    return user, payload.redirect_path


async def complete_pending_oauth_link(
    db: AsyncSession,
    *,
    raw_token: str,
    user_id: UUID,
    now: datetime | None = None,
) -> tuple[UserPlatformIdentity, str]:
    current = now or datetime.now(UTC)
    if db.in_transaction():
        await db.rollback()
    try:
        async with db.begin():
            row, payload = await _load_valid_pending_oauth_token(
                db,
                raw_token=raw_token,
                now=current,
                for_update=True,
            )
            identity = await _link_identity_locked(
                db,
                user_id=user_id,
                platform=payload.platform,
                platform_user_id=payload.platform_user_id,
                platform_username=payload.platform_username,
                dm_chat_id=None,
                now=current,
            )
            row.consumed_at = current
            row.consumed_by_user_id = user_id
            await db.flush()
            return identity, payload.redirect_path
    except IntegrityError as exc:
        await db.rollback()
        raise OpenOctopusError(
            ErrorCode.IDENTITY_ALREADY_LINKED,
            "This chat account or OpenOctopus account is already linked on this platform",
        ) from exc


async def _load_valid_claim_token(
    db: AsyncSession,
    *,
    raw_token: str,
    now: datetime,
    for_update: bool,
) -> PlatformLinkToken:
    if not raw_token or len(raw_token) > 256:
        raise OpenOctopusError(
            ErrorCode.IDENTITY_LINK_INVALID,
            "Identity link token is invalid",
        )
    stmt = select(PlatformLinkToken).where(
        PlatformLinkToken.token_hash == _sha256_digest(raw_token),
        PlatformLinkToken.source_chat_id != OAUTH_PENDING_SOURCE_CHAT_ID,
    )
    if for_update:
        stmt = stmt.with_for_update()
    row = await db.scalar(stmt)
    if row is None or row.consumed_at is not None:
        raise OpenOctopusError(
            ErrorCode.IDENTITY_LINK_INVALID,
            "Identity link token is invalid or has already been used",
        )
    if row.expires_at <= now:
        raise OpenOctopusError(
            ErrorCode.IDENTITY_LINK_EXPIRED,
            "Identity link token has expired",
        )
    return row


async def _link_identity_locked(
    db: AsyncSession,
    *,
    user_id: UUID,
    platform: ExternalChannel,
    platform_user_id: str,
    platform_username: str | None,
    dm_chat_id: str | None,
    now: datetime,
) -> UserPlatformIdentity:
    existing_by_platform_user = await db.scalar(
        select(UserPlatformIdentity)
        .where(
            UserPlatformIdentity.platform == platform,
            UserPlatformIdentity.platform_user_id == platform_user_id,
        )
        .with_for_update()
    )
    if existing_by_platform_user is not None:
        if existing_by_platform_user.user_id != user_id:
            raise OpenOctopusError(
                ErrorCode.IDENTITY_ALREADY_LINKED,
                "This chat account is already linked to another user",
            )
        if platform_username is not None:
            existing_by_platform_user.platform_username = platform_username
        if dm_chat_id is not None:
            existing_by_platform_user.dm_chat_id = dm_chat_id
        return existing_by_platform_user

    existing_by_user = await db.scalar(
        select(UserPlatformIdentity)
        .where(
            UserPlatformIdentity.user_id == user_id,
            UserPlatformIdentity.platform == platform,
        )
        .with_for_update()
    )
    if existing_by_user is not None:
        raise OpenOctopusError(
            ErrorCode.IDENTITY_ALREADY_LINKED,
            "This user already has a linked identity on this platform",
        )

    identity = UserPlatformIdentity(
        id=uuid.uuid4(),
        user_id=user_id,
        platform=platform,
        platform_user_id=platform_user_id,
        platform_username=platform_username,
        dm_chat_id=dm_chat_id,
        linked_at=now,
    )
    db.add(identity)
    await db.flush()
    return identity


async def _create_user_locked(
    db: AsyncSession,
    *,
    email: str,
    password: str,
    name: str,
    is_admin: bool = False,
) -> User:
    password_hash = await hash_password_async(password)
    user_id = uuid.uuid4()
    await lock_uuid_identity(db, user_id)
    collision = await db.scalar(
        select(Session.id)
        .where(Session.id == user_id)
        .union_all(select(CronJob.id).where(CronJob.id == user_id))
        .limit(1)
    )
    if collision is not None:
        raise RuntimeError("Generated user identity is already reserved")
    user = User(
        id=user_id,
        email=email,
        password_hash=password_hash,
        name=name,
        is_admin=is_admin,
    )
    db.add(user)
    await db.flush()
    return user


async def _is_oauth_configured(
    db: AsyncSession,
    platform: ExternalChannel,
) -> bool:
    if platform == "discord":
        row = await db.get(DiscordConfig, SINGLETON_BOT_ROW_ID)
        return row is not None and bool(row.oauth_client_secret) and bool(
            row.oauth_client_id or row.application_id
        )
    if platform == "slack":
        slack = await db.get(SlackConfig, SINGLETON_BOT_ROW_ID)
        return (
            slack is not None
            and bool(slack.oauth_client_id)
            and bool(slack.oauth_client_secret)
        )
    return False


async def _load_oauth_credentials(
    db: AsyncSession,
    platform: ExternalChannel,
) -> tuple[str, str]:
    if platform == "discord":
        row = await db.get(DiscordConfig, SINGLETON_BOT_ROW_ID)
        if (
            row is None
            or not row.oauth_client_secret
            or not (row.oauth_client_id or row.application_id)
        ):
            raise OpenOctopusError(
                ErrorCode.CHANNEL_OAUTH_NOT_CONFIGURED,
                "Discord OAuth is not configured on this server",
            )
        return (row.oauth_client_id or row.application_id), row.oauth_client_secret

    if platform == "slack":
        slack = await db.get(SlackConfig, SINGLETON_BOT_ROW_ID)
        if (
            slack is None
            or not slack.oauth_client_id
            or not slack.oauth_client_secret
        ):
            raise OpenOctopusError(
                ErrorCode.CHANNEL_OAUTH_NOT_CONFIGURED,
                "Slack OAuth is not configured on this server",
            )
        return slack.oauth_client_id, slack.oauth_client_secret

    raise OpenOctopusError(
        ErrorCode.CHANNEL_OAUTH_NOT_CONFIGURED,
        "Telegram OAuth is not configured on this server",
    )
