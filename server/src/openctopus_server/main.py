import asyncio
import logging
import os
import sys
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import anyio
from fastapi import FastAPI, Request, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openctopus_server.api.router import router as api_router
from openctopus_server.automations.dream import DreamService
from openctopus_server.automations.durable import (
    bind_automations,
    start_schedules,
    stop_schedules,
)
from openctopus_server.automations.heartbeat import HeartbeatPulse
from openctopus_server.channels.adapters.base import ChannelAdapter
from openctopus_server.channels.adapters.discord import (
    DiscordAdapter,
    DiscordCredentialValidator,
)
from openctopus_server.channels.adapters.slack import (
    SlackAdapter,
    SlackCredentialValidator,
)
from openctopus_server.channels.adapters.telegram import (
    TelegramAdapter,
    TelegramCredentialValidator,
)
from openctopus_server.channels.adapters.wecom import (
    WeComAdapter,
    WeComCredentialValidator,
)
from openctopus_server.channels.attachments import (
    AuthenticatedAttachmentStream,
    OwnerAttachmentResolver,
)
from openctopus_server.channels.ingress import ChannelIngress
from openctopus_server.channels.manager import (
    ChannelManager,
    PersistedChannelConfig,
)
from openctopus_server.channels.media import ChannelMediaSource
from openctopus_server.channels.outbound import ChannelOutbound
from openctopus_server.channels.recovery import (
    close_obsolete_channel_pending,
    recover_channel_pending,
)
from openctopus_server.channels.router import ChannelDeliveryRouter
from openctopus_server.channels.tool_delivery import (
    ChannelMessageDeliveryBridge,
    ChannelMessageTargetResolver,
    ChannelTargetIssueFence,
)
from openctopus_server.channels.types import (
    ChannelContextMessage,
    ChannelEvent,
    ExternalAttachmentDescriptor,
    ExternalChannel,
)
from openctopus_server.channels.wechat_manager import WeChatManager
from openctopus_server.chat.runner import ChatRuntime, get_context_admission
from openctopus_server.chat.token_estimator import initialize_token_estimator
from openctopus_server.config import get_settings
from openctopus_server.cpu_pool import get_cpu_executor, shutdown_cpu_pool
from openctopus_server.db.base import Base
from openctopus_server.db.engine import get_engine
from openctopus_server.db.models import DiscordConfig, SlackConfig, TelegramConfig, WeComConfig
from openctopus_server.devices.dependencies import get_device_registry
from openctopus_server.devices.protocol import MAX_TEXT_FRAME_BYTES
from openctopus_server.devices.registry import DeviceRegistry
from openctopus_server.errors.http import register_error_handler
from openctopus_server.frontend import FRONTEND_BUILD_DIR, install_frontend
from openctopus_server.http_client import close_shared_http_client
from openctopus_server.mcp.authority import ServerMcpAuthorityFence
from openctopus_server.mcp.connections import ConnectionManager
from openctopus_server.mcp.models import ServerMcpEnvelope, empty_server_mcp_envelope
from openctopus_server.mcp.supervisor import ServerMcpSupervisor
from openctopus_server.services.channels import ValidatedBotIdentity
from openctopus_server.services.heartbeat import publish_heartbeat_phase_two
from openctopus_server.services.identities import DefaultChannelOAuthClient
from openctopus_server.services.server_mcp import load_envelope as load_server_mcp_envelope
from openctopus_server.services.workspace_deletions import (
    WorkspaceDeletionWorker,
    recover_workspace_deletions,
)
from openctopus_server.tools.registry import (
    build_py4_registry,
    get_content_converter,
    get_web_fetch_admission,
)
from openctopus_server.workspace.builtin_skills import validate_builtin_skills
from openctopus_server.workspace.fs import WorkspaceFS, _workspace_fs_for_storage
from openctopus_server.workspace.service import WorkspaceService
from openctopus_server.workspace.storage import ObjectStorage, get_object_storage

STARTUP_PROBE_TIMEOUT_SECONDS = 60.0
DEVICE_WS_MAX_SIZE = MAX_TEXT_FRAME_BYTES
DEVICE_WS_MAX_QUEUE = 1
DEVICE_WS_PER_MESSAGE_DEFLATE = False
DEVICE_WS_PROTOCOL_PING_INTERVAL = None
_LOGGER = logging.getLogger(__name__)
_DOMAIN_422_OPERATIONS = {
    ("/api/mcp/connections", "post"),
    ("/api/mcp/connections/{connection_id}", "put"),
    ("/api/mcp/connections/{connection_id}", "delete"),
    ("/api/mcp/connections/{connection_id}/credentials", "put"),
    ("/api/mcp/connections/{connection_id}/authorize", "post"),
    ("/api/mcp/connections/{connection_id}/authorization", "delete"),
    ("/api/mcp/connections/{connection_id}/check", "post"),
    ("/api/mcp/connections/{connection_id}/disconnect", "post"),
    ("/api/mcp/authorizations/{attempt_id}/reply", "post"),
    ("/api/devices/{name}/config", "patch"),
    ("/api/workspace/files/{path}", "put"),
    ("/api/workspace/files/{path}", "patch"),
    ("/api/workspace/patch", "post"),
    ("/api/workspace/transfer", "post"),
}
_VALIDATION_422_OPERATIONS = {
    ("/api/mcp/connections", "post"),
    ("/api/mcp/connections/{connection_id}", "put"),
    ("/api/mcp/connections/{connection_id}", "delete"),
    ("/api/mcp/connections/{connection_id}/credentials", "put"),
    ("/api/mcp/connections/{connection_id}/authorize", "post"),
    ("/api/mcp/connections/{connection_id}/authorization", "delete"),
    ("/api/mcp/connections/{connection_id}/check", "post"),
    ("/api/mcp/connections/{connection_id}/disconnect", "post"),
    ("/api/mcp/authorizations/{attempt_id}/reply", "post"),
}


class _ChannelCredentialValidator:
    def __init__(self) -> None:
        self._discord = DiscordCredentialValidator()
        self._telegram = TelegramCredentialValidator()
        self._slack = SlackCredentialValidator()
        self._wecom = WeComCredentialValidator()

    async def validate_discord(self, bot_token: str) -> ValidatedBotIdentity:
        return await self._discord.validate_discord(bot_token)

    async def validate_telegram(self, bot_token: str) -> ValidatedBotIdentity:
        return await self._telegram.validate_telegram(bot_token)

    async def validate_slack(
        self,
        bot_token: str,
        app_token: str,
    ) -> ValidatedBotIdentity:
        return await self._slack.validate_slack(bot_token, app_token)

    async def validate_wecom(
        self,
        bot_id: str,
        secret: str,
    ) -> ValidatedBotIdentity:
        return await self._wecom.validate_wecom(bot_id, secret)


class OpenOctopusAPI(FastAPI):
    def openapi(self) -> dict[str, Any]:
        schema = super().openapi()
        _normalize_validation_responses(schema)
        return schema


def _normalize_validation_responses(schema: dict[str, Any]) -> None:
    for path, path_item in schema.get("paths", {}).items():
        for method, operation in path_item.items():
            if not isinstance(operation, dict):
                continue
            responses = operation.get("responses")
            if not isinstance(responses, dict):
                continue
            validation = responses.get("422")
            if not _is_generated_validation_response(validation):
                continue
            key = (path, method)
            if key not in _VALIDATION_422_OPERATIONS:
                responses.setdefault("400", _validation_error_response())
            if key in _DOMAIN_422_OPERATIONS:
                responses["422"] = _validation_error_response()
            else:
                responses.pop("422")

    components = schema.get("components", {}).get("schemas", {})
    components.pop("HTTPValidationError", None)
    components.pop("ValidationError", None)


def _validation_error_response() -> dict[str, Any]:
    return {
        "description": "Invalid request.",
        "content": {
            "application/json": {
                "schema": {"$ref": "#/components/schemas/ErrorResponse"},
            }
        },
    }


def _is_generated_validation_response(response: object) -> bool:
    if not isinstance(response, dict):
        return False
    try:
        ref = response["content"]["application/json"]["schema"]["$ref"]
    except (KeyError, TypeError):
        return False
    return isinstance(ref, str) and ref == "#/components/schemas/HTTPValidationError"


async def _close_lifespan_resources(
    *,
    channel_ingress: ChannelIngress | None,
    channel_manager: ChannelManager | None,
    wechat_manager: WeChatManager | None = None,
    server_mcp_supervisor: ServerMcpSupervisor | None,
    runtime: ChatRuntime | None,
    device_registry: DeviceRegistry | None,
    deletion_worker: WorkspaceDeletionWorker | None,
    workspace_fs: WorkspaceFS | None = None,
    content_converter: Any | None = None,
    object_storage: ObjectStorage | None,
    engine: AsyncEngine | None,
) -> None:
    # Register in reverse teardown order so AsyncExitStack unwinds LIFO cleanly.
    async with AsyncExitStack() as stack:
        stack.push_async_callback(shutdown_cpu_pool)
        stack.push_async_callback(close_shared_http_client)
        if engine is not None:
            stack.push_async_callback(engine.dispose)
        if object_storage is not None:
            stack.push_async_callback(object_storage.close)
        if content_converter is not None and hasattr(content_converter, "close"):
            stack.push_async_callback(content_converter.close)
        if workspace_fs is not None:
            stack.push_async_callback(workspace_fs.close)
        if deletion_worker is not None:
            stack.push_async_callback(deletion_worker.close)
        if device_registry is not None:
            stack.push_async_callback(device_registry.close)
        if server_mcp_supervisor is not None:
            stack.push_async_callback(server_mcp_supervisor.shutdown)
        if channel_manager is not None:
            stack.push_async_callback(channel_manager.shutdown)
        if wechat_manager is not None:
            stack.push_async_callback(wechat_manager.stop)
        if runtime is not None:
            stack.push_async_callback(runtime.close)
        if server_mcp_supervisor is not None:
            stack.push_async_callback(server_mcp_supervisor.begin_shutdown)
        if channel_manager is not None:
            stack.push_async_callback(channel_manager.begin_shutdown)
        stack.push_async_callback(stop_schedules)
        if channel_ingress is not None:
            async def _drain_ingress() -> None:
                channel_ingress.close_gate()
                await channel_ingress.drain()

            stack.push_async_callback(_drain_ingress)


async def _load_server_mcp_authority(engine: AsyncEngine) -> ServerMcpEnvelope:
    async with AsyncSession(engine, expire_on_commit=False) as db:
        envelope = await load_server_mcp_envelope(db)
        await db.rollback()
        return envelope


async def _fetch_recent_channel_context(
    channel_manager: ChannelManager,
    event: ChannelEvent,
    *,
    limit: int,
) -> tuple[ChannelContextMessage, ...]:
    if limit != 100:
        return ()
    adapter = channel_manager.adapter_lookup(event.platform)
    if adapter is None:
        return ()
    try:
        result = await adapter.fetch_recent_context(
            chat_id=event.chat_id,
            before_message_id=event.source_message_id,
            limit=100,
        )
    except Exception:
        _LOGGER.warning(
            "Channel context fetch failed",
            extra={
                "event": "channel_context_fetch_failed",
                "platform": event.platform,
                "error_code": "channel_history_fetch_exception",
                "context_count": 0,
            },
        )
        return ()
    if result.status == "available":
        return result.messages
    if result.status == "failed":
        error_code = result.error_code
        if (
            not error_code
            or len(error_code) > 128
            or not all(
                character.isascii() and (character.isalnum() or character in "_-.")
                for character in error_code
            )
        ):
            error_code = "channel_history_unavailable"
        _LOGGER.warning(
            "Channel context fetch failed",
            extra={
                "event": "channel_context_fetch_failed",
                "platform": event.platform,
                "error_code": error_code,
                "context_count": 0,
            },
        )
    return ()


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    # Route any third-party asyncio.to_thread / run_in_executor(None, ...) calls
    # through our bounded CPU pool and cap AnyIO's sync-dependency thread limiter
    # so the process stays strictly under 15 OS threads even at 500+ sessions.
    asyncio.get_running_loop().set_default_executor(get_cpu_executor())
    anyio.to_thread.current_default_thread_limiter().total_tokens = 2
    validate_builtin_skills()
    try:
        settings = get_settings()
        initialize_token_estimator()
    except Exception as exc:
        print(f"Config validation failed: {exc}", file=sys.stderr)
        sys.exit(1)

    content_converter = get_content_converter()
    try:
        await content_converter.probe()
    except Exception as exc:
        print(f"Content conversion probe failed: {exc}", file=sys.stderr)
        sys.exit(1)

    engine = get_engine()
    try:
        async with engine.begin() as conn:
            await conn.execute(text("SELECT 1"))
            await conn.execute(text("CREATE EXTENSION IF NOT EXISTS pgcrypto"))
            await conn.run_sync(Base.metadata.create_all)
    except Exception as exc:
        print(f"Database bootstrap failed: {exc}", file=sys.stderr)
        await _close_lifespan_resources(
            channel_ingress=None,
            channel_manager=None,
            server_mcp_supervisor=None,
            runtime=None,
            device_registry=None,
            deletion_worker=None,
            object_storage=None,
            engine=engine,
        )
        sys.exit(1)

    object_storage = None
    try:
        object_storage = get_object_storage()
        await asyncio.wait_for(
            object_storage.probe_startup(),
            timeout=STARTUP_PROBE_TIMEOUT_SECONDS,
        )
        await asyncio.wait_for(
            object_storage.recover_transfer_uploads(),
            timeout=STARTUP_PROBE_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        print(f"Object storage probe failed: {exc}", file=sys.stderr)
        if object_storage is not None:
            try:
                await object_storage.close()
            except Exception:
                pass
        await engine.dispose()
        sys.exit(1)

    workspace_fs = _workspace_fs_for_storage(object_storage)
    try:
        await recover_workspace_deletions(
            engine,
            workspace_fs,
            retire_only=True,
        )
    except Exception as exc:
        print(f"Workspace deletion recovery failed: {exc}", file=sys.stderr)
        try:
            await object_storage.close()
        except Exception:
            pass
        await engine.dispose()
        sys.exit(1)

    deletion_worker: WorkspaceDeletionWorker | None = None
    server_mcp_supervisor: ServerMcpSupervisor | None = None
    heartbeat_pulse: HeartbeatPulse | None = None
    dream_service: DreamService | None = None
    channel_manager = getattr(app.state, "channel_runtime", None)
    wechat_manager = getattr(app.state, "wechat_manager", None)
    channel_delivery_router = getattr(app.state, "channel_delivery_router", None)
    channel_ingress = getattr(app.state, "channel_ingress", None)
    server_mcp_authority = getattr(app.state, "server_mcp_authority", None)
    if server_mcp_authority is None:
        server_mcp_authority = ServerMcpAuthorityFence(empty_server_mcp_envelope())
        app.state.server_mcp_authority = server_mcp_authority
    runtime = getattr(app.state, "chat_runtime", None)
    device_registry = getattr(runtime, "device_registry", None)
    try:
        deletion_worker = WorkspaceDeletionWorker(
            engine,
            workspace_fs,
            purge_timeout_seconds=settings.workspace_deletion_purge_timeout_seconds,
            shutdown_grace_seconds=settings.workspace_deletion_shutdown_grace_seconds,
            run_immediately=True,
        )
        deletion_worker.start()

        server_mcp_supervisor = getattr(
            app.state,
            "server_mcp_supervisor",
            None,
        )
        if server_mcp_supervisor is None:
            server_mcp_supervisor = ServerMcpSupervisor.create_default()
            server_mcp_supervisor.connections = ConnectionManager(engine, server_mcp_supervisor)
            await server_mcp_supervisor.connections.start()
            envelope = await _load_server_mcp_authority(engine)
            server_mcp_authority.publish(envelope)
            await server_mcp_supervisor.start(envelope)
            app.state.server_mcp_supervisor = server_mcp_supervisor

        workspace_service = WorkspaceService(workspace_fs)
        if runtime is None:
            device_registry = get_device_registry()
            runtime_ref: ChatRuntime | None = None
            ingress_ref: ChannelIngress | None = None

            async def route_channel_event(
                event: ChannelEvent,
            ) -> object | None:
                ingress = ingress_ref
                if ingress is None:
                    raise RuntimeError("Channel ingress is not initialized")
                return await ingress.accept_external(event=event)

            async def recover_ready_channel(
                channel: ExternalChannel,
                binding_generation: UUID,
            ) -> None:
                active_runtime = runtime_ref
                if active_runtime is None:
                    raise RuntimeError("Chat runtime is not initialized")
                await recover_channel_pending(
                    engine,
                    active_runtime,
                    channel,
                    binding_generation,
                )

            def build_channel_adapter(
                config: PersistedChannelConfig,
                runtime_generation: UUID,
            ) -> ChannelAdapter:
                media_source = ChannelMediaSource(
                    engine,
                    workspace_service=workspace_service,
                    device_registry=device_registry,
                    idle_timeout_seconds=(settings.device_transfer_idle_timeout_seconds),
                )
                if isinstance(config, DiscordConfig):
                    return cast(
                        ChannelAdapter,
                        DiscordAdapter(
                            bot_token=config.bot_token,
                            bot_user_id=config.bot_user_id,
                            binding_generation=config.binding_generation,
                            runtime_generation=runtime_generation,
                            media_opener=media_source,
                        ),
                    )
                if isinstance(config, TelegramConfig):
                    return cast(
                        ChannelAdapter,
                        TelegramAdapter(
                            bot_token=config.bot_token,
                            bot_user_id=config.bot_user_id,
                            bot_username=config.bot_username,
                            binding_generation=config.binding_generation,
                            runtime_generation=runtime_generation,
                            media_opener=media_source,
                        ),
                    )
                if isinstance(config, SlackConfig):
                    return cast(
                        ChannelAdapter,
                        SlackAdapter(
                            bot_token=config.bot_token,
                            app_token=config.app_token,
                            bot_user_id=config.bot_user_id,
                            binding_generation=config.binding_generation,
                            runtime_generation=runtime_generation,
                            media_opener=media_source,
                        ),
                    )
                assert isinstance(config, WeComConfig)
                return cast(
                    ChannelAdapter,
                    WeComAdapter(
                        bot_id=config.bot_id,
                        secret=config.secret,
                        binding_generation=config.binding_generation,
                        runtime_generation=runtime_generation,
                    ),
                )

            channel_manager = ChannelManager(
                engine,
                adapter_factory=build_channel_adapter,
                event_sink=route_channel_event,
                ready_recovery=recover_ready_channel,
            )
            wechat_manager = WeChatManager(
                engine,
                runtime=None,
                workspace_service=workspace_service,
            )
            channel_delivery_router = ChannelDeliveryRouter(
                engine,
                adapter_lookup=channel_manager.adapter_lookup,
                wechat_adapter_lookup=wechat_manager.adapter_for_user,
                issue_fence=ChannelTargetIssueFence(
                    engine,
                    runtime_status=channel_manager.status,
                    wechat_online=wechat_manager.is_user_online,
                ),
            )
            channel_outbound = ChannelOutbound(channel_delivery_router)
            runtime = ChatRuntime(
                engine,
                workspace_service=workspace_service,
                tool_registry=build_py4_registry(
                    engine,
                    workspace_service,
                    workspace_fs,
                    web_admission=get_web_fetch_admission(),
                    content_converter=content_converter,
                    device_registry=device_registry,
                    server_mcp_dispatcher=server_mcp_supervisor,
                    server_mcp_authority=server_mcp_authority,
                    message_target_resolver=ChannelMessageTargetResolver(engine),
                    message_delivery_router=ChannelMessageDeliveryBridge(channel_delivery_router),
                    channel_adapter_lookup=channel_manager.adapter_lookup,
                    connection_manager_provider=lambda: server_mcp_supervisor.connections,
                    browser_admission_provider=lambda: (
                        runtime_ref.browser_admission if runtime_ref is not None else None
                    ),
                ),
                context_admission=get_context_admission(),
                device_registry=device_registry,
                server_mcp_sessions=server_mcp_supervisor,
                channel_final_delivery=channel_outbound,
            )
            runtime_ref = runtime
            wechat_manager._runtime = runtime

            async def fetch_channel_context(
                event: ChannelEvent,
                *,
                limit: int,
            ) -> tuple[ChannelContextMessage, ...]:
                return await _fetch_recent_channel_context(
                    channel_manager,
                    event,
                    limit=limit,
                )

            async def open_channel_attachment(
                event: ChannelEvent,
                attachment: ExternalAttachmentDescriptor,
            ) -> AuthenticatedAttachmentStream:
                adapter = channel_manager.adapter_lookup(event.platform)
                if adapter is None:
                    raise LookupError("Channel adapter is unavailable")
                return await adapter.open_authenticated_attachment(event, attachment)

            channel_ingress = ChannelIngress(
                engine,
                runtime,
                is_current_runtime=channel_manager.is_current_runtime,
                context_fetcher=fetch_channel_context,
                policy_delivery=channel_outbound.deliver_policy,
                processing_reaction=channel_outbound.add_processing_reaction,
                owner_attachment_resolver=OwnerAttachmentResolver(
                    engine,
                    workspace_service=workspace_service,
                    open_authenticated=open_channel_attachment,
                ),
            )
            ingress_ref = channel_ingress
            app.state.chat_runtime = runtime
            browser_admission = getattr(runtime, "browser_admission", None)
            if browser_admission is not None:
                app.state.browser_admission = browser_admission
            app.state.channel_runtime = channel_manager
            app.state.wechat_manager = wechat_manager
            app.state.channel_delivery_router = channel_delivery_router
            app.state.channel_ingress = channel_ingress
            app.state.channel_credential_validator = _ChannelCredentialValidator()
            if getattr(app.state, "channel_oauth_client", None) is None:
                app.state.channel_oauth_client = DefaultChannelOAuthClient()
        heartbeat_pulse = HeartbeatPulse(
            engine=engine,
            runtime=runtime,
            workspace_service=workspace_service,
            publish_phase_two=lambda request: publish_heartbeat_phase_two(
                engine,
                runtime,
                request,
            ),
        )
        app.state.heartbeat_pulse = heartbeat_pulse
        dream_service = DreamService(
            engine=engine,
            memory=runtime.memory.store,
            writer=runtime,
        )
        app.state.dream_service = dream_service
        bind_automations(heartbeat_pulse, dream_service)
        await runtime.durable.start()
        await close_obsolete_channel_pending(engine, runtime)
        if channel_delivery_router is not None:
            await channel_delivery_router.repair_incomplete_deliveries()
        if channel_manager is not None:
            await channel_manager.startup()
        if wechat_manager is not None:
            await wechat_manager.start()
        await start_schedules()
    except BaseException:
        await _close_lifespan_resources(
            channel_ingress=channel_ingress,
            channel_manager=channel_manager,
            wechat_manager=wechat_manager,
            server_mcp_supervisor=server_mcp_supervisor,
            runtime=runtime,
            device_registry=device_registry,
            deletion_worker=deletion_worker,
            workspace_fs=workspace_fs,
            content_converter=content_converter,
            object_storage=object_storage,
            engine=engine,
        )
        raise

    try:
        yield
    finally:
        await _close_lifespan_resources(
            channel_ingress=channel_ingress,
            channel_manager=channel_manager,
            wechat_manager=wechat_manager,
            server_mcp_supervisor=server_mcp_supervisor,
            runtime=runtime,
            device_registry=device_registry,
            deletion_worker=deletion_worker,
            workspace_fs=workspace_fs,
            content_converter=content_converter,
            object_storage=object_storage,
            engine=engine,
        )


def create_app(*, frontend_dir: Path | None = FRONTEND_BUILD_DIR) -> FastAPI:
    app = OpenOctopusAPI(title="OpenOctopus", lifespan=_lifespan)
    app.state.server_mcp_authority = ServerMcpAuthorityFence(empty_server_mcp_envelope())

    @app.middleware("http")
    async def private_connection_responses(request: Request, call_next: Any) -> Response:
        response: Response = await call_next(request)
        path = request.url.path
        if (
            path.startswith("/api/mcp/")
            or path.startswith("/api/identities/")
            or path.startswith("/api/channels/wechat/personal")
            or (path.startswith("/api/channels/") and "/oauth/" in path)
        ):
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
        return response

    app.include_router(api_router)
    register_error_handler(app)
    install_frontend(app, frontend_dir)
    return app


app = create_app()


if __name__ == "__main__":
    os.environ.setdefault("UV_THREADPOOL_SIZE", "2")
    import uvicorn

    settings = get_settings()
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        ws_max_size=DEVICE_WS_MAX_SIZE,
        ws_max_queue=DEVICE_WS_MAX_QUEUE,
        ws_per_message_deflate=DEVICE_WS_PER_MESSAGE_DEFLATE,
        ws_ping_interval=DEVICE_WS_PROTOCOL_PING_INTERVAL,
    )
