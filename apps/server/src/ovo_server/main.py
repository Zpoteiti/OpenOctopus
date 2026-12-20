"""ovo-server — stateless FastAPI core (Phase 0 foundation).

Wires the platform foundations into the ASGI lifespan so any number of replicas
can start, crash and scale independently with zero in-process state:

- PostgreSQL: async engine + session factory + LangGraph ``AsyncPostgresSaver``
- NATS JetStream: connection + idempotent ``OVO_JOBS`` / ``OVO_DLQ`` streams
- Langfuse: single observability channel (graceful no-op without keys)

Probes:
- ``GET /health`` — liveness: 200 while the process is up.
- ``GET /ready``  — readiness: PostgreSQL ``SELECT 1`` + NATS connected +
  JetStream API usable; 200 when all pass, 503 otherwise.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ovo_server import __version__
from ovo_server.api.v2 import api_router
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus
from ovo_server.core.observability import close_observability, init_observability

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = Settings()
    logging.basicConfig(level=settings.log_level.upper())

    database = await Database.connect(settings)
    bus = await NatsBus.connect(settings)
    observability = init_observability(settings)

    if settings.test_mode:
        # Deterministic chat model for dual-replica load tests: every replica
        # answers identically for identical inputs (no network, no tokens).
        from ovo_server.agent.model_router import set_model_factory
        from ovo_server.agent.scripted import LoadTestModel

        set_model_factory(lambda config: LoadTestModel())
        logger.info("test_mode: deterministic load-test model installed")

    app.state.settings = settings
    app.state.database = database
    app.state.bus = bus
    app.state.observability = observability

    # Phase 2: per-replica automations worker (PG FOR UPDATE SKIP LOCKED
    # dispatch + JetStream competitive consumption). Stateless infrastructure:
    # every replica runs it identically; PG arbitrates who does what.
    from ovo_server.services.automations import AutomationsWorker

    worker = AutomationsWorker(settings, database, bus)
    await worker.start()
    app.state.automation_worker = worker

    logger.info(
        "ovo-server ready: environment=%s database=%s nats=%s langfuse=%s",
        settings.environment,
        _redact_url(settings.database_url),
        settings.nats_url,
        "enabled" if settings.langfuse_enabled else "no-op",
    )
    try:
        yield
    finally:
        await worker.stop()
        close_observability(observability)
        await bus.close()
        await database.close()
        if settings.test_mode:
            from ovo_server.agent.model_router import set_model_factory

            set_model_factory(None)
        from ovo_server.agent.sandbox import reset_pool_holder

        reset_pool_holder()
        logger.info("ovo-server stopped")


def _redact_url(url: str) -> str:
    """Hide credentials when logging the database URL."""
    if "://" not in url or "@" not in url:
        return url
    scheme, rest = url.split("://", 1)
    creds, host = rest.rsplit("@", 1)
    user = creds.split(":", 1)[0]
    return f"{scheme}://{user}:***@{host}"


def create_app() -> FastAPI:
    """Application factory (used by tests and by the ASGI entrypoint)."""

    app = FastAPI(
        title="OpenOctopus v2 — ovo-server",
        version=__version__,
        lifespan=lifespan,
    )
    app.include_router(api_router)

    @app.get("/health")
    async def health(request: Request) -> JSONResponse:
        settings: Settings = request.app.state.settings
        return JSONResponse(
            {
                "status": "ok",
                "service": settings.app_name,
                "version": __version__,
                "environment": settings.environment,
            }
        )

    @app.get("/ready")
    async def ready(request: Request) -> JSONResponse:
        database: Database = request.app.state.database
        bus: NatsBus = request.app.state.bus

        checks: dict[str, Any] = {}
        healthy = True

        # 1) PostgreSQL: real SELECT 1 round-trip.
        try:
            await database.check()
            checks["postgres"] = "ok"
        except Exception as exc:  # noqa: BLE001
            checks["postgres"] = f"error: {exc.__class__.__name__}"
            healthy = False

        # 2) NATS connection + JetStream API.
        checks["nats_connected"] = bus.is_connected
        healthy = healthy and bus.is_connected

        jetstream_ok = await bus.jetstream_ready()
        checks["jetstream"] = "ok" if jetstream_ok else "unavailable"
        healthy = healthy and jetstream_ok

        return JSONResponse(
            {"status": "ready" if healthy else "not_ready", "checks": checks},
            status_code=200 if healthy else 503,
        )

    return app


app = create_app()


def main() -> None:
    """Console entrypoint: run with the uvloop event loop."""
    import uvicorn

    settings = Settings()
    uvicorn.run(
        "ovo_server.main:app",
        host=settings.host,
        port=settings.port,
        loop="uvloop",
        log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    main()
