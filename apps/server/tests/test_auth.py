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
    assert "share_org_models" not in body


async def test_register_and_login_post_signup_flag(
    api_client: httpx.AsyncClient,
) -> None:
    email = f"newflag-{uuid.uuid4().hex[:8]}@ovo-test.com"
    password = "RightPass123!"
    register = await api_client.post(
        "/api/v2/auth/register",
        json={"email": email, "password": password, "display_name": "New Flag"},
    )
    assert register.status_code == 201, register.text
    assert register.json()["is_new_user"] is True

    login = await api_client.post(
        "/api/v2/auth/login", json={"email": email, "password": password}
    )
    assert login.status_code == 200, login.text
    assert login.json()["is_new_user"] is False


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


async def test_change_password_and_change_email_flows(
    api_client: httpx.AsyncClient, settings: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uuid
    from typing import Any

    from ovo_server.api.v2 import auth as auth_api

    tag = uuid.uuid4().hex[:8]
    acct_email = f"acct-{tag}@example.com"
    taken_email = f"taken-{tag}@example.com"
    fresh_email = f"fresh-{tag}@example.com"
    verified_email = f"verified-{tag}@example.com"

    token, user = await register_user(
        api_client, email=acct_email, password="old-password-1"
    )

    # Wrong current password rejected.
    bad_pw = await api_client.post(
        "/api/v2/auth/me/change-password",
        headers=auth_header(token),
        json={"current_password": "wrong", "new_password": "new-password-2"},
    )
    assert bad_pw.status_code == 401

    # Valid change rotates token_version: new JWT works, old JWT is revoked.
    changed_pw = await api_client.post(
        "/api/v2/auth/me/change-password",
        headers=auth_header(token),
        json={"current_password": "old-password-1", "new_password": "new-password-2"},
    )
    assert changed_pw.status_code == 200, changed_pw.text
    new_token = changed_pw.json()["access_token"]
    assert (
        await api_client.get("/api/v2/auth/me", headers=auth_header(token))
    ).status_code == 401
    assert (
        await api_client.get("/api/v2/auth/me", headers=auth_header(new_token))
    ).status_code == 200

    # Register another user to verify 409 conflict.
    await register_user(api_client, email=taken_email, password="other-password-1")

    # Email disabled: change email works directly with password.
    monkeypatch.setattr(auth_api, "email_enabled", lambda _s: False)
    conflict = await api_client.post(
        "/api/v2/auth/me/change-email",
        headers=auth_header(new_token),
        json={"new_email": taken_email, "current_password": "new-password-2"},
    )
    assert conflict.status_code == 409

    ok_email = await api_client.post(
        "/api/v2/auth/me/change-email",
        headers=auth_header(new_token),
        json={"new_email": fresh_email, "current_password": "new-password-2"},
    )
    assert ok_email.status_code == 200, ok_email.text
    assert ok_email.json()["email"] == fresh_email

    # Email enabled: requires 6-digit OTP sent to the new address.
    sent_codes: list[str] = []

    def _fake_render(
        _settings: Any, *, new_email: str, code: str
    ) -> tuple[str, str]:
        sent_codes.append(code)
        return ("Confirm", f"<p>{new_email}: {code}</p>")

    async def _fake_send(*_args: Any, **_kwargs: Any) -> bool:
        return True

    monkeypatch.setattr(auth_api, "email_enabled", lambda _s: True)
    monkeypatch.setattr(auth_api, "render_change_email_otp_email", _fake_render)
    monkeypatch.setattr(auth_api, "send_email", _fake_send)

    send_resp = await api_client.post(
        "/api/v2/auth/me/change-email/send-code",
        headers=auth_header(new_token),
        json={"new_email": verified_email, "current_password": "new-password-2"},
    )
    assert send_resp.status_code == 200, send_resp.text
    assert send_resp.json()["sent"] is True
    assert len(sent_codes) == 1

    wrong_otp = await api_client.post(
        "/api/v2/auth/me/change-email",
        headers=auth_header(new_token),
        json={
            "new_email": verified_email,
            "current_password": "new-password-2",
            "verification_code": "000000" if sent_codes[0] != "000000" else "999999",
        },
    )
    assert wrong_otp.status_code == 400

    good_otp = await api_client.post(
        "/api/v2/auth/me/change-email",
        headers=auth_header(new_token),
        json={
            "new_email": verified_email,
            "current_password": "new-password-2",
            "verification_code": sent_codes[0],
        },
    )
    assert good_otp.status_code == 200, good_otp.text
    assert good_otp.json()["email"] == verified_email
    assert good_otp.json()["email_verified"] is True
    assert user["id"] == good_otp.json()["id"]
    del settings
