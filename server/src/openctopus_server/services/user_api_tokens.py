"""Personal Access Token (PAT) issuance, authentication, and revocation.

Raw ``ovo_pat_...`` tokens are shown exactly once at creation; the database
only stores a SHA-256 hash plus a 12-character display prefix.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.db.models import User, UserApiToken
from openctopus_server.dto.tokens import PatScope, TokenCreateRequest, TokenItem
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import AuthError, OpenOctopusError

PAT_PREFIX = "ovo_pat_"
ALLOWED_SCOPES: frozenset[str] = frozenset({"read", "chat", "manage_personal", "admin"})
LAST_USED_THROTTLE = timedelta(seconds=60)


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_raw_token() -> str:
    return PAT_PREFIX + secrets.token_urlsafe(32)


async def issue(
    db: AsyncSession,
    *,
    user: User,
    request: TokenCreateRequest,
    now: datetime | None = None,
) -> tuple[TokenItem, str]:
    """Create one PAT and return its masked item plus the one-time raw value."""
    current = _now_utc(now)
    scopes = list(dict.fromkeys(request.scopes))
    if "admin" in scopes and not user.is_admin:
        raise AuthError(ErrorCode.AUTH_FORBIDDEN, "The admin scope requires an admin account")
    raw_token = generate_raw_token()
    row = UserApiToken(
        id=uuid.uuid4(),
        user_id=user.id,
        name=request.name,
        token_prefix=raw_token[:12],
        token_hash=hash_token(raw_token),
        scopes=scopes,
        last_used_at=None,
        expires_at=(
            current + timedelta(days=request.expires_in_days)
            if request.expires_in_days is not None
            else None
        ),
        revoked_at=None,
        created_at=current,
    )
    db.add(row)
    await db.commit()
    return _item(row, now=current), raw_token


async def list_for_user(
    db: AsyncSession,
    *,
    user_id: UUID,
    now: datetime | None = None,
) -> list[TokenItem]:
    current = _now_utc(now)
    rows = (
        await db.scalars(
            select(UserApiToken)
            .where(UserApiToken.user_id == user_id)
            .order_by(UserApiToken.created_at.desc(), UserApiToken.id.desc())
        )
    ).all()
    return [_item(row, now=current) for row in rows]


async def revoke(
    db: AsyncSession,
    *,
    user_id: UUID,
    token_id: UUID,
    now: datetime | None = None,
) -> None:
    current = _now_utc(now)
    result = await db.execute(
        update(UserApiToken)
        .where(UserApiToken.id == token_id, UserApiToken.user_id == user_id)
        .values(revoked_at=current)
    )
    if not result.rowcount:  # type: ignore[attr-defined]
        raise OpenOctopusError(ErrorCode.NOT_FOUND, "Token not found")
    await db.commit()


async def authenticate_pat(
    db: AsyncSession,
    raw_token: str,
    *,
    now: datetime | None = None,
) -> UserApiToken | None:
    """Resolve a live PAT row, throttling ``last_used_at`` writes."""
    current = _now_utc(now)
    row = await db.scalar(
        select(UserApiToken).where(UserApiToken.token_hash == hash_token(raw_token))
    )
    if row is None or row.revoked_at is not None:
        return None
    if row.expires_at is not None and row.expires_at <= current:
        return None
    if row.last_used_at is None or row.last_used_at < current - LAST_USED_THROTTLE:
        await db.execute(
            update(UserApiToken).where(UserApiToken.id == row.id).values(last_used_at=current)
        )
        await db.commit()
    return row


def _item(row: UserApiToken, *, now: datetime) -> TokenItem:
    return TokenItem(
        id=row.id,
        name=row.name,
        token_prefix=row.token_prefix,
        scopes=cast(list[PatScope], list(row.scopes)),
        status=_status(row, now=now),
        last_used_at=row.last_used_at,
        expires_at=row.expires_at,
        revoked_at=row.revoked_at,
        created_at=row.created_at,
    )


def _status(row: UserApiToken, *, now: datetime) -> str:
    if row.revoked_at is not None:
        return "revoked"
    if row.expires_at is not None and row.expires_at <= now:
        return "expired"
    return "active"


def _now_utc(value: datetime | None) -> datetime:
    current = value or datetime.now(UTC)
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return current.astimezone(UTC)
