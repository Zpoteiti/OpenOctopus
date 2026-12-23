"""Production security hardening tests.

Covers baseline HTTP security headers, production-only HSTS + disabled
OpenAPI docs, and production fail-fast behavior for startup migrations.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport

from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus
from ovo_server.main import create_app, lifespan


def _boom() -> None:
    raise RuntimeError("boom")


async def test_security_headers_on_health(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OVO_ENVIRONMENT", "local")
    app = create_app()
    app.state.settings = Settings()
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://t"
    ) as client:
        response = await client.get("/health")

    assert response.status_code == 200
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "strict-origin-when-cross-origin"
    permissions = response.headers["permissions-policy"]
    assert "camera=()" in permissions
    assert "geolocation=()" in permissions
    # OvO ships VoiceBar and Realtime voice calls — microphone must stay allowed.
    assert "microphone" not in permissions
    assert "strict-transport-security" not in response.headers


async def test_production_hsts_and_docs_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OVO_ENVIRONMENT", "production")
    monkeypatch.setenv("OVO_JWT_SECRET", "x" * 40)
    monkeypatch.setenv("OVO_MODEL_SECRET_KEY", "y" * 40)
    app = create_app()
    app.state.settings = Settings(
        environment="production",
        jwt_secret="x" * 40,
        model_secret_key="y" * 40,
    )
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://t"
    ) as client:
        health = await client.get("/health")
        docs = await client.get("/docs")
        redoc = await client.get("/redoc")
        openapi = await client.get("/openapi.json")

    assert health.status_code == 200
    assert (
        health.headers["strict-transport-security"]
        == "max-age=31536000; includeSubDomains"
    )
    assert docs.status_code == 404
    assert redoc.status_code == 404
    assert openapi.status_code == 404


async def test_local_docs_enabled_and_no_hsts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OVO_ENVIRONMENT", "local")
    app = create_app()
    app.state.settings = Settings(environment="local")
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://t"
    ) as client:
        docs = await client.get("/docs")
        redoc = await client.get("/redoc")
        openapi = await client.get("/openapi.json")

    assert docs.status_code == 200
    assert redoc.status_code == 200
    assert openapi.status_code == 200
    assert "strict-transport-security" not in docs.headers


async def test_lifespan_production_migration_failure_fails_fast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OVO_ENVIRONMENT", "production")
    monkeypatch.setenv("OVO_JWT_SECRET", "x" * 40)
    monkeypatch.setenv("OVO_MODEL_SECRET_KEY", "y" * 40)

    fake_database = AsyncMock()
    monkeypatch.setattr(Database, "connect", AsyncMock(return_value=fake_database))
    monkeypatch.setattr("ovo_server.main._run_migrations", _boom)

    app = FastAPI()
    with pytest.raises(RuntimeError, match="boom"):
        async with lifespan(app):
            pytest.fail("lifespan must not yield after a production migration failure")

    fake_database.close.assert_awaited_once()


async def test_lifespan_local_migration_failure_is_nonfatal(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("OVO_ENVIRONMENT", "local")

    fake_database = AsyncMock()
    monkeypatch.setattr(Database, "connect", AsyncMock(return_value=fake_database))

    fake_bus = AsyncMock()
    monkeypatch.setattr(NatsBus, "connect", AsyncMock(return_value=fake_bus))

    monkeypatch.setattr("ovo_server.main._run_migrations", _boom)
    monkeypatch.setattr("ovo_server.main.init_observability", lambda settings: None)
    monkeypatch.setattr("ovo_server.main.close_observability", lambda client: None)

    fake_catalog = MagicMock()
    fake_catalog.stop_background_refresh = AsyncMock()
    monkeypatch.setattr(
        "ovo_server.services.model_catalog.get_model_catalog", lambda: fake_catalog
    )

    fake_worker = MagicMock()
    fake_worker.start = AsyncMock()
    fake_worker.stop = AsyncMock()
    monkeypatch.setattr(
        "ovo_server.services.automations.AutomationsWorker",
        lambda *args, **kwargs: fake_worker,
    )

    fake_wechat = MagicMock()
    fake_wechat.start = AsyncMock()
    fake_wechat.stop = AsyncMock()
    monkeypatch.setattr(
        "ovo_server.channels.wechat_ilink.WeChatILinkManager",
        lambda *args, **kwargs: fake_wechat,
    )

    app = FastAPI()
    with caplog.at_level(logging.WARNING):
        async with lifespan(app):
            assert app.state.database is fake_database

    assert any(
        "alembic upgrade head failed" in record.message for record in caplog.records
    )
    fake_database.close.assert_awaited_once()
