"""Step 7 auth tests against the real server + real PostgreSQL.

Covers: the OAuth providers endpoint, Google verified-email auto-linking
(existing + new users) with single-use login codes, Discord/unverified-email
pending flows that NEVER auto-merge, ``complete-email`` / ``verify-link``
ownership verification, ``verify-email`` + ``resend-verification``,
anti-enumeration ``forgot-password``, and ``reset-password`` single-use
revocation (old JWT and all PATs die immediately).

The provider HTTP exchange is stubbed via the ``fetch_oauth_profile`` seam and
email delivery via the ``set_email_sender`` test hook — zero external network.
"""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Iterator
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
import pytest

# Configure both providers BEFORE the session-scoped server resolves Settings.
os.environ.setdefault("OVO_GOOGLE_OAUTH_CLIENT_ID", "test-google-client-id")
os.environ.setdefault("OVO_GOOGLE_OAUTH_CLIENT_SECRET", "test-google-client-secret")
os.environ.setdefault("OVO_DISCORD_OAUTH_CLIENT_ID", "test-discord-client-id")
os.environ.setdefault("OVO_DISCORD_OAUTH_CLIENT_SECRET", "test-discord-client-secret")

from ovo_server.core.config import Settings  # noqa: E402
from ovo_server.models import OAuthIdentity, User  # noqa: E402
from ovo_server.services import email_service, oauth_service  # noqa: E402
from tests.conftest import Database, auth_header, register_user  # noqa: E402

_LINK_TOKEN_RE = re.compile(r"link_token=([A-Za-z0-9_\-]+)")
_VERIFY_TOKEN_RE = re.compile(r"verify-email\?token=([A-Za-z0-9_\-]+)")
_RESET_TOKEN_RE = re.compile(r"reset-password\?token=([A-Za-z0-9_\-]+)")


class CapturedEmail:
    """Test sender hook: records ``(to, subject, html)`` without network."""

    def __init__(self) -> None:
        self.items: list[tuple[str, str, str]] = []

    async def __call__(self, settings: Settings, to: str, subject: str, html_body: str) -> None:
        self.items.append((to, subject, html_body))


@pytest.fixture
def capture_email() -> Iterator[CapturedEmail]:
    captured = CapturedEmail()
    email_service.set_email_sender(captured)
    try:
        yield captured
    finally:
        email_service.set_email_sender(None)


def install_profile(
    monkeypatch: pytest.MonkeyPatch,
    *,
    provider: str,
    provider_user_id: str,
    email: str = "",
    email_verified: bool = False,
    display_name: str = "OAuth User",
) -> None:
    """Stub the module-level ``fetch_oauth_profile`` seam (no internet)."""

    async def fake_fetch(
        prov: str, code: str, redirect_uri: str, settings: Settings
    ) -> oauth_service.OAuthProfile:
        return oauth_service.OAuthProfile(
            provider=prov,
            provider_user_id=provider_user_id,
            email=email,
            email_verified=email_verified,
            display_name=display_name,
        )

    monkeypatch.setattr(oauth_service, "fetch_oauth_profile", fake_fetch)


async def run_oauth_callback(client: httpx.AsyncClient, provider: str) -> str:
    """Start a flow, then hit the callback with a stubbed code; return Location."""
    start = await client.get(f"/api/v2/auth/oauth/{provider}/start")
    assert start.status_code == 200, start.text
    state = str(start.json()["state"])
    callback = await client.get(
        f"/api/v2/auth/oauth/{provider}/callback",
        params={"code": "stub-auth-code", "state": state},
        follow_redirects=False,
    )
    assert callback.status_code == 302, callback.text
    return str(callback.headers["location"])


def fragment_param(location: str, name: str) -> str:
    """Extract a query parameter from the HashRouter fragment of a Location."""
    fragment = urlsplit(location).fragment
    values = parse_qs(urlsplit(fragment).query).get(name)
    assert values, f"missing {name!r} in {location!r}"
    return unquote(values[0])


# -- providers endpoint ---------------------------------------------------------------


async def test_oauth_providers_endpoint(api_client: httpx.AsyncClient) -> None:
    response = await api_client.get("/api/v2/auth/oauth/providers")
    assert response.status_code == 200
    body = response.json()
    assert {"google", "discord"} <= set(body["providers"])
    assert body["email_enabled"] is False  # email_provider defaults to "none"

    # Unsupported provider -> 404 on start.
    unknown = await api_client.get("/api/v2/auth/oauth/github/start")
    assert unknown.status_code == 404

    # redirect=True answers with a real 302 to the provider.
    redir = await api_client.get(
        "/api/v2/auth/oauth/google/start", params={"redirect": "true"}, follow_redirects=False
    )
    assert redir.status_code == 302
    assert redir.headers["location"].startswith("https://accounts.google.com/")


# -- Google verified email: auto-link existing + create new --------------------------


async def test_google_verified_email_links_existing_user(
    api_client: httpx.AsyncClient, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    email = f"oauth-existing-{uuid.uuid4().hex[:8]}@ovo-test.com"
    token, user = await register_user(api_client, email=email, display_name="Existing User")

    install_profile(
        monkeypatch,
        provider="google",
        provider_user_id=f"g-{uuid.uuid4().hex[:12]}",
        email=email,
        email_verified=True,
        display_name="Existing User",
    )
    location = await run_oauth_callback(api_client, "google")
    assert "#/oauth/complete?code=" in location

    code = fragment_param(location, "code")
    exchange = await api_client.post("/api/v2/auth/oauth/exchange", json={"code": code})
    assert exchange.status_code == 200, exchange.text
    body = exchange.json()
    assert body["user"]["id"] == user["id"]  # same account — no duplicate
    assert body["user"]["email"] == email
    assert body["user"]["email_verified"] is True
    assert body["is_new_user"] is False

    # Replay of the single-use login code fails.
    replay = await api_client.post("/api/v2/auth/oauth/exchange", json={"code": code})
    assert replay.status_code == 400

    # The new JWT works immediately.
    me = await api_client.get("/api/v2/auth/me", headers=auth_header(body["access_token"]))
    assert me.status_code == 200
    assert me.json()["email_verified"] is True

    # DB: identity attached exactly once, user marked verified.
    from sqlalchemy import func, select

    async with database.session() as session:
        user_id = uuid.UUID(str(user["id"]))
        identities = (
            await session.execute(
                select(OAuthIdentity).where(
                    OAuthIdentity.provider == "google",
                    OAuthIdentity.user_id == user_id,
                )
            )
        ).scalars().all()
        assert len(identities) == 1
        assert str(identities[0].user_id) == str(user_id)
        db_user = await session.get(User, user_id)
        assert db_user is not None
        assert db_user.email_verified is True
        count = await session.scalar(
            select(func.count()).select_from(User).where(User.email == email)
        )
        assert count == 1


async def test_google_verified_email_creates_new_user(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    email = f"oauth-new-{uuid.uuid4().hex[:8]}@ovo-test.com"
    install_profile(
        monkeypatch,
        provider="google",
        provider_user_id=f"g-{uuid.uuid4().hex[:12]}",
        email=email,
        email_verified=True,
        display_name="Brand New User",
    )
    location = await run_oauth_callback(api_client, "google")
    assert "#/oauth/complete?code=" in location

    exchange = await api_client.post(
        "/api/v2/auth/oauth/exchange", json={"code": fragment_param(location, "code")}
    )
    assert exchange.status_code == 200, exchange.text
    body = exchange.json()
    assert body["user"]["email"] == email
    assert body["user"]["email_verified"] is True
    assert body["is_new_user"] is True

    # Personal Space was created automatically.
    space = await api_client.get(
        "/api/v2/teams/me/space", headers=auth_header(body["access_token"])
    )
    assert space.status_code == 200
    assert space.json()["is_personal"] is True


# -- Discord / unverified email: NEVER auto-merge ------------------------------------


async def test_discord_never_auto_merges_into_existing_user(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    email = f"discord-{uuid.uuid4().hex[:8]}@ovo-test.com"
    token, user = await register_user(api_client, email=email, display_name="Discord User")

    install_profile(
        monkeypatch,
        provider="discord",
        provider_user_id=f"d-{uuid.uuid4().hex[:12]}",
        email=email,
        email_verified=True,  # even a VERIFIED email must not auto-merge on Discord
        display_name="Discord Name",
    )
    location = await run_oauth_callback(api_client, "discord")
    assert "#/oauth/complete?pending=" in location
    assert "code=" not in location  # no login code was minted

    pending = fragment_param(location, "pending")
    # No identity was attached to the existing user.
    me = await api_client.get("/api/v2/auth/me", headers=auth_header(token))
    assert me.status_code == 200
    assert me.json()["email_verified"] is False

    # Completing with the SAME email hits the existing account — email delivery
    # is disabled, so it must fail cleanly without merging.
    complete = await api_client.post(
        "/api/v2/auth/oauth/complete-email", json={"pending_token": pending, "email": email}
    )
    assert complete.status_code == 400
    assert complete.json()["detail"]["error"] == "email_verification_required"


async def test_google_unverified_email_goes_pending(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_profile(
        monkeypatch,
        provider="google",
        provider_user_id=f"g-unverified-{uuid.uuid4().hex[:12]}",
        email="",
        email_verified=False,
        display_name="Unverified Google",
    )
    location = await run_oauth_callback(api_client, "google")
    assert "#/oauth/complete?pending=" in location
    assert "code=" not in location


# -- complete-email / verify-link ------------------------------------------------------


async def test_complete_email_existing_user_then_verify_link(
    api_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    email = f"link-existing-{uuid.uuid4().hex[:8]}@ovo-test.com"
    token, user = await register_user(api_client, email=email, display_name="Link User")

    captured = CapturedEmail()
    email_service.set_email_sender(captured)
    try:
        install_profile(
            monkeypatch,
            provider="discord",
            provider_user_id=f"d-link-{uuid.uuid4().hex[:12]}",
            email="something-else@example.com",
            email_verified=True,
            display_name="Link Name",
        )
        location = await run_oauth_callback(api_client, "discord")
        pending = fragment_param(location, "pending")

        # Existing account: verification email, never an immediate merge.
        complete = await api_client.post(
            "/api/v2/auth/oauth/complete-email", json={"pending_token": pending, "email": email}
        )
        assert complete.status_code == 200, complete.text
        assert complete.json()["status"] == "verification_sent"
        assert complete.json()["email"] == email
        assert len(captured.items) == 1

        # The account is still unlinked until the emailed token is redeemed.
        me = await api_client.get("/api/v2/auth/me", headers=auth_header(token))
        assert me.json()["email_verified"] is False

        match = _LINK_TOKEN_RE.search(captured.items[0][2])
        assert match is not None, "email contains no link token"
        link_token = unquote(match.group(1))

        verify = await api_client.post(
            "/api/v2/auth/oauth/verify-link", json={"token": link_token}
        )
        assert verify.status_code == 200, verify.text
        body = verify.json()
        assert body["user"]["id"] == user["id"]
        assert body["user"]["email_verified"] is True
        assert body["is_new_user"] is False

        # Replay of the single-use link token fails.
        replay = await api_client.post(
            "/api/v2/auth/oauth/verify-link", json={"token": link_token}
        )
        assert replay.status_code == 400
    finally:
        email_service.set_email_sender(None)


async def test_complete_email_new_user_email_disabled_creates_unverified(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_profile(
        monkeypatch,
        provider="discord",
        provider_user_id=f"d-new-{uuid.uuid4().hex[:12]}",
        email="",
        email_verified=False,
        display_name="New Discord User",
    )
    location = await run_oauth_callback(api_client, "discord")
    pending = fragment_param(location, "pending")

    email = f"newuser-{uuid.uuid4().hex[:8]}@ovo-test.com"
    complete = await api_client.post(
        "/api/v2/auth/oauth/complete-email", json={"pending_token": pending, "email": email}
    )
    assert complete.status_code == 200, complete.text
    body = complete.json()
    assert body["status"] == "authenticated"
    assert body["is_new_user"] is True
    auth = body["auth"]
    assert auth["user"]["email"] == email
    assert auth["user"]["email_verified"] is False
    assert auth["access_token"]
    assert auth["is_new_user"] is True

    me = await api_client.get("/api/v2/auth/me", headers=auth_header(auth["access_token"]))
    assert me.status_code == 200
    assert me.json()["email_verified"] is False


async def test_complete_email_new_user_email_enabled_then_verify_link(
    api_client: httpx.AsyncClient,
    capture_email: CapturedEmail,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_profile(
        monkeypatch,
        provider="google",
        provider_user_id=f"g-linknew-{uuid.uuid4().hex[:12]}",
        email="",
        email_verified=False,
        display_name="Google New",
    )
    location = await run_oauth_callback(api_client, "google")
    pending = fragment_param(location, "pending")

    email = f"verify-new-{uuid.uuid4().hex[:8]}@ovo-test.com"
    complete = await api_client.post(
        "/api/v2/auth/oauth/complete-email", json={"pending_token": pending, "email": email}
    )
    assert complete.status_code == 200, complete.text
    assert complete.json()["status"] == "verification_sent"
    assert len(capture_email.items) == 1

    match = _LINK_TOKEN_RE.search(capture_email.items[0][2])
    assert match is not None
    verify = await api_client.post(
        "/api/v2/auth/oauth/verify-link", json={"token": unquote(match.group(1))}
    )
    assert verify.status_code == 200, verify.text
    assert verify.json()["user"]["email"] == email
    assert verify.json()["user"]["email_verified"] is True
    assert verify.json()["is_new_user"] is True


# -- email verification ------------------------------------------------------------------


async def test_resend_and_verify_email(api_client: httpx.AsyncClient) -> None:
    email = f"verify-{uuid.uuid4().hex[:8]}@ovo-test.com"
    token, _ = await register_user(api_client, email=email)

    captured: list[tuple[str, str, str]] = []

    async def hook(settings: Settings, to: str, subject: str, html_body: str) -> None:
        captured.append((to, subject, html_body))

    # Phase 1: delivery disabled -> honest negative.
    disabled = await api_client.post("/api/v2/auth/resend-verification", headers=auth_header(token))
    assert disabled.status_code == 200
    assert disabled.json() == {"sent": False, "email_enabled": False}

    # Phase 2: install the test sender; the verification email goes out.
    email_service.set_email_sender(hook)
    try:
        resend = await api_client.post(
            "/api/v2/auth/resend-verification", headers=auth_header(token)
        )
        assert resend.status_code == 200
        assert resend.json()["sent"] is True
        assert len(captured) == 1

        match = _VERIFY_TOKEN_RE.search(captured[0][2])
        assert match is not None, "verification email contains no token"
        verify_token = unquote(match.group(1))

        verified = await api_client.post("/api/v2/auth/verify-email", json={"token": verify_token})
        assert verified.status_code == 200
        assert verified.json() == {"verified": True, "email": email}

        # Replay fails.
        replay = await api_client.post("/api/v2/auth/verify-email", json={"token": verify_token})
        assert replay.status_code == 400

        # Already verified -> no resend.
        again = await api_client.post(
            "/api/v2/auth/resend-verification", headers=auth_header(token)
        )
        assert again.status_code == 200
        assert again.json() == {"sent": False, "already_verified": True}
    finally:
        email_service.set_email_sender(None)


# -- forgot-password anti-enumeration ------------------------------------------------------


async def test_forgot_password_anti_enumeration(api_client: httpx.AsyncClient) -> None:
    email = f"forgot-{uuid.uuid4().hex[:8]}@ovo-test.com"
    await register_user(api_client, email=email)

    expected = {
        "ok": True,
        "message": "If an account exists for this email, a reset link has been sent.",
    }

    captured: list[tuple[str, str, str]] = []

    async def hook(settings: Settings, to: str, subject: str, html_body: str) -> None:
        captured.append((to, subject, html_body))

    # Phase 1: SMTP unset -> identical 202 for known and unknown, nothing sent.
    known = await api_client.post("/api/v2/auth/forgot-password", json={"email": email})
    assert known.status_code == 202
    assert known.json() == expected

    unknown = await api_client.post(
        "/api/v2/auth/forgot-password", json={"email": "nobody-xyz@ovo-test.com"}
    )
    assert unknown.status_code == 202
    assert unknown.json() == expected
    assert captured == []

    # Phase 2: delivery enabled -> still identical responses; only the known
    # email gets mail, and nothing extra leaks for the unknown one.
    email_service.set_email_sender(hook)
    try:
        known2 = await api_client.post("/api/v2/auth/forgot-password", json={"email": email})
        assert known2.status_code == 202
        assert known2.json() == expected
        assert len(captured) == 1
        assert captured[0][0] == email

        unknown2 = await api_client.post(
            "/api/v2/auth/forgot-password", json={"email": "nobody-xyz@ovo-test.com"}
        )
        assert unknown2.status_code == 202
        assert unknown2.json() == expected
        assert len(captured) == 1  # nothing extra was sent
    finally:
        email_service.set_email_sender(None)


# -- reset-password: single-use + JWT/PAT revocation -----------------------------------------


async def test_reset_password_revokes_old_jwt_and_all_pats(
    api_client: httpx.AsyncClient, database: Database
) -> None:
    email = f"reset-{uuid.uuid4().hex[:8]}@ovo-test.com"
    token, user = await register_user(api_client, email=email)

    # A PAT that must die with the reset.
    pat_created = await api_client.post(
        "/api/v2/tokens", headers=auth_header(token), json={"name": "doomed-pat"}
    )
    assert pat_created.status_code == 201
    pat = pat_created.json()["token"]

    captured = CapturedEmail()
    email_service.set_email_sender(captured)
    try:
        forgot = await api_client.post("/api/v2/auth/forgot-password", json={"email": email})
        assert forgot.status_code == 202
        assert len(captured.items) == 1

        match = _RESET_TOKEN_RE.search(captured.items[0][2])
        assert match is not None, "reset email contains no token"
        reset_token = unquote(match.group(1))
    finally:
        email_service.set_email_sender(None)

    new_password = "NewSecretPass123!"
    reset = await api_client.post(
        "/api/v2/auth/reset-password", json={"token": reset_token, "new_password": new_password}
    )
    assert reset.status_code == 204, reset.text

    # Old JWT immediately 401 (token_version bumped).
    old_me = await api_client.get("/api/v2/auth/me", headers=auth_header(token))
    assert old_me.status_code == 401

    # Old PAT immediately 401 (row deleted).
    pat_me = await api_client.get("/api/v2/auth/me", headers=auth_header(pat))
    assert pat_me.status_code == 401

    # Replay of the single-use reset token fails.
    replay = await api_client.post(
        "/api/v2/auth/reset-password",
        json={"token": reset_token, "new_password": "OtherPass123!"},
    )
    assert replay.status_code == 400

    # Login with the new password works and mints a working JWT.
    login = await api_client.post(
        "/api/v2/auth/login", json={"email": email, "password": new_password}
    )
    assert login.status_code == 200
    fresh_me = await api_client.get(
        "/api/v2/auth/me", headers=auth_header(login.json()["access_token"])
    )
    assert fresh_me.status_code == 200

    # DB: token_version bumped exactly once, every PAT row gone.
    from sqlalchemy import delete, func, select

    from ovo_server.models import ApiToken

    async with database.session() as session:
        user_id = uuid.UUID(str(user["id"]))
        db_user = await session.get(User, user_id)
        assert db_user is not None
        assert int(db_user.token_version) == 1
        pat_count = await session.scalar(
            select(func.count()).select_from(ApiToken).where(ApiToken.user_id == user_id)
        )
        assert pat_count == 0
        # cleanup (the shared dev DB persists across runs)
        await session.execute(delete(ApiToken).where(ApiToken.user_id == user_id))
        await session.commit()


async def test_reset_password_invalid_token_400(api_client: httpx.AsyncClient) -> None:
    response = await api_client.post(
        "/api/v2/auth/reset-password",
        json={"token": "not-a-real-token", "new_password": "ValidPass123!"},
    )
    assert response.status_code == 400
    assert response.json()["detail"]["error"] == "invalid_reset_token"


# -- registration 6-digit email OTP -------------------------------------------------------


_OTP_CODE_RE = re.compile(r">(\d{6})<")


async def test_register_otp_disabled_when_email_off(api_client: httpx.AsyncClient) -> None:
    email = f"otp-off-{uuid.uuid4().hex[:8]}@ovo-test.com"
    send = await api_client.post("/api/v2/auth/register/send-code", json={"email": email})
    assert send.status_code == 200
    assert send.json() == {"sent": False, "cooldown_seconds": 0, "expires_in_seconds": 0}

    reg = await api_client.post(
        "/api/v2/auth/register",
        json={"email": email, "password": "ValidPassword123!", "display_name": "No Mail"},
    )
    assert reg.status_code == 201, reg.text
    assert reg.json()["user"]["email_verified"] is False


async def test_register_otp_full_flow_cooldown_and_anti_enumeration(
    api_client: httpx.AsyncClient,
) -> None:
    existing_email = f"otp-existing-{uuid.uuid4().hex[:8]}@ovo-test.com"
    await register_user(api_client, email=existing_email)

    captured = CapturedEmail()
    email_service.set_email_sender(captured)
    try:
        # Missing code rejected when email delivery is enabled.
        new_email = f"otp-new-{uuid.uuid4().hex[:8]}@ovo-test.com"
        missing = await api_client.post(
            "/api/v2/auth/register",
            json={
                "email": new_email,
                "password": "ValidPassword123!",
                "display_name": "OTP User",
            },
        )
        assert missing.status_code == 400
        assert missing.json()["detail"]["error"] == "verification_code_required"

        # Send code -> 6-digit code emailed + 60s cooldown enforced.
        send1 = await api_client.post("/api/v2/auth/register/send-code", json={"email": new_email})
        assert send1.status_code == 200, send1.text
        assert send1.json()["sent"] is True
        assert send1.json()["cooldown_seconds"] == 60
        assert len(captured.items) == 1
        match = _OTP_CODE_RE.search(captured.items[0][2])
        assert match is not None, f"no 6-digit code in {captured.items[0][2]!r}"
        code = match.group(1)

        repeat = await api_client.post(
            "/api/v2/auth/register/send-code", json={"email": new_email}
        )
        assert repeat.status_code == 429
        assert repeat.json()["detail"]["error"] == "otp_cooldown"
        assert int(repeat.headers["Retry-After"]) >= 1

        # Anti-enumeration: existing email returns sent=True without emailing.
        enum = await api_client.post(
            "/api/v2/auth/register/send-code", json={"email": existing_email}
        )
        assert enum.status_code == 200
        assert enum.json()["sent"] is True
        assert len(captured.items) == 1

        # Valid code creates verified user; replay fails.
        reg = await api_client.post(
            "/api/v2/auth/register",
            json={
                "email": new_email,
                "password": "ValidPassword123!",
                "display_name": "OTP User",
                "verification_code": code,
            },
        )
        assert reg.status_code == 201, reg.text
        assert reg.json()["user"]["email_verified"] is True

        replay = await api_client.post(
            "/api/v2/auth/register",
            json={
                "email": f"other-{uuid.uuid4().hex[:8]}@ovo-test.com",
                "password": "ValidPassword123!",
                "display_name": "Replay",
                "verification_code": code,
            },
        )
        assert replay.status_code == 400
    finally:
        email_service.set_email_sender(None)


async def test_register_otp_exhausts_after_five_wrong_attempts(
    api_client: httpx.AsyncClient, capture_email: CapturedEmail
) -> None:
    email = f"otp-brute-{uuid.uuid4().hex[:8]}@ovo-test.com"
    send = await api_client.post("/api/v2/auth/register/send-code", json={"email": email})
    assert send.status_code == 200
    match = _OTP_CODE_RE.search(capture_email.items[0][2])
    assert match is not None
    real_code = match.group(1)
    wrong_code = "000000" if real_code != "000000" else "999999"

    for attempt in range(4):
        resp = await api_client.post(
            "/api/v2/auth/register",
            json={
                "email": email,
                "password": "ValidPassword123!",
                "display_name": "Brute",
                "verification_code": wrong_code,
            },
        )
        assert resp.status_code == 400, f"attempt {attempt + 1}: {resp.text}"
        assert resp.json()["detail"]["error"] == "invalid_verification_code"

    fifth = await api_client.post(
        "/api/v2/auth/register",
        json={
            "email": email,
            "password": "ValidPassword123!",
            "display_name": "Brute",
            "verification_code": wrong_code,
        },
    )
    assert fifth.status_code == 400
    assert fifth.json()["detail"]["error"] == "verification_code_exhausted"

    # Even the right code is now rejected because the OTP was invalidated.
    after = await api_client.post(
        "/api/v2/auth/register",
        json={
            "email": email,
            "password": "ValidPassword123!",
            "display_name": "Brute",
            "verification_code": real_code,
        },
    )
    assert after.status_code == 400
    assert after.json()["detail"]["error"] == "invalid_verification_code"
