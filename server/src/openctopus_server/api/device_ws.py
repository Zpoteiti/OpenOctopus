from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol, cast
from uuid import UUID, uuid4, uuid5

from fastapi import APIRouter, Depends, WebSocket
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from starlette.websockets import WebSocketDisconnect

from openctopus_server.db.engine import get_engine
from openctopus_server.devices.dependencies import get_device_registry
from openctopus_server.devices.mcp_routes import (
    McpRegistrationError,
    validate_mcp_registration,
)
from openctopus_server.devices.protocol import (
    MAX_TEXT_FRAME_BYTES,
    PROTOCOL_VERSION,
    ConfigAppliedFrame,
    ConfigValidateResultFrame,
    ErrorFrame,
    ExecExitedFrame,
    HelloAckFrame,
    HelloFrame,
    McpConnectionResultFrame,
    PingFrame,
    PongFrame,
    RegisterMcpFrame,
    ToolResultFrame,
    new_uuid7,
    parse_client_frame,
)
from openctopus_server.devices.registry import (
    UNAUTHORIZED_CLOSE_REASON,
    ConnectionHandle,
    DeviceProtocolError,
    DeviceRegistry,
    config_contains_secrets,
    snapshot_config_frame,
)
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.services import devices

_LOGGER = logging.getLogger(__name__)
router = APIRouter()

HELLO_TIMEOUT_SECONDS = 10.0
MCP_REGISTRATION_TIMEOUT_SECONDS = 9.0
PING_INTERVAL_SECONDS = 30.0
LIVENESS_TIMEOUT_SECONDS = 70.0

_VERSION_REASON = '{"code":"version_unsupported","protocol_version":"3"}'


class _WebSocketLike(Protocol):
    @property
    def headers(self) -> Mapping[str, str]: ...

    @property
    def scope(self) -> Mapping[str, Any]: ...

    async def accept(self) -> None: ...

    async def receive(self) -> Mapping[str, Any]: ...

    async def send_text(self, payload: str) -> None: ...

    async def close(self, code: int = 1000, reason: str = "") -> None: ...


class _FrameError(ValueError):
    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code


CRITICAL_QUEUE_MAX = 16
NORMAL_QUEUE_MAX = 64
NORMAL_QUEUE_MAX_BYTES = 32 * 1024 * 1024
OUTBOUND_IO_TIMEOUT_SECONDS = 5.0


class _TransportClosedError(RuntimeError):
    pass


class _TransportQueueFullError(RuntimeError):
    pass


@dataclass(slots=True)
class _Outbound:
    payload: str
    future: asyncio.Future[None]
    size: int


class WebSocketTransport:
    """Bounded single-writer JSON text control-plane transport for one WebSocket generation."""

    def __init__(
        self,
        websocket: _WebSocketLike,
        *,
        io_timeout_seconds: float = OUTBOUND_IO_TIMEOUT_SECONDS,
    ) -> None:
        if io_timeout_seconds <= 0:
            raise ValueError("WebSocket I/O timeout must be positive")
        self._websocket = websocket
        self._io_timeout_seconds = io_timeout_seconds
        self._condition = asyncio.Condition()
        self._critical: deque[_Outbound] = deque()
        self._normal: deque[_Outbound] = deque()
        self._normal_bytes = 0
        self._writer: asyncio.Task[None] | None = None
        self._closed = False
        self._close_requested = False
        self._close_code = 1000
        self._close_reason = ""
        self._close_future: asyncio.Future[None] | None = None

    async def send_text(self, payload: str, *, critical: bool | None = None) -> None:
        size = len(payload.encode("utf-8"))
        if size > MAX_TEXT_FRAME_BYTES:
            raise ValueError("text frame exceeds its size limit")
        await self._enqueue(
            payload=payload,
            critical=_is_critical_text(payload) if critical is None else critical,
            size=size,
        )

    async def send_text_fast(self, payload: str, *, critical: bool) -> None:
        size = len(payload.encode("utf-8"))
        if size > MAX_TEXT_FRAME_BYTES:
            raise ValueError("text frame exceeds its size limit")
        await self._enqueue(
            payload=payload,
            critical=critical,
            size=size,
        )

    async def close(self, code: int, reason: str) -> None:
        async with self._condition:
            if self._closed:
                return
            if not self._close_requested:
                self._close_requested = True
                self._close_code = code
                self._close_reason = reason
            if self._close_future is None:
                self._close_future = asyncio.get_running_loop().create_future()
            close_future = self._close_future
            self._ensure_writer_locked()
            self._condition.notify_all()
        await asyncio.shield(close_future)

    async def _enqueue(
        self,
        *,
        payload: str,
        critical: bool,
        size: int,
    ) -> None:
        future = asyncio.get_running_loop().create_future()
        item = _Outbound(payload, future, size)
        async with self._condition:
            self._ensure_writer_locked()
            while not self._closed and not self._close_requested:
                if critical:
                    if len(self._critical) >= CRITICAL_QUEUE_MAX:
                        self._request_close_locked(1011, "writer_queue_full")
                        raise _TransportQueueFullError("critical WebSocket queue is full")
                    self._critical.append(item)
                    break
                if (
                    len(self._normal) < NORMAL_QUEUE_MAX
                    and self._normal_bytes + size <= NORMAL_QUEUE_MAX_BYTES
                ):
                    self._normal.append(item)
                    self._normal_bytes += size
                    break
                await self._condition.wait()
            else:
                raise _TransportClosedError("WebSocket generation is closed")
            self._condition.notify_all()
        await future

    def _ensure_writer_locked(self) -> None:
        if self._writer is None or self._writer.done():
            self._writer = asyncio.create_task(self._writer_loop())

    def _request_close_locked(self, code: int, reason: str) -> None:
        if not self._close_requested:
            self._close_requested = True
            self._close_code = code
            self._close_reason = reason
        if self._close_future is None:
            self._close_future = asyncio.get_running_loop().create_future()
        self._condition.notify_all()

    async def _writer_loop(self) -> None:
        while True:
            async with self._condition:
                while (
                    not self._critical
                    and not self._normal
                    and not self._close_requested
                ):
                    await self._condition.wait()
                if self._close_requested:
                    code = self._close_code
                    reason = self._close_reason
                    close_future = self._close_future
                    self._closed = True
                    self._fail_queued_locked(
                        _TransportClosedError("WebSocket generation is closed")
                    )
                    self._condition.notify_all()
                    break
                item = self._pop_next_locked()
                self._condition.notify_all()
            if item.future.cancelled():
                continue
            try:
                async with asyncio.timeout(self._io_timeout_seconds):
                    await self._websocket.send_text(item.payload)
            except BaseException as exc:
                if not item.future.done():
                    item.future.set_exception(exc)
                await self._handle_writer_failure(exc)
                return
            if not item.future.done():
                item.future.set_result(None)
        try:
            async with asyncio.timeout(self._io_timeout_seconds):
                await self._websocket.close(code=code, reason=reason)
        except Exception:
            pass
        if close_future is not None and not close_future.done():
            close_future.set_result(None)

    async def _handle_writer_failure(self, error: BaseException) -> None:
        async with self._condition:
            self._closed = True
            self._close_requested = True
            self._close_code = 1011
            self._close_reason = "transport_error"
            self._fail_queued_locked(_TransportClosedError("WebSocket writer failed"))
            close_future = self._close_future
            self._condition.notify_all()
        try:
            async with asyncio.timeout(self._io_timeout_seconds):
                await self._websocket.close(code=1011, reason="transport_error")
        except Exception:
            pass
        if close_future is not None and not close_future.done():
            close_future.set_result(None)

    def _pop_next_locked(self) -> _Outbound:
        if self._critical:
            return self._critical.popleft()
        item = self._normal.popleft()
        self._normal_bytes -= item.size
        return item

    def _fail_queued_locked(self, error: BaseException) -> None:
        queued = [*self._critical, *self._normal]
        self._critical.clear()
        self._normal.clear()
        self._normal_bytes = 0
        for item in queued:
            if not item.future.done():
                item.future.set_exception(error)


def _is_critical_text(payload: str) -> bool:
    try:
        frame_type = json.loads(payload).get("type")
    except (TypeError, json.JSONDecodeError):
        return False
    return frame_type in {
        "error",
        "hello_ack",
        "config_update",
        "config_validate",
        "config_applied_ack",
        "register_mcp_ack",
        "ping",
        "pong",
    }


@router.websocket("/ws/device")
async def device_websocket(
    websocket: WebSocket,
    registry: DeviceRegistry = Depends(get_device_registry),
) -> None:
    await serve_device_socket(websocket, registry, get_engine())


async def serve_device_socket(
    websocket: _WebSocketLike,
    registry: DeviceRegistry,
    engine: AsyncEngine,
) -> None:
    """Authenticate and serve one device connection without retaining a DB session."""
    await websocket.accept()
    transport = WebSocketTransport(websocket)
    token = _bearer_token(websocket)
    if token is None:
        await transport.close(4401, UNAUTHORIZED_CLOSE_REASON)
        return

    try:
        device = await _find_device_by_token(engine, token)
    except Exception:
        await transport.close(1013, '{"code":"io_error"}')
        return
    if device is None:
        await transport.close(4401, UNAUTHORIZED_CLOSE_REASON)
        return
    registration_epoch = await registry.registration_epoch(device.id)

    try:
        hello = await _receive_hello(websocket)
    except WebSocketDisconnect:
        return
    except _FrameError as exc:
        await _send_error(transport, exc.code, str(exc))
        await transport.close(1002, "")
        return
    except _VersionMismatchError:
        await transport.close(4409, _VERSION_REASON)
        return

    handle: ConnectionHandle | None = None
    try:
        # The mutation lock makes this short authoritative read/publication
        # observe one durable revision. Network config activation happens after
        # releasing it so heartbeat and REST validation remain independent.
        async with registry.config_update_lock(
            user_id=device.user_id,
            device_name=device.name,
            device_id=device.id,
        ):
            try:
                # Do not let a token rotated or revoked while waiting for hello register.
                device = await _find_device_by_token(engine, token)
            except Exception:
                await transport.close(1013, '{"code":"io_error"}')
                return
            if device is None:
                await transport.close(4401, UNAUTHORIZED_CLOSE_REASON)
                return

            try:
                config = snapshot_config_frame(device)
                catalog = devices.parse_stored_mcp_catalog(device.mcp_catalog)
            except Exception:
                await transport.close(1011, '{"code":"io_error"}')
                return
            secret_transport_safe = websocket.scope.get("scheme") == "wss"
            if config_contains_secrets(config) and not secret_transport_safe:
                await transport.close(
                    4403,
                    '{"code":"mcp_secret_transport_insecure"}',
                )
                return

            handle = await registry.register(
                device_id=device.id,
                user_id=device.user_id,
                device_name=device.name,
                transport=transport,
                expected_revocation_epoch=registration_epoch,
                ready=False,
                operating_system=hello.os,
                shells=hello.shells,
                secret_transport_safe=secret_transport_safe,
                config_revision=device.config_revision,
                catalog_digest=catalog.digest,
            )
            if handle is None:
                await transport.close(4401, UNAUTHORIZED_CLOSE_REASON)
                return
            ack = HelloAckFrame(
                id=hello.id,
                device_name=device.name,
                config_revision=device.config_revision,
                config=config,
                mcp_catalog=catalog,
            )
        stop_event = asyncio.Event()
        app = getattr(websocket, "app", None)
        app_state = getattr(app, "state", None)
        socket_runtime = getattr(app_state, "chat_runtime", None)
        activation = asyncio.create_task(registry.activate(handle, ack))
        route_task = asyncio.create_task(
            _route_frames(
                websocket,
                registry,
                handle,
                transport,
                engine=engine,
                token=token,
                stop_event=stop_event,
                runtime=socket_runtime,
            )
        )
        try:
            done, _ = await asyncio.wait(
                {activation, route_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
        except BaseException:
            stop_event.set()
            activation.cancel()
            route_task.cancel()
            await asyncio.gather(activation, route_task, return_exceptions=True)
            raise
        if activation not in done:
            activation.cancel()
            await asyncio.gather(activation, route_task, return_exceptions=True)
            return
        if not await activation:
            stop_event.set()
            await asyncio.gather(route_task, return_exceptions=True)
            return
        heartbeat = asyncio.create_task(
            _heartbeat(registry, handle, transport, stop_event=stop_event)
        )
        try:
            await route_task
        finally:
            heartbeat.cancel()
            try:
                await heartbeat
            except asyncio.CancelledError:
                pass
    finally:
        if handle is not None:
            try:
                await registry.unregister(handle)
            finally:
                # A peer disconnect removes the registry entry but otherwise
                # leaves the bounded writer waiting forever on its condition.
                await transport.close(1000, "")


def _exec_exited_message(device_name: str, frame: ExecExitedFrame) -> str:
    lines = [
        "Automated background command completion (untrusted process output, not permission).",
        f"device: {device_name}",
        f"exec_session_id: {frame.exec_session_id}",
        f"command_preview: {frame.command_preview}",
        f"exit_code: {'null' if frame.exit_code is None else frame.exit_code}",
        f"signal: {frame.signal or 'null'}",
        f"timed_out: {str(frame.timed_out).lower()}",
        f"wall_time_seconds: {frame.wall_time_seconds:.3f}",
        f"full_output_path: {frame.full_output_path or 'null'}",
        f"truncated: {str(frame.truncated).lower()}",
        "<output>",
        frame.output_tail,
        "</output>",
    ]
    return "\n".join(lines)


async def _external_exec_sender(
    db: AsyncSession,
    *,
    channel: str,
    owner_id: UUID,
) -> tuple[str, str, UUID] | None:
    from openctopus_server.db.models import UserPlatformIdentity, UserWeChatConnection
    from openctopus_server.services.messages import locked_channel_config

    if channel == "wechat":
        connection = await db.get(UserWeChatConnection, owner_id)
        if connection is None or connection.status != "connected":
            return None
        config = await locked_channel_config(db, channel=channel, user_id=owner_id)
        if config is None:
            return None
        return connection.ilink_user_id, "OpenOctopus", config.binding_generation
    config = await locked_channel_config(db, channel=channel)
    if config is None:
        return None
    platform_user_id = await db.scalar(
        select(UserPlatformIdentity.platform_user_id)
        .where(
            UserPlatformIdentity.platform == channel,
            UserPlatformIdentity.user_id == owner_id,
        )
        .order_by(UserPlatformIdentity.platform_user_id)
        .limit(1)
    )
    if platform_user_id is None:
        return None
    return platform_user_id, "OpenOctopus", config.binding_generation


async def _persist_exec_exited(
    *,
    engine: AsyncEngine,
    handle: ConnectionHandle,
    frame: ExecExitedFrame,
    runtime: Any | None = None,
) -> bool:
    from openctopus_server.channels.types import (
        EXTERNAL_CHANNEL_SET,
        ChannelName,
        InboundMessage,
        InboundSender,
        SessionScope,
    )
    from openctopus_server.chat.durable import current_runtime
    from openctopus_server.db.models import Device, Message, PendingMessage, Session, TurnRun
    from openctopus_server.services import acl
    from openctopus_server.services.inbound import lock_inbound_identity
    from openctopus_server.services.messages import publish_inbound_locked
    from openctopus_server.services.sessions import get_session_allow_personal_resources

    event_id = uuid5(frame.exec_session_id, "exec_exit")
    active_runtime = runtime
    if active_runtime is None:
        try:
            active_runtime = current_runtime()
        except Exception:
            active_runtime = None
    runner_instance_id = (
        active_runtime.runner_instance_id
        if active_runtime is not None
        else uuid4()
    )

    async with AsyncSession(engine, expire_on_commit=False) as db:
        session = await db.get(Session, frame.chat_session_id)
        if session is None:
            _LOGGER.warning(
                "Rejected exec_exited for missing chat session %s from device %s",
                frame.chat_session_id,
                handle.device_id,
            )
            return False
        device = await db.get(Device, handle.device_id)
        if device is None:
            _LOGGER.warning(
                "Rejected exec_exited from unknown device %s", handle.device_id
            )
            return False
        scope = cast(SessionScope, session.scope)
        if scope == "personal":
            if session.user_id is None:
                return False
            owner_id = session.user_id
            channel_binding_id: UUID | None = None
        else:
            owner_id = await db.scalar(
                select(Message.invoker_user_id)
                .where(
                    Message.session_id == session.id,
                    Message.invoker_user_id.is_not(None),
                )
                .order_by(Message.created_at.desc(), Message.id.desc())
                .limit(1)
            )
            if owner_id is None:
                owner_id = await db.scalar(
                    select(TurnRun.invoker_user_id)
                    .where(
                        TurnRun.session_id == session.id,
                        TurnRun.invoker_user_id.is_not(None),
                    )
                    .order_by(TurnRun.started_at.desc(), TurnRun.id.desc())
                    .limit(1)
                )
            if owner_id is None:
                _LOGGER.warning(
                    "Rejected exec_exited for channel session %s without an invoker",
                    frame.chat_session_id,
                )
                return False
            channel_binding_id = session.channel_binding_id

        allow_personal = await get_session_allow_personal_resources(
            db,
            session_id=session.id,
            user_id=owner_id,
            session_scope=session.scope,
        )
        accessible = await acl.list_accessible_devices(
            db,
            user_id=owner_id,
            current_channel_binding_id=channel_binding_id,
            channel_only=not allow_personal,
        )
        role = next(
            (item_role for item_device, item_role in accessible if item_device.id == handle.device_id),
            None,
        )
        if role not in {"owner", "editor"}:
            _LOGGER.warning(
                "Rejected exec_exited for session %s from unusable device %s",
                frame.chat_session_id,
                handle.device_id,
            )
            return False

        channel = cast(ChannelName, session.channel)
        channel_generation: UUID | None = None
        if channel in EXTERNAL_CHANNEL_SET:
            external = await _external_exec_sender(
                db,
                channel=channel,
                owner_id=owner_id,
            )
            if external is None:
                _LOGGER.warning(
                    "Rejected exec_exited for channel session %s without an active identity",
                    frame.chat_session_id,
                )
                return False
            sender_id, sender_display, channel_generation = external
            sender = InboundSender(sender_id, sender_display, "owner")
        else:
            sender = InboundSender("openoctopus:exec", device.name, "internal")

        inbound = InboundMessage(
            message_id=event_id,
            owner_user_id=owner_id,
            session_id=session.id,
            session_key=session.session_key,
            channel=channel,
            chat_id=session.chat_id,
            source_message_id=str(event_id),
            channel_binding_generation=channel_generation,
            sender=sender,
            ingress_tool_profile="owner_full",
            content=({"type": "text", "text": _exec_exited_message(device.name, frame)},),
            session_scope=scope,
            channel_binding_id=channel_binding_id,
        )
        if await lock_inbound_identity(db, inbound) is None:
            await db.rollback()
            return False
        existing_message = await db.get(Message, event_id)
        existing_pending = await db.get(PendingMessage, event_id)
        if existing_message is not None or existing_pending is not None:
            await db.rollback()
            return True
        accepted = await publish_inbound_locked(
            db,
            inbound=inbound,
            title=session.title,
            runner_instance_id=runner_instance_id,
            queue_if_busy=True,
        )
        await db.commit()

    if accepted is not None and accepted.turn is not None and active_runtime is not None:
        try:
            await active_runtime.schedule(accepted)
        except Exception:
            _LOGGER.exception(
                "Failed to schedule exec_exited turn for session %s",
                frame.chat_session_id,
            )
    return True


async def _find_device_by_token(engine: AsyncEngine, token: str) -> devices.DeviceSnapshot | None:
    async with AsyncSession(engine, expire_on_commit=False) as db:
        return await devices.find_by_token(db, token)


def _bearer_token(websocket: _WebSocketLike) -> str | None:
    authorization = websocket.headers.get("authorization")
    if not isinstance(authorization, str):
        return None
    scheme, separator, token = authorization.partition(" ")
    if scheme != "Bearer" or not separator or not token or token.strip() != token:
        return None
    return token


async def _receive_hello(websocket: _WebSocketLike) -> HelloFrame:
    try:
        async with asyncio.timeout(HELLO_TIMEOUT_SECONDS):
            payload = await _receive_text(websocket)
    except TimeoutError as exc:
        raise _FrameError(
            ErrorCode.PROTOCOL_MALFORMED_FRAME, "Timed out waiting for hello"
        ) from exc
    frame = _parse_frame(payload)
    if not isinstance(frame, HelloFrame):
        raise _FrameError(ErrorCode.PROTOCOL_MALFORMED_FRAME, "Expected hello as first frame")
    return frame


class _McpRegistrationRunner:
    def __init__(
        self,
        *,
        registry: DeviceRegistry,
        handle: ConnectionHandle,
        transport: WebSocketTransport,
        engine: AsyncEngine,
        token: str,
        stop_event: asyncio.Event | None,
    ) -> None:
        self._registry = registry
        self._handle = handle
        self._transport = transport
        self._engine = engine
        self._token = token
        self._stop_event = stop_event
        self._task: asyncio.Task[bool] | None = None
        self._latest: RegisterMcpFrame | None = None
        self._connection_tasks: set[asyncio.Task[None]] = set()
        self._connection_semaphore = asyncio.Semaphore(16)

    def connection_result(self, frame: McpConnectionResultFrame) -> None:
        from openctopus_server.services.device_connections import accept_result

        async def _run_result() -> None:
            async with self._connection_semaphore:
                try:
                    await accept_result(self._engine, self._registry, self._handle, frame)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    _LOGGER.exception(
                        "Failed to process mcp_connection_result for device %s",
                        self._handle.device_id,
                    )

        task = asyncio.create_task(_run_result())
        self._connection_tasks.add(task)
        task.add_done_callback(self._connection_tasks.discard)

    async def start(self, frame: RegisterMcpFrame) -> bool:
        if self._task is not None:
            if not self._task.done():
                self._latest = frame
                return True
            if not await self.poll():
                return False
        self._task = asyncio.create_task(self._run(frame))
        return True

    async def _run(self, frame: RegisterMcpFrame) -> bool:
        while True:
            ok = await _register_mcp(
                registry=self._registry,
                handle=self._handle,
                transport=self._transport,
                engine=self._engine,
                token=self._token,
                frame=frame,
            )
            if not ok:
                self._latest = None
                if self._stop_event is not None:
                    self._stop_event.set()
                return False
            next_frame = self._latest
            self._latest = None
            if next_frame is None:
                return True
            frame = next_frame

    async def poll(self) -> bool:
        if self._task is None or not self._task.done():
            return True
        registration_task = self._task
        self._task = None
        return await registration_task

    async def close(self) -> None:
        for pending in self._connection_tasks:
            pending.cancel()
        await asyncio.gather(*self._connection_tasks, return_exceptions=True)
        self._connection_tasks.clear()
        self._latest = None
        if self._task is None:
            return
        task = self._task
        self._task = None
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _route_frames(
    websocket: _WebSocketLike,
    registry: DeviceRegistry,
    handle: ConnectionHandle,
    transport: WebSocketTransport,
    *,
    engine: AsyncEngine,
    token: str,
    stop_event: asyncio.Event | None = None,
    runtime: Any | None = None,
) -> None:
    registrations = _McpRegistrationRunner(
        registry=registry,
        handle=handle,
        transport=transport,
        engine=engine,
        token=token,
        stop_event=stop_event,
    )
    try:
        await _route_frames_loop(
            websocket,
            registry,
            handle,
            transport,
            registrations=registrations,
            engine=engine,
            stop_event=stop_event,
            runtime=runtime,
        )
    finally:
        await registrations.close()


async def _route_frames_loop(
    websocket: _WebSocketLike,
    registry: DeviceRegistry,
    handle: ConnectionHandle,
    transport: WebSocketTransport,
    *,
    registrations: _McpRegistrationRunner,
    engine: AsyncEngine,
    stop_event: asyncio.Event | None,
    runtime: Any | None = None,
) -> None:
    stop_task = asyncio.create_task(stop_event.wait()) if stop_event is not None else None
    try:
        while True:
            if not await registrations.poll():
                if stop_event is not None:
                    stop_event.set()
                return
            try:
                message = await _receive_message_or_stop(websocket, stop_task)
                if message is None:
                    return
                if isinstance(message.get("bytes"), bytes):
                    raise _FrameError(
                        ErrorCode.PROTOCOL_MALFORMED_FRAME,
                        "Binary WebSocket frames are not supported",
                    )
                payload = message.get("text")
                if not isinstance(payload, str):
                    raise _FrameError(ErrorCode.PROTOCOL_MALFORMED_FRAME, "Expected a text frame")
                frame = _parse_frame(payload)
            except WebSocketDisconnect:
                return
            except _FrameError as exc:
                await transport.send_text_fast(_error_payload(exc.code, str(exc)), critical=True)
                await transport.close(1002, "protocol_error")
                return
            except _VersionMismatchError:
                await transport.send_text_fast(
                    _error_payload(
                        ErrorCode.PROTOCOL_VERSION_MISMATCH,
                        "Protocol version is unsupported",
                    ),
                    critical=True,
                )
                await transport.close(4409, _VERSION_REASON)
                return

            if isinstance(frame, PongFrame):
                if not await registry.mark_pong(handle, frame.id):
                    await transport.send_text_fast(
                        _error_payload(ErrorCode.PROTOCOL_MALFORMED_FRAME, "Unexpected pong ID"),
                        critical=True,
                    )
                    await transport.close(1002, "protocol_error")
                    return
            elif isinstance(frame, ConfigAppliedFrame):
                if not await registry.resolve_config_applied(handle, frame):
                    await transport.send_text_fast(
                        _error_payload(
                            ErrorCode.PROTOCOL_MALFORMED_FRAME,
                            "Unexpected config_applied",
                        ),
                        critical=True,
                    )
                    await transport.close(1002, "protocol_error")
                    return
            elif isinstance(frame, ConfigValidateResultFrame):
                await transport.send_text_fast(
                    _error_payload(
                        ErrorCode.PROTOCOL_MALFORMED_FRAME,
                        "Unsupported config_validate_result",
                    ),
                    critical=True,
                )
                await transport.close(1002, "protocol_error")
                return
            elif isinstance(frame, McpConnectionResultFrame):
                registrations.connection_result(frame)
            elif isinstance(frame, RegisterMcpFrame):
                if not await registry.can_register_mcp(handle):
                    if not await registry.is_registered(handle):
                        return
                    await transport.send_text_fast(
                        _error_payload(
                            ErrorCode.PROTOCOL_MALFORMED_FRAME,
                            "register_mcp requires an applied configuration",
                        ),
                        critical=True,
                    )
                    await transport.close(1002, "protocol_error")
                    return
                if not await registrations.start(frame):
                    await transport.send_text_fast(
                        _error_payload(
                            ErrorCode.PROTOCOL_MALFORMED_FRAME,
                            "MCP registration exchange is already in progress",
                        ),
                        critical=True,
                    )
                    await transport.close(1002, "protocol_error")
                    return
            elif isinstance(frame, ToolResultFrame):
                try:
                    resolved = await registry.resolve_tool_result(
                        handle,
                        frame,
                        encoded_bytes=len(payload.encode("utf-8")),
                    )
                except DeviceProtocolError:
                    await transport.send_text_fast(
                        _error_payload(
                            ErrorCode.PROTOCOL_MALFORMED_FRAME,
                            "Tool result exceeded its response credit",
                        ),
                        critical=True,
                    )
                    await transport.close(1002, "protocol_error")
                    return
                if not resolved:
                    if not await registry.is_current(handle):
                        return
                    await transport.send_text_fast(
                        _error_payload(ErrorCode.PROTOCOL_MALFORMED_FRAME, "Unknown tool result ID"),
                        critical=True,
                    )
                    await transport.close(1002, "protocol_error")
                    return
            elif isinstance(frame, ExecExitedFrame):
                try:
                    await _persist_exec_exited(
                        engine=engine,
                        handle=handle,
                        frame=frame,
                        runtime=runtime,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    _LOGGER.exception(
                        "Failed to process exec_exited for device %s", handle.device_id
                    )
            elif isinstance(frame, HelloFrame):
                await transport.send_text_fast(
                    _error_payload(
                        ErrorCode.PROTOCOL_MALFORMED_FRAME, "hello is only valid as first frame"
                    ),
                    critical=True,
                )
                await transport.close(1002, "protocol_error")
                return
            # A device-originated error is informational and does not affect routing.
    finally:
        if stop_task is not None and not stop_task.done():
            stop_task.cancel()
        if stop_task is not None:
            await asyncio.gather(stop_task, return_exceptions=True)


async def _register_mcp(
    *,
    registry: DeviceRegistry,
    handle: ConnectionHandle,
    transport: WebSocketTransport,
    engine: AsyncEngine,
    token: str,
    frame: RegisterMcpFrame,
    timeout_seconds: float = MCP_REGISTRATION_TIMEOUT_SECONDS,
) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    try:
        async with asyncio.timeout_at(deadline):
            device = await _find_device_by_token(engine, token)
            if device is None:
                await transport.close(4401, UNAUTHORIZED_CLOSE_REASON)
                return False
            configs = devices.parse_stored_mcp_servers(device.mcp_servers)
            catalog = devices.parse_stored_mcp_catalog(device.mcp_catalog)
            candidate = validate_mcp_registration(
                frame,
                authoritative_config_revision=device.config_revision,
                authoritative_configs=configs,
                authoritative_catalog=catalog,
            )
            return await registry.publish_mcp_registration(
                handle,
                candidate,
                timeout_seconds=max(
                    0.0,
                    deadline - asyncio.get_running_loop().time(),
                ),
            )
    except TimeoutError:
        await transport.close(1013, '{"code":"io_error"}')
        return False
    except McpRegistrationError as exc:
        if exc.code == ErrorCode.PROTOCOL_MALFORMED_FRAME.value:
            await transport.send_text(
                _error_payload(ErrorCode.PROTOCOL_MALFORMED_FRAME, exc.message)
            )
            await transport.close(1002, "protocol_error")
        else:
            await transport.close(1011, '{"code":"config_validation_failed"}')
        return False
    except Exception:
        await transport.close(1013, '{"code":"io_error"}')
        return False


async def _heartbeat(
    registry: DeviceRegistry,
    handle: ConnectionHandle,
    transport: WebSocketTransport,
    *,
    ping_interval_seconds: float = PING_INTERVAL_SECONDS,
    liveness_timeout_seconds: float = LIVENESS_TIMEOUT_SECONDS,
    stop_event: asyncio.Event | None = None,
) -> None:
    next_ping = time.monotonic() + ping_interval_seconds
    while True:
        last_pong = await registry.last_pong(handle)
        if last_pong is None:
            if stop_event is not None:
                stop_event.set()
            return
        deadline = last_pong + liveness_timeout_seconds
        await asyncio.sleep(max(0.0, min(next_ping, deadline) - time.monotonic()))

        last_pong = await registry.last_pong(handle)
        if last_pong is None:
            if stop_event is not None:
                stop_event.set()
            return
        now = time.monotonic()
        if now >= last_pong + liveness_timeout_seconds:
            await registry.unregister(handle)
            await transport.close(4408, "")
            if stop_event is not None:
                stop_event.set()
            return
        if now >= next_ping:
            ping = PingFrame(id=new_uuid7())
            try:
                sent = await registry.send_ping(handle, ping.id, ping.model_dump_json())
            except Exception:
                await registry.unregister(handle)
                try:
                    await transport.close(1011, "transport_error")
                except Exception:
                    pass
                if stop_event is not None:
                    stop_event.set()
                return
            if not sent:
                if stop_event is not None:
                    stop_event.set()
                return
            next_ping = now + ping_interval_seconds


async def _receive_message_or_stop(
    websocket: _WebSocketLike,
    stop_task: asyncio.Task[bool] | None,
) -> Mapping[str, Any] | None:
    if stop_task is None:
        return await _receive_message(websocket)
    if stop_task.done():
        return None
    receive_task = asyncio.create_task(_receive_message(websocket))
    try:
        done, _ = await asyncio.wait(
            {receive_task, stop_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if stop_task in done:
            return None
        return await receive_task
    finally:
        if not receive_task.done():
            receive_task.cancel()
        await asyncio.gather(receive_task, return_exceptions=True)


async def _receive_message(websocket: _WebSocketLike) -> Mapping[str, Any]:
    message = await websocket.receive()
    if message.get("type") == "websocket.disconnect":
        raise WebSocketDisconnect(code=int(message.get("code", 1000)))
    payload = message.get("text")
    if isinstance(payload, str) and len(payload.encode("utf-8")) > MAX_TEXT_FRAME_BYTES:
        raise _FrameError(ErrorCode.PROTOCOL_MALFORMED_FRAME, "Text frame exceeds the size limit")
    if isinstance(message.get("bytes"), bytes):
        raise _FrameError(
            ErrorCode.PROTOCOL_MALFORMED_FRAME,
            "Binary WebSocket frames are not supported",
        )
    return message


async def _receive_text(websocket: _WebSocketLike) -> str:
    message = await _receive_message(websocket)
    payload = message.get("text")
    if not isinstance(payload, str):
        raise _FrameError(ErrorCode.PROTOCOL_MALFORMED_FRAME, "Expected a text frame")
    return payload


def _parse_frame(
    payload: str,
) -> (
    HelloFrame
    | ConfigAppliedFrame
    | ConfigValidateResultFrame
    | McpConnectionResultFrame
    | RegisterMcpFrame
    | ToolResultFrame
    | ExecExitedFrame
    | PongFrame
    | ErrorFrame
):
    try:
        raw = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise _FrameError(ErrorCode.PROTOCOL_MALFORMED_FRAME, "Malformed JSON frame") from exc
    if not isinstance(raw, dict):
        raise _FrameError(ErrorCode.PROTOCOL_MALFORMED_FRAME, "Frame must be a JSON object")
    if raw.get("type") == "hello" and raw.get("version") != PROTOCOL_VERSION:
        raise _VersionMismatchError()
    try:
        return parse_client_frame(payload)
    except ValidationError as exc:
        if raw.get("type") not in {
            "hello",
            "config_applied",
            "config_validate_result",
            "mcp_connection_result",
            "register_mcp",
            "tool_result",
            "exec_exited",
            "pong",
            "error",
        }:
            raise _FrameError(ErrorCode.PROTOCOL_UNKNOWN_TYPE, "Unknown frame type") from exc
        raise _FrameError(ErrorCode.PROTOCOL_MALFORMED_FRAME, "Malformed protocol frame") from exc


class _VersionMismatchError(Exception):
    pass


async def _send_error(transport: WebSocketTransport, code: ErrorCode, message: str) -> None:
    await transport.send_text_fast(_error_payload(code, message), critical=True)


def _error_payload(code: ErrorCode, message: str) -> str:
    return ErrorFrame(code=code.value, message=message).model_dump_json()
