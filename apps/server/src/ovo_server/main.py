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

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ovo_server import __version__
from ovo_server.api.v2 import api_router
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus
from ovo_server.core.observability import close_observability, init_observability
from ovo_server.services.server_identity import get_server_identity

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = Settings()
    settings.validate_production_secrets()
    logging.basicConfig(level=settings.log_level.upper())

    database = await Database.connect(settings)

    # QA fix: stateless replicas self-migrate on startup. Alembic's advisory
    # lock makes concurrent replicas safe; a failure is logged loudly but
    # never fatal outside production (the previous schema may still serve
    # traffic). Production fails fast so traffic never hits a mismatched
    # schema.
    try:
        await asyncio.to_thread(_run_migrations)
    except Exception as exc:  # noqa: BLE001 — non-fatal outside production
        if settings.environment.lower() == "production":
            logger.error("alembic upgrade head failed in production: %s", exc)
            await database.close()
            raise
        logger.warning("alembic upgrade head failed: %s", exc)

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
    identity = get_server_identity(settings)
    app.state.server_identity = identity

    # Phase 2: per-replica automations worker (PG FOR UPDATE SKIP LOCKED
    # dispatch + JetStream competitive consumption). Stateless infrastructure:
    # every replica runs it identically; PG arbitrates who does what.
    from ovo_server.services.automations import AutomationsWorker
    from ovo_server.services.model_catalog import get_model_catalog

    catalog = get_model_catalog()
    catalog.start_background_refresh(settings)
    app.state.model_catalog = catalog

    worker = AutomationsWorker(settings, database, bus)
    await worker.start()
    app.state.automation_worker = worker

    from ovo_server.channels.wechat_ilink import WeChatILinkManager

    wechat_manager = WeChatILinkManager(settings, database, bus)
    try:
        await wechat_manager.start()
    except Exception as exc:  # noqa: BLE001 — non-fatal on degraded boot
        logger.warning("wechat iLink manager start failed: %s", exc)
    app.state.wechat_manager = wechat_manager

    logger.info(
        "ovo-server ready: environment=%s database=%s nats=%s langfuse=%s",
        settings.environment,
        _redact_url(settings.database_url),
        settings.nats_url,
        "enabled" if settings.langfuse_enabled else "no-op",
    )
    logger.info(
        "server identity: algorithm=%s fingerprint=%s",
        identity.algorithm,
        identity.fingerprint,
    )
    try:
        yield
    finally:
        from ovo_server.services.idle_compact import idle_compact_manager

        await idle_compact_manager.shutdown()
        await wechat_manager.stop()
        await catalog.stop_background_refresh()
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


def _alembic_ini_path() -> Path | None:
    """Locate ``alembic.ini`` (repo-checkout layout first, then the image)."""
    candidates = [
        Path(__file__).resolve().parents[4] / "apps" / "server" / "alembic.ini",
        Path.cwd() / "alembic.ini",
        Path("/app/alembic.ini"),
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _run_migrations() -> None:
    """Blocking ``alembic upgrade head`` (runs inside a worker thread).

    ``script_location`` / ``prepend_sys_path`` in alembic.ini are CWD-relative;
    both are anchored to the config file's own directory so startup migration
    works from ANY working directory (repo checkout or ``/app`` in Docker).
    """
    from alembic.config import Config

    from alembic import command

    ini_path = _alembic_ini_path()
    if ini_path is None:
        logger.warning("alembic.ini not found — skipping automatic migration")
        return
    config = Config(str(ini_path))
    config.set_main_option("script_location", str(ini_path.parent / "alembic"))
    config.set_main_option("prepend_sys_path", str(ini_path.parent))
    command.upgrade(config, "head")
    logger.info("alembic upgrade head completed")


def _resolve_web_dist(settings: Settings) -> Path | None:
    """Locate the built web UI (apps/web/dist) when available.

    Resolution order (Phase 3 P3-PR1):
    1. explicit ``OVO_WEB_DIST_DIR``;
    2. the repo-checkout layout (``apps/web/dist`` relative to this package);
    3. ``/app/web-dist`` (the Docker image layout).

    Returns ``None`` when no build output exists — the server then runs
    API-only, exactly like Phase 0/1/2 deployments.
    """
    candidates: list[Path] = []
    if settings.web_dist_dir:
        candidates.append(Path(settings.web_dist_dir))
    candidates.append(Path(__file__).resolve().parents[4] / "apps" / "web" / "dist")
    candidates.append(Path("/app/web-dist"))
    for candidate in candidates:
        if candidate.is_dir() and (candidate / "index.html").is_file():
            return candidate
    return None


class SecurityHeadersMiddleware:
    """Attach baseline HTTP security headers without buffering SSE streams.

    ``Permissions-Policy`` intentionally allows ``microphone`` — OvO ships
    VoiceBar and Realtime voice calls. HSTS is only emitted in production.
    """

    def __init__(self, app: ASGIApp, *, default_settings: Settings) -> None:
        self._app = app
        self._default_settings = default_settings

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.setdefault("X-Content-Type-Options", "nosniff")
                headers.setdefault("X-Frame-Options", "DENY")
                headers.setdefault(
                    "Referrer-Policy", "strict-origin-when-cross-origin"
                )
                headers.setdefault(
                    "Permissions-Policy", "camera=(), geolocation=()"
                )
                app_obj = scope.get("app")
                app_state = getattr(app_obj, "state", None)
                settings: Settings = getattr(
                    app_state, "settings", self._default_settings
                )
                if settings.environment.lower() == "production":
                    headers.setdefault(
                        "Strict-Transport-Security",
                        "max-age=31536000; includeSubDomains",
                    )
            await send(message)

        await self._app(scope, receive, send_with_headers)


def create_app() -> FastAPI:
    """Application factory (used by tests and by the ASGI entrypoint)."""

    factory_settings = Settings()
    is_production = factory_settings.environment.lower() == "production"
    app = FastAPI(
        title="OpenOctopus v2 — ovo-server",
        version=__version__,
        lifespan=lifespan,
        docs_url=None if is_production else "/docs",
        redoc_url=None if is_production else "/redoc",
        openapi_url=None if is_production else "/openapi.json",
    )
    from fastapi.middleware.cors import CORSMiddleware

    app.add_middleware(
        CORSMiddleware,
        allow_origins=factory_settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(SecurityHeadersMiddleware, default_settings=factory_settings)
    app.include_router(api_router)
    # M4 security baseline: public Ed25519 server identity (key discovery +
    # challenge signing). No auth — remote-control clients call it BEFORE they
    # have anything worth authenticating with.
    from ovo_server.api.v2.server_identity import router as server_identity_router

    app.include_router(server_identity_router, prefix="/api/v2")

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

    # Step 6: pairing installer scripts (/install.sh, /install.ps1). Mounted
    # BEFORE the catch-all StaticFiles mount below so they always win.
    from ovo_server.api.install import router as install_router

    app.include_router(install_router)

    # Phase 3 P3-PR1: optional static hosting of the built React UI. Mounted
    # LAST so every API route (and /health, /ready) wins over the catch-all.
    # The SPA uses HashRouter — every route lives under "/" — so a plain
    # StaticFiles(html=True) mount is sufficient; no catch-all rewriting.
    web_dist = _resolve_web_dist(factory_settings)
    if web_dist is not None:
        from starlette.staticfiles import StaticFiles

        app.mount("/", StaticFiles(directory=str(web_dist), html=True), name="web")
        logger.info("web UI static hosting enabled: %s", web_dist)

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
