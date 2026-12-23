"""Optional Cloudflare Turnstile gate on public email/signup endpoints.

Covers the disabled no-op default plus fail-closed verification on
``/auth/register/send-code``, ``/auth/register`` and ``/auth/forgot-password``
using the ``set_turnstile_verifier`` seam (zero external network).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.main import create_app
from ovo_server.services import email_service, turnstile

SITE_KEY = "test-site-key"
SECRET_KEY = "test-secret-key"
HOSTNAMES = "app.helloovo.com, helloovo.com"


def _app_client(settings: Settings, database: Database) -> httpx.AsyncClient:
    app = create_app()
    app.state.settings = settings
    app.state.database = database
    app.state.bus = None
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://turnstile-test"
    )


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "environment": "test",
        "rate_limit_enabled": False,
        "email_provider": "none",
        "turnstile_site_key": SITE_KEY,
        "turnstile_secret_key": SECRET_KEY,
        "turnstile_hostnames": HOSTNAMES,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def _valid_result(action: str = "register", hostname: str = "app.helloovo.com") -> dict[str, Any]:
    return {
        "success": True,
        "action": action,
        "hostname": hostname,
    }


@pytest.fixture
def restore_verifier() -> Iterator[None]:
    try:
        yield
    finally:
        turnstile.set_turnstile_verifier(None)


@pytest.fixture
def capture_email() -> Iterator[list[tuple[str, str, str]]]:
    sent: list[tuple[str, str, str]] = []

    async def hook(settings: Settings, to: str, subject: str, html_body: str) -> None:
        sent.append((to, subject, html_body))

    email_service.set_email_sender(hook)
    try:
        yield sent
    finally:
        email_service.set_email_sender(None)


def test_turnstile_settings_from_env_and_secret_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OVO_TURNSTILE_SITE_KEY", SITE_KEY)
    monkeypatch.setenv("OVO_TURNSTILE_SECRET_KEY", SECRET_KEY)
    monkeypatch.setenv("OVO_TURNSTILE_HOSTNAMES", HOSTNAMES)
    settings = Settings(_env_file=None)
    assert settings.turnstile_site_key == SITE_KEY
    assert settings.turnstile_secret_key == SECRET_KEY
    assert settings.turnstile_hostnames == HOSTNAMES
    assert turnstile.turnstile_enabled(settings) is True
    assert SECRET_KEY not in repr(settings)


def test_turnstile_enabled_requires_both_keys() -> None:
    assert turnstile.turnstile_enabled(Settings(_env_file=None)) is False
    assert (
        turnstile.turnstile_enabled(
            Settings(_env_file=None, turnstile_site_key=SITE_KEY, turnstile_secret_key="  ")
        )
        is False
    )
    assert (
        turnstile.turnstile_enabled(
            Settings(_env_file=None, turnstile_site_key="  ", turnstile_secret_key=SECRET_KEY)
        )
        is False
    )
    assert (
        turnstile.turnstile_enabled(
            Settings(_env_file=None, turnstile_site_key=SITE_KEY, turnstile_secret_key=SECRET_KEY)
        )
        is True
    )


async def test_turnstile_disabled_by_default_and_endpoints_unchanged(
    database: Database,
) -> None:
    email = f"ts-disabled-{uuid.uuid4().hex[:8]}@ovo-test.com"
    settings = Settings(
        _env_file=None,
        environment="test",
        rate_limit_enabled=False,
        email_provider="none",
    )
    async with _app_client(settings, database) as client:
        cfg = await client.get("/api/v2/auth/config")
        assert cfg.status_code == 200
        assert cfg.json()["turnstile_site_key"] == ""

        send_code = await client.post("/api/v2/auth/register/send-code", json={"email": email})
        assert send_code.status_code == 200

        register = await client.post(
            "/api/v2/auth/register",
            json={"email": email, "password": "ValidPass123!", "display_name": "No Ts"},
        )
        assert register.status_code == 201, register.text

        forgot = await client.post("/api/v2/auth/forgot-password", json={"email": email})
        assert forgot.status_code == 202


async def test_turnstile_config_exposes_site_key_when_enabled(database: Database) -> None:
    async with _app_client(_settings(), database) as client:
        cfg = await client.get("/api/v2/auth/config")
        assert cfg.status_code == 200
        assert cfg.json() == {
            "invite_code_required": False,
            "turnstile_site_key": SITE_KEY,
        }


@pytest.mark.parametrize("token", ["", "   ", "x" * 2049])
async def test_turnstile_rejects_bad_token_on_all_three_endpoints(
    database: Database,
    restore_verifier: None,
    token: str,
) -> None:
    async def hook(settings: Settings, tok: str, remote_ip: str | None) -> dict[str, Any]:
        return _valid_result("send_register_code")

    turnstile.set_turnstile_verifier(hook)
    email = f"ts-bad-{uuid.uuid4().hex[:8]}@ovo-test.com"
    async with _app_client(_settings(), database) as client:
        for path, body in (
            (
                "/api/v2/auth/register/send-code",
                {"email": email, "turnstile_token": token},
            ),
            (
                "/api/v2/auth/register",
                {
                    "email": email,
                    "password": "ValidPass123!",
                    "display_name": "Bad",
                    "turnstile_token": token,
                },
            ),
            (
                "/api/v2/auth/forgot-password",
                {"email": email, "turnstile_token": token},
            ),
        ):
            response = await client.post(path, json=body)
            assert response.status_code == 403, (path, response.text)
            assert response.json()["detail"]["error"] == "turnstile_failed"


async def test_turnstile_missing_token_rejected_on_all_three_endpoints(
    database: Database, restore_verifier: None
) -> None:
    async def hook(settings: Settings, tok: str, remote_ip: str | None) -> dict[str, Any]:
        return _valid_result()

    turnstile.set_turnstile_verifier(hook)
    email = f"ts-missing-{uuid.uuid4().hex[:8]}@ovo-test.com"
    async with _app_client(_settings(), database) as client:
        for path, body in (
            ("/api/v2/auth/register/send-code", {"email": email}),
            (
                "/api/v2/auth/register",
                {"email": email, "password": "ValidPass123!", "display_name": "Missing"},
            ),
            ("/api/v2/auth/forgot-password", {"email": email}),
        ):
            response = await client.post(path, json=body)
            assert response.status_code == 403, (path, response.text)
            assert response.json()["detail"]["error"] == "turnstile_failed"


@pytest.mark.parametrize(
    ("result", "label"),
    [
        (_valid_result(action="register"), "wrong-action"),
        (_valid_result(action="send_register_code", hostname="evil.example.com"), "wrong-host"),
        ({**_valid_result(), "hostname": None}, "missing-host"),
        ({**_valid_result(), "success": "true"}, "non-bool-success"),
    ],
)
async def test_turnstile_rejects_result_mismatches(
    database: Database,
    restore_verifier: None,
    result: dict[str, Any],
    label: str,
) -> None:
    async def hook(settings: Settings, tok: str, remote_ip: str | None) -> dict[str, Any]:
        return result

    turnstile.set_turnstile_verifier(hook)
    email = f"ts-{label}-{uuid.uuid4().hex[:8]}@ovo-test.com"
    async with _app_client(_settings(), database) as client:
        response = await client.post(
            "/api/v2/auth/register/send-code",
            json={"email": email, "turnstile_token": "good-token"},
        )
    assert response.status_code == 403, response.text
    assert response.json()["detail"]["error"] == "turnstile_failed"


async def test_turnstile_empty_hostname_allowlist_fails_closed(
    database: Database, restore_verifier: None
) -> None:
    called = False

    async def hook(settings: Settings, tok: str, remote_ip: str | None) -> dict[str, Any]:
        nonlocal called
        called = True
        return _valid_result()

    turnstile.set_turnstile_verifier(hook)
    email = f"ts-nohost-{uuid.uuid4().hex[:8]}@ovo-test.com"
    async with _app_client(_settings(turnstile_hostnames=""), database) as client:
        response = await client.post(
            "/api/v2/auth/forgot-password",
            json={"email": email, "turnstile_token": "good-token"},
        )
    assert response.status_code == 403, response.text
    assert response.json()["detail"]["error"] == "turnstile_failed"
    assert called is False


@pytest.mark.parametrize(
    "exc",
    [
        httpx.TimeoutException("timeout"),
        httpx.ConnectError("network down"),
        ValueError("not json"),
    ],
)
async def test_turnstile_upstream_errors_fail_closed(
    database: Database,
    restore_verifier: None,
    exc: Exception,
) -> None:
    async def hook(settings: Settings, tok: str, remote_ip: str | None) -> dict[str, Any]:
        raise exc

    turnstile.set_turnstile_verifier(hook)
    email = f"ts-err-{uuid.uuid4().hex[:8]}@ovo-test.com"
    async with _app_client(_settings(), database) as client:
        response = await client.post(
            "/api/v2/auth/register",
            json={
                "email": email,
                "password": "ValidPass123!",
                "display_name": "Err",
                "turnstile_token": "good-token",
            },
        )
    assert response.status_code == 403, response.text
    assert response.json()["detail"]["error"] == "turnstile_failed"


async def test_turnstile_valid_token_succeeds_and_passes_client_ip(
    database: Database,
    restore_verifier: None,
    capture_email: list[tuple[str, str, str]],
) -> None:
    calls: list[tuple[str, str | None]] = []
    actions_by_token = {
        "tok-send": "send_register_code",
        "tok-register": "register",
        "tok-forgot": "forgot_password",
    }

    async def hook(settings: Settings, tok: str, remote_ip: str | None) -> dict[str, Any]:
        calls.append((tok, remote_ip))
        return _valid_result(action=actions_by_token[tok])

    turnstile.set_turnstile_verifier(hook)
    email = f"ts-ok-{uuid.uuid4().hex[:8]}@ovo-test.com"
    headers = {"CF-Connecting-IP": "203.0.113.7, 10.0.0.1"}
    async with _app_client(_settings(), database) as client:
        send_code = await client.post(
            "/api/v2/auth/register/send-code",
            json={"email": email, "turnstile_token": "tok-send"},
            headers=headers,
        )
        assert send_code.status_code == 200, send_code.text
        assert send_code.json()["sent"] is True

        register = await client.post(
            "/api/v2/auth/register",
            json={
                "email": email,
                "password": "ValidPass123!",
                "display_name": "Ts Ok",
                "verification_code": _extract_code(capture_email),
                "turnstile_token": "tok-register",
            },
            headers=headers,
        )
        assert register.status_code == 201, register.text

        forgot = await client.post(
            "/api/v2/auth/forgot-password",
            json={"email": email, "turnstile_token": "tok-forgot"},
            headers={"X-Forwarded-For": "198.51.100.9"},
        )
        assert forgot.status_code == 202, forgot.text

    assert [tok for tok, _ in calls] == ["tok-send", "tok-register", "tok-forgot"]
    assert calls[0][1] == "203.0.113.7"
    assert calls[1][1] == "203.0.113.7"
    assert calls[2][1] == "198.51.100.9"


def _extract_code(capture_email: list[tuple[str, str, str]]) -> str:
    import re

    assert capture_email
    html_body = capture_email[-1][2]
    match = re.search(r">(\d{6})<", html_body)
    assert match is not None, html_body
    return match.group(1)


async def test_turnstile_accepts_cf_turnstile_response_alias(database: Database) -> None:
    async def hook(settings: Settings, tok: str, remote_ip: str | None) -> dict[str, Any]:
        return _valid_result(action="forgot_password")

    turnstile.set_turnstile_verifier(hook)
    email = f"ts-alias-{uuid.uuid4().hex[:8]}@ovo-test.com"
    async with _app_client(_settings(), database) as client:
        response = await client.post(
            "/api/v2/auth/forgot-password",
            json={"email": email, "cf_turnstile_response": "alias-token"},
        )
    assert response.status_code == 202, response.text


async def test_turnstile_disabled_login_endpoint_never_checked(database: Database) -> None:
    # Login must not be gated by Turnstile even when it is enabled.
    async def hook(settings: Settings, tok: str, remote_ip: str | None) -> dict[str, Any]:
        raise AssertionError("login must not call Turnstile")

    turnstile.set_turnstile_verifier(hook)
    async with _app_client(_settings(), database) as client:
        response = await client.post(
            "/api/v2/auth/login",
            json={"email": "nobody@ovo-test.com", "password": "WrongPass123!"},
        )
    assert response.status_code == 401


