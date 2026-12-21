"""Shared fixtures — tests run against REAL infrastructure, no mocks.

Defaults point at the published ports of ``deploy/docker-compose.yml``
(PG17+pgvector on ``127.0.0.1:5433``, NATS JetStream on ``127.0.0.1:4222``).
CI overrides them via environment variables pointing at service containers.
"""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

os.environ.setdefault("OVO_ENVIRONMENT", "test")
os.environ.setdefault(
    "OVO_DATABASE_URL",
    "postgresql+asyncpg://ovo:ovo_local_dev_only@127.0.0.1:5433/openoctopus_v2_test",
)
os.environ.setdefault("OVO_NATS_URL", "nats://127.0.0.1:4222")
os.environ.setdefault("OVO_NATS_PREFIX", f"ovo_test_{os.getpid()}")
# Keep the whole pytest session (shared DB + dual-replica load test subprocesses)
# comfortably below PostgreSQL's default max_connections=100.
os.environ.setdefault("OVO_DB_POOL_SIZE", "6")
os.environ.setdefault("OVO_DB_MAX_OVERFLOW", "6")
# Automations: fast retry backoff for every worker in the session (the
# session-scoped server's worker included), so failure-budget tests complete
# in seconds instead of waiting out the 30s production baseline.
os.environ.setdefault("OVO_AUTOMATION_BACKOFF_BASE_SECONDS", "0.2")
os.environ.setdefault("OVO_AUTOMATION_BACKOFF_CAP_SECONDS", "2.0")

from ovo_server.core.config import Settings  # noqa: E402
from ovo_server.core.db import Database  # noqa: E402
from ovo_server.core.nats import NatsBus  # noqa: E402
from ovo_server.main import create_app  # noqa: E402
from ovo_server.models import User  # noqa: E402

SERVER_DIR = Path(__file__).resolve().parents[1]


async def _ensure_test_database(database_url: str) -> None:
    """Idempotently create the target database and pgvector extension."""
    from urllib.parse import urlsplit, urlunsplit

    import asyncpg

    dsn = database_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    parts = urlsplit(dsn)
    db_name = parts.path.lstrip("/")
    if not db_name or not db_name.replace("_", "").isalnum():
        return
    admin_dsn = urlunsplit((parts.scheme, parts.netloc, "/postgres", parts.query, ""))
    try:
        conn = await asyncpg.connect(admin_dsn)
        try:
            exists = await conn.fetchval(
                "SELECT 1 FROM pg_database WHERE datname = $1", db_name
            )
            if not exists:
                await conn.execute(f'CREATE DATABASE "{db_name}"')
        finally:
            await conn.close()
        target_conn = await asyncpg.connect(dsn)
        try:
            await target_conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        finally:
            await target_conn.close()
    except Exception:  # pragma: no cover — CI may restrict CREATE DATABASE
        pass


@pytest.fixture(scope="session", autouse=True)
def ensure_schema() -> None:
    """Guarantee the isolated test DB exists and the latest Alembic head is applied."""
    asyncio.run(_ensure_test_database(os.environ["OVO_DATABASE_URL"]))
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=SERVER_DIR,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, f"alembic upgrade head failed:\n{result.stderr}"


@pytest.fixture(scope="session")
def settings() -> Settings:
    """Process-wide settings resolved from environment / .env."""
    return Settings()


@pytest.fixture(scope="session", autouse=True)
def ensure_s3_bucket(settings: Settings) -> None:
    """Idempotently create the workspace bucket (local RustFS or CI service).

    Service containers cannot mount the RustFS bootstrap files, so the bucket
    is ensured here instead — safe to run on every test session and every
    replica start.
    """
    import boto3
    from botocore.client import Config
    from botocore.exceptions import ClientError

    client = boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint,
        aws_access_key_id=settings.s3_access_key,
        aws_secret_access_key=settings.s3_secret_key,
        region_name=settings.s3_region,
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )
    try:
        client.head_bucket(Bucket=settings.s3_bucket)
        return
    except ClientError:
        pass
    try:
        client.create_bucket(Bucket=settings.s3_bucket)
    except ClientError as exc:
        # Concurrent creators race; "already exists" means success.
        if "AlreadyExists" not in str(exc) and "BucketAlreadyExists" not in str(exc):
            raise


@pytest.fixture(scope="session")
async def database(settings: Settings) -> AsyncIterator[Database]:
    """One shared Database (engine + session factory + AsyncPostgresSaver)."""
    db = await Database.connect(settings)
    try:
        yield db
    finally:
        await db.close()


@pytest.fixture(scope="session")
async def bus(settings: Settings) -> AsyncIterator[NatsBus]:
    """One shared NATS bus (client + JetStream streams ensured)."""
    nats_bus = await NatsBus.connect(settings)
    try:
        yield nats_bus
    finally:
        if nats_bus.prefix != "ovo":
            await nats_bus.delete_streams()
        await nats_bus.close()


async def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="session")
async def api_base_url() -> AsyncIterator[str]:
    """A real uvicorn server running the full app (lifespan included)."""
    port = await _free_port()
    config = uvicorn.Config(
        create_app(), host="127.0.0.1", port=port, loop="uvloop", log_level="warning"
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        while not server.started:
            await asyncio.sleep(0.05)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


@pytest.fixture(scope="session")
async def api_client(api_base_url: str) -> AsyncIterator[httpx.AsyncClient]:
    """Session-scoped HTTP client against the real server."""
    async with httpx.AsyncClient(base_url=api_base_url, timeout=30.0) as client:
        yield client


async def register_user(
    client: httpx.AsyncClient,
    email: str | None = None,
    display_name: str = "Test User",
    password: str = "TestPass123!",
) -> tuple[str, dict[str, object]]:
    """Register a user through the API; returns ``(bearer_token, user_json)``."""
    email = email or f"user-{uuid.uuid4().hex[:10]}@ovo-test.com"
    response = await client.post(
        "/api/v2/auth/register",
        json={"email": email, "password": password, "display_name": display_name},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    return str(body["access_token"]), body["user"]


def auth_header(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def unique_name(base: str) -> str:
    """Run-unique team name (the dev database persists across test runs)."""
    return f"{base} {uuid.uuid4().hex[:8]}"


@pytest.fixture()
def scripted_factory() -> Any:
    """Install/clear the process-wide scripted model factory around a test.

    The session-scoped uvicorn server runs IN this process, so tests can make
    every agent turn deterministic by installing a factory (and clearing it
    afterwards).
    """
    from ovo_server.agent.model_router import set_model_factory

    yield set_model_factory
    set_model_factory(None)


@pytest.fixture(scope="session")
async def platform_admin(
    api_client: httpx.AsyncClient, database: Database
) -> tuple[str, uuid.UUID]:
    """A deterministically platform-admin user (promoted via direct DB write)."""
    token, user_json = await register_user(api_client, display_name="Platform Admin")
    user_id = uuid.UUID(str(user_json["id"]))
    async with database.session() as session:
        user = await session.get(User, user_id)
        assert user is not None
        user.is_platform_admin = True
        await session.commit()
    return token, user_id
