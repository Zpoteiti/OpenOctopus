"""Shared fixtures — tests run against REAL infrastructure, no mocks.

Defaults point at the published ports of ``deploy/docker-compose.yml``
(PG17+pgvector on ``127.0.0.1:5433``, NATS JetStream on ``127.0.0.1:4222``).
CI overrides them via environment variables pointing at service containers.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator

import pytest

os.environ.setdefault("OVO_ENVIRONMENT", "test")
os.environ.setdefault(
    "OVO_DATABASE_URL",
    "postgresql+asyncpg://ovo:ovo_local_dev_only@127.0.0.1:5433/openoctopus_v2",
)
os.environ.setdefault("OVO_NATS_URL", "nats://127.0.0.1:4222")

from ovo_server.core.config import Settings  # noqa: E402
from ovo_server.core.db import Database  # noqa: E402
from ovo_server.core.nats import NatsBus  # noqa: E402


@pytest.fixture(scope="session")
def settings() -> Settings:
    """Process-wide settings resolved from environment / .env."""
    return Settings()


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
        await nats_bus.close()
