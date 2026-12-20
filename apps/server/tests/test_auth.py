"""Auth endpoint tests against the real server + real PostgreSQL.

Covers: registration (with automatic Personal Space), login, /me, PAT
lifecycle (create → list → use → revoke) and failure modes.
"""

from __future__ import annotations

import uuid
from datetime import UTC

import httpx
import pytest

from tests.conftest import auth_header, register_user


async def test_register_creates_user_and_personal_space(
    api_client: httpx.AsyncClient,
) -> None:
    token, user = await register_user(api_client, display_name="Alice")
    assert token
    assert user["email"].endswith("@ovo-test.com")
    assert user["display_name"] == "Alice"

    # The JWT works immediately.
    me = await api_client.get("/api/v2/auth/me", headers=auth_header(token))
    assert me.status_code == 200
    assert me.json()["id"] == user["id"]

    # Personal Space exists automatically.
    space = await api_client.get("/api/v2/teams/me/space", headers=auth_header(token))
    assert space.status_code == 200
    body = space.json()
    assert body["is_personal"] is True
    assert body["allow_member_byok"] is True


async def test_duplicate_email_conflicts(api_client: httpx.AsyncClient) -> None:
    email = f"dup-{uuid.uuid4().hex[:8]}@ovo-test.com"
    _, first = await register_user(api_client, email=email)
    assert first["email"] == email

    again = await api_client.post(
        "/api/v2/auth/register",
        json={"email": email, "password": "AnotherPass1!", "display_name": "Alice2"},
    )
    assert again.status_code == 409


async def test_login_wrong_password_401(api_client: httpx.AsyncClient) -> None:
    email = f"login-{uuid.uuid4().hex[:8]}@ovo-test.com"
    await register_user(api_client, email=email, password="RightPass123!")

    bad = await api_client.post(
        "/api/v2/auth/login", json={"email": email, "password": "WrongPass123!"}
    )
    assert bad.status_code == 401

    unknown = await api_client.post(
        "/api/v2/auth/login", json={"email": "nobody@ovo-test.com", "password": "Whatever123!"}
    )
    assert unknown.status_code == 401

    good = await api_client.post(
        "/api/v2/auth/login", json={"email": email, "password": "RightPass123!"}
    )
    assert good.status_code == 200
    assert good.json()["access_token"]


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Basic dXNlcjpwYXNz"},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer not-a-real-token"},
    ],
)
async def test_unauthenticated_requests_rejected(
    api_client: httpx.AsyncClient, headers: dict[str, str]
) -> None:
    response = await api_client.get("/api/v2/auth/me", headers=headers)
    assert response.status_code == 401


async def test_pat_lifecycle(api_client: httpx.AsyncClient) -> None:
    token, _ = await register_user(api_client)

    # Create a PAT — plaintext returned exactly once.
    created = await api_client.post(
        "/api/v2/tokens",
        headers=auth_header(token),
        json={"name": "ci-bot"},
    )
    assert created.status_code == 201
    body = created.json()
    pat = body["token"]
    assert pat.startswith("ovo_pat_")

    # Listing never exposes the plaintext.
    listing = await api_client.get("/api/v2/tokens", headers=auth_header(token))
    assert listing.status_code == 200
    assert pat not in listing.text

    # The PAT authenticates API calls.
    me = await api_client.get("/api/v2/auth/me", headers=auth_header(pat))
    assert me.status_code == 200

    # Revoke — subsequent PAT use is 401.
    revoked = await api_client.delete(
        f"/api/v2/tokens/{body['id']}", headers=auth_header(token)
    )
    assert revoked.status_code == 204

    after = await api_client.get("/api/v2/auth/me", headers=auth_header(pat))
    assert after.status_code == 401


async def test_pat_expiry_is_enforced(api_client: httpx.AsyncClient) -> None:
    from datetime import datetime, timedelta

    token, _ = await register_user(api_client)
    expired_at = datetime.now(UTC) - timedelta(minutes=5)

    created = await api_client.post(
        "/api/v2/tokens",
        headers=auth_header(token),
        json={"name": "already-expired", "expires_at": expired_at.isoformat()},
    )
    assert created.status_code == 201
    pat = created.json()["token"]

    me = await api_client.get("/api/v2/auth/me", headers=auth_header(pat))
    assert me.status_code == 401
