"""One-shot hashed tokens for email verification and password reset."""

from __future__ import annotations

import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.db.models import AuthEmailToken, User

Purpose = Literal["verify_email", "reset_password"]

VERIFY_EMAIL_TTL = timedelta(hours=24)
RESET_PASSWORD_TTL = timedelta(minutes=30)
RESEND_COOLDOWN = timedelta(seconds=60)
_TOKEN_TTL: dict[Purpose, timedelta] = {
    "verify_email": VERIFY_EMAIL_TTL,
    "reset_password": RESET_PASSWORD_TTL,
}


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def issue_token(
    db: AsyncSession,
    *,
    user: User,
    purpose: Purpose,
    cooldown: bool = True,
) -> str | None:
    """Return a fresh raw token, or None while the resend cooldown is active."""
    now = datetime.now(UTC)
    if cooldown:
        recent = await db.scalar(
            select(AuthEmailToken.id)
            .where(
                AuthEmailToken.user_id == user.id,
                AuthEmailToken.purpose == purpose,
                AuthEmailToken.created_at > now - RESEND_COOLDOWN,
            )
            .limit(1)
        )
        if recent is not None:
            return None

    token = secrets.token_urlsafe(32)
    db.add(
        AuthEmailToken(
            user_id=user.id,
            purpose=purpose,
            token_hash=_hash(token),
            expires_at=now + _TOKEN_TTL[purpose],
        )
    )
    await db.commit()
    return token


async def consume_token(
    db: AsyncSession, *, token: str, purpose: Purpose
) -> UUID | None:
    """Atomically consume one live token and return its user id."""
    now = datetime.now(UTC)
    result = await db.execute(
        update(AuthEmailToken)
        .where(
            AuthEmailToken.token_hash == _hash(token),
            AuthEmailToken.purpose == purpose,
            AuthEmailToken.consumed_at.is_(None),
            AuthEmailToken.expires_at > now,
        )
        .values(consumed_at=now)
        .returning(AuthEmailToken.user_id)
    )
    return result.scalar_one_or_none()


async def invalidate_tokens(
    db: AsyncSession, *, user_id: UUID, purpose: Purpose
) -> None:
    await db.execute(
        update(AuthEmailToken)
        .where(
            AuthEmailToken.user_id == user_id,
            AuthEmailToken.purpose == purpose,
            AuthEmailToken.consumed_at.is_(None),
        )
        .values(consumed_at=datetime.now(UTC))
    )
