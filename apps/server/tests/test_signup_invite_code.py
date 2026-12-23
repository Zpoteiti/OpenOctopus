"""Invite-only signup gate (OVO_SIGNUP_INVITE_CODE).

Covers ``GET /api/v2/auth/config`` and enforcement on BOTH
``POST /api/v2/auth/register/send-code`` and ``POST /api/v2/auth/register``.
"""

from __future__ import annotations

import uuid

import httpx
import pytest

from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.main import create_app

INVITE_CODE = "CLOSED-BETA-2026"


def _app_client(settings: Settings, database: Database) -> httpx.AsyncClient:
    app = create_app()
    app.state.settings = settings
    app.state.database = database
    # Auth routes never touch the bus; the dependency graph only reads the attr.
    app.state.bus = None
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://invite-test"
    )


def _settings(invite_code: str = "") -> Settings:
    return Settings(
        environment="test",
        signup_invite_code=invite_code,
        rate_limit_enabled=False,
        email_provider="none",
    )


def test_settings_reads_signup_invite_code_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OVO_SIGNUP_INVITE_CODE", INVITE_CODE)
    settings = Settings(_env_file=None)
    assert settings.signup_invite_code == INVITE_CODE
    # Never leaked through repr / logs.
    assert INVITE_CODE not in repr(settings)


async def test_auth_config_reflects_invite_flag(database: Database) -> None:
    async with _app_client(_settings(""), database) as client:
        open_cfg = await client.get("/api/v2/auth/config")
        assert open_cfg.status_code == 200
        assert open_cfg.json() == {
            "invite_code_required": False,
            "turnstile_site_key": "",
        }

    # Whitespace-only configured value keeps signup open.
    async with _app_client(_settings("   "), database) as client:
        blank_cfg = await client.get("/api/v2/auth/config")
        assert blank_cfg.status_code == 200
        assert blank_cfg.json() == {
            "invite_code_required": False,
            "turnstile_site_key": "",
        }

    async with _app_client(_settings(INVITE_CODE), database) as client:
        gated_cfg = await client.get("/api/v2/auth/config")
        assert gated_cfg.status_code == 200
        assert gated_cfg.json() == {
            "invite_code_required": True,
            "turnstile_site_key": "",
        }


async def test_invite_gate_empty_keeps_open_signup(database: Database) -> None:
    email = f"invite-open-{uuid.uuid4().hex[:8]}@ovo-test.com"
    async with _app_client(_settings(""), database) as client:
        send_code = await client.post(
            "/api/v2/auth/register/send-code", json={"email": email}
        )
        assert send_code.status_code == 200
        assert send_code.json()["sent"] is False  # email delivery disabled

        register = await client.post(
            "/api/v2/auth/register",
            json={"email": email, "password": "ValidPass123!", "display_name": "Open"},
        )
        assert register.status_code == 201, register.text
        assert register.json()["user"]["email"] == email


async def test_invite_gate_rejects_missing_and_wrong_on_both_endpoints(
    database: Database,
) -> None:
    email = f"invite-gated-{uuid.uuid4().hex[:8]}@ovo-test.com"
    async with _app_client(_settings(INVITE_CODE), database) as client:
        for body_extra in ({}, {"invite_code": ""}, {"invite_code": "WRONG-CODE"}):
            send_code = await client.post(
                "/api/v2/auth/register/send-code",
                json={"email": email, **body_extra},
            )
            assert send_code.status_code == 403, send_code.text
            assert send_code.json()["detail"]["error"] == "invalid_invite_code"

            register = await client.post(
                "/api/v2/auth/register",
                json={
                    "email": email,
                    "password": "ValidPass123!",
                    "display_name": "Gated",
                    **body_extra,
                },
            )
            assert register.status_code == 403, register.text
            assert register.json()["detail"]["error"] == "invalid_invite_code"


async def test_invite_gate_accepts_right_code(database: Database) -> None:
    email = f"invite-ok-{uuid.uuid4().hex[:8]}@ovo-test.com"
    async with _app_client(_settings(INVITE_CODE), database) as client:
        send_code = await client.post(
            "/api/v2/auth/register/send-code",
            json={"email": email, "invite_code": f"  {INVITE_CODE}  "},
        )
        assert send_code.status_code == 200, send_code.text

        register = await client.post(
            "/api/v2/auth/register",
            json={
                "email": email,
                "password": "ValidPass123!",
                "display_name": "Invited",
                "invite_code": f" {INVITE_CODE} ",
            },
        )
        assert register.status_code == 201, register.text
        assert register.json()["user"]["email"] == email
