from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.config import get_settings
from openctopus_server.db.models import AuthEmailToken, User
from openctopus_server.services import email as email_service

_TOKEN = re.compile(r"token=([A-Za-z0-9_-]+)")


def _token_from(subject: str) -> str:
    match = _TOKEN.search(subject)
    assert match is not None
    return match.group(1)


@pytest.fixture
def sent_emails() -> list[tuple[str, str, str, str]]:
    return []


@pytest.fixture
def email_enabled_env(
    monkeypatch: pytest.MonkeyPatch, sent_emails: list[tuple[str, str, str, str]]
) -> None:
    monkeypatch.setenv("OPENOCTOPUS_EMAIL_PROVIDER", "resend")
    monkeypatch.setenv("OPENOCTOPUS_EMAIL_FROM", "OpenOctopus <noreply@test.com>")
    monkeypatch.setenv("OPENOCTOPUS_RESEND_API_KEY", "re_test_key")

    async def capture(to: str, subject: str, text: str, html: str) -> None:
        sent_emails.append((to, subject, text, html))

    monkeypatch.setattr(email_service, "_SENDER", capture)
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_register_sends_verification_and_verify_is_one_shot(
    async_client, pg_engine, email_enabled_env, sent_emails
) -> None:
    response = await async_client.post(
        "/api/auth/register",
        json={"email": "verify@test.com", "password": "testpassword", "name": "Verify"},
    )
    assert response.status_code == 201, response.text
    assert response.json()["user"]["email_verified"] is False
    assert len(sent_emails) == 1
    to, subject, text, _html = sent_emails[0]
    assert to == "verify@test.com"
    assert "Verify your OpenOctopus email" in subject
    token = _token_from(text)

    verified = await async_client.post("/api/auth/verify-email", json={"token": token})
    assert verified.status_code == 200, verified.text
    assert verified.json() == {"accepted": True}

    me = await async_client.get("/api/me")
    assert me.status_code == 200
    assert me.json()["email_verified"] is True

    reused = await async_client.post("/api/auth/verify-email", json={"token": token})
    assert reused.status_code == 400
    assert reused.json()["code"] == "auth_email_token_invalid"


@pytest.mark.asyncio
async def test_expired_verification_token_is_rejected(
    async_client, pg_engine, email_enabled_env, sent_emails
) -> None:
    response = await async_client.post(
        "/api/auth/register",
        json={"email": "expired@test.com", "password": "testpassword", "name": "Expired"},
    )
    assert response.status_code == 201
    token = _token_from(sent_emails[0][2])
    async with AsyncSession(pg_engine) as db:
        await db.execute(
            update(AuthEmailToken)
            .where(AuthEmailToken.purpose == "verify_email")
            .values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )
        await db.commit()
    rejected = await async_client.post("/api/auth/verify-email", json={"token": token})
    assert rejected.status_code == 400


@pytest.mark.asyncio
async def test_forgot_password_is_enumeration_safe_and_resets(
    async_client, pg_engine, email_enabled_env, sent_emails
) -> None:
    registered = await async_client.post(
        "/api/auth/register",
        json={"email": "reset@test.com", "password": "oldpassword", "name": "Reset"},
    )
    assert registered.status_code == 201
    sent_emails.clear()

    unknown = await async_client.post(
        "/api/auth/forgot-password", json={"email": "nobody@test.com"}
    )
    assert unknown.status_code == 202
    assert unknown.json() == {"accepted": True}
    assert sent_emails == []

    first = await async_client.post(
        "/api/auth/forgot-password", json={"email": "reset@test.com"}
    )
    assert first.status_code == 202
    assert len(sent_emails) == 1

    # Immediate repeat is accepted but suppressed by the 60s cooldown.
    repeat = await async_client.post(
        "/api/auth/forgot-password", json={"email": "reset@test.com"}
    )
    assert repeat.status_code == 202
    assert len(sent_emails) == 1

    token = _token_from(sent_emails[0][2])
    reset = await async_client.post(
        "/api/auth/reset-password",
        json={"token": token, "new_password": "newpassword"},
    )
    assert reset.status_code == 204, reset.text

    old_login = await async_client.post(
        "/api/auth/login", json={"email": "reset@test.com", "password": "oldpassword"}
    )
    assert old_login.status_code == 401
    new_login = await async_client.post(
        "/api/auth/login", json={"email": "reset@test.com", "password": "newpassword"}
    )
    assert new_login.status_code == 200

    reused = await async_client.post(
        "/api/auth/reset-password",
        json={"token": token, "new_password": "anotherpass"},
    )
    assert reused.status_code == 400


@pytest.mark.asyncio
async def test_reset_invalidates_other_outstanding_reset_tokens(
    async_client, pg_engine, email_enabled_env, sent_emails
) -> None:
    registered = await async_client.post(
        "/api/auth/register",
        json={"email": "multi@test.com", "password": "oldpassword", "name": "Multi"},
    )
    assert registered.status_code == 201
    sent_emails.clear()

    await async_client.post(
        "/api/auth/forgot-password", json={"email": "multi@test.com"}
    )
    first_token = _token_from(sent_emails[-1][2])

    async with AsyncSession(pg_engine) as db:
        await db.execute(
            update(AuthEmailToken)
            .where(AuthEmailToken.purpose == "reset_password")
            .values(created_at=datetime.now(UTC) - timedelta(minutes=2))
        )
        await db.commit()
    await async_client.post(
        "/api/auth/forgot-password", json={"email": "multi@test.com"}
    )
    second_token = _token_from(sent_emails[-1][2])
    assert second_token != first_token

    reset = await async_client.post(
        "/api/auth/reset-password",
        json={"token": second_token, "new_password": "newpassword"},
    )
    assert reset.status_code == 204

    stale = await async_client.post(
        "/api/auth/reset-password",
        json={"token": first_token, "new_password": "anotherpass"},
    )
    assert stale.status_code == 400


@pytest.mark.asyncio
async def test_email_disabled_keeps_registration_and_forgot_password_silent(
    async_client, pg_engine, monkeypatch, sent_emails
) -> None:
    monkeypatch.setenv("OPENOCTOPUS_EMAIL_PROVIDER", "none")

    async def capture(to: str, subject: str, text: str, html: str) -> None:
        sent_emails.append((to, subject, text, html))

    monkeypatch.setattr(email_service, "_SENDER", capture)
    get_settings.cache_clear()

    registered = await async_client.post(
        "/api/auth/register",
        json={"email": "silent@test.com", "password": "testpassword", "name": "Silent"},
    )
    assert registered.status_code == 201
    assert registered.json()["user"]["email_verified"] is False
    assert sent_emails == []

    providers = await async_client.get("/api/auth/oauth-providers")
    assert providers.status_code == 200
    assert providers.json()["email_enabled"] is False

    forgot = await async_client.post(
        "/api/auth/forgot-password", json={"email": "silent@test.com"}
    )
    assert forgot.status_code == 202
    assert sent_emails == []


@pytest.mark.asyncio
async def test_strong_verification_withholds_session_until_verified(
    async_client, pg_engine, email_enabled_env, sent_emails, monkeypatch
) -> None:
    monkeypatch.setenv("OPENOCTOPUS_REQUIRE_EMAIL_VERIFICATION", "true")
    get_settings.cache_clear()

    registered = await async_client.post(
        "/api/auth/register",
        json={"email": "strong@test.com", "password": "testpassword", "name": "Strong"},
    )
    assert registered.status_code == 201
    assert registered.json()["jwt"] == ""
    assert "set-cookie" not in {key.lower() for key in registered.headers}

    blocked = await async_client.post(
        "/api/auth/login",
        json={"email": "strong@test.com", "password": "testpassword"},
    )
    assert blocked.status_code == 403
    assert blocked.json()["code"] == "auth_email_unverified"

    token = _token_from(sent_emails[0][2])
    verified = await async_client.post("/api/auth/verify-email", json={"token": token})
    assert verified.status_code == 200

    allowed = await async_client.post(
        "/api/auth/login",
        json={"email": "strong@test.com", "password": "testpassword"},
    )
    assert allowed.status_code == 200
    assert allowed.json()["user"]["email_verified"] is True


@pytest.mark.asyncio
async def test_resend_verification_cooldown_and_verified_noop(
    async_client, pg_engine, email_enabled_env, sent_emails
) -> None:
    registered = await async_client.post(
        "/api/auth/register",
        json={"email": "resend@test.com", "password": "testpassword", "name": "Resend"},
    )
    assert registered.status_code == 201
    assert len(sent_emails) == 1
    assert (
        await async_client.get("/api/auth/oauth-providers")
    ).json()["email_enabled"] is True

    first = await async_client.post("/api/auth/resend-verification")
    assert first.status_code == 202
    assert len(sent_emails) == 1

    token = _token_from(sent_emails[0][2])
    assert (
        await async_client.post("/api/auth/verify-email", json={"token": token})
    ).status_code == 200
    after = await async_client.post("/api/auth/resend-verification")
    assert after.status_code == 202
    assert len(sent_emails) == 1


@pytest.mark.asyncio
async def test_anonymous_resend_verification_by_email(
    async_client, pg_engine, email_enabled_env, sent_emails
) -> None:
    registered = await async_client.post(
        "/api/auth/register",
        json={"email": "anon-resend@test.com", "password": "testpassword", "name": "Anon"},
    )
    assert registered.status_code == 201
    sent_emails.clear()

    # Drop the session cookie so the caller is fully anonymous.
    async_client.cookies.clear()

    # An unknown address is accepted identically (enumeration-safe).
    unknown = await async_client.post(
        "/api/auth/resend-verification", json={"email": "nobody@test.com"}
    )
    assert unknown.status_code == 202, unknown.text
    assert unknown.json() == {"accepted": True}
    assert sent_emails == []

    # Missing email while anonymous is a client error.
    missing = await async_client.post("/api/auth/resend-verification")
    assert missing.status_code == 401, missing.text
    assert missing.json()["code"] == "auth_unauthorized"

    # Within the registration cooldown the anonymous resend is accepted but suppressed.
    suppressed = await async_client.post(
        "/api/auth/resend-verification", json={"email": "anon-resend@test.com"}
    )
    assert suppressed.status_code == 202
    assert sent_emails == []

    # Age the registration token past the 60s cooldown, then resend anonymously.
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        await db.execute(
            update(AuthEmailToken)
            .where(AuthEmailToken.purpose == "verify_email")
            .values(created_at=datetime.now(UTC) - timedelta(minutes=5))
        )
        await db.commit()

    resent = await async_client.post(
        "/api/auth/resend-verification", json={"email": "anon-resend@test.com"}
    )
    assert resent.status_code == 202, resent.text
    assert len(sent_emails) == 1
    to, subject, _text, _html = sent_emails[0]
    assert to == "anon-resend@test.com"
    assert "Verify your OpenOctopus email" in subject

    # A verified account is a silent no-op for anonymous callers as well.
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        row = await db.scalar(select(User).where(User.email == "anon-resend@test.com"))
        assert row is not None
        row.email_verified_at = datetime.now(UTC)
        await db.commit()

    verified_resend = await async_client.post(
        "/api/auth/resend-verification", json={"email": "anon-resend@test.com"}
    )
    assert verified_resend.status_code == 202
    assert len(sent_emails) == 1


async def _user(db: AsyncSession, email: str) -> Any:
    return (await db.scalars(select(User).where(User.email == email))).one()
