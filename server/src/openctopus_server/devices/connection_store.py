"""Per-device connection storage, lifecycle fences, and shared control-plane helpers."""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID

from openctopus_server.async_utils import await_future_cancellation_safe
from openctopus_server.devices.mcp_catalog import EMPTY_CATALOG_DIGEST
from openctopus_server.devices.mcp_models import McpConnectionOptions
from openctopus_server.devices.mcp_routes import AcceptedMcpBinding
from openctopus_server.devices.protocol import (
    ConfigAppliedFrame,
    DeviceConfigFrame,
    McpValidationFailure,
    ShellMetadata,
    ToolResultFrame,
)

if TYPE_CHECKING:
    from openctopus_server.devices.transfer import TransferManager
    from openctopus_server.services.devices import DeviceSnapshot


class DeviceUnavailableError(RuntimeError):
    pass


class DeviceOutcomeUnknownError(RuntimeError):
    """A call may have reached the device, but its result is not known."""


class DeviceBusyError(RuntimeError):
    pass


class DeviceProtocolError(RuntimeError):
    pass


class DeviceValidationError(RuntimeError):
    def __init__(self, failures: tuple[McpValidationFailure, ...]) -> None:
        super().__init__("Device MCP validation failed")
        self.failures = failures


class DeviceSecretTransportError(RuntimeError):
    pass


class DeviceMcpUnavailableError(RuntimeError):
    pass


type DeviceIssueGuard = Callable[[], AbstractAsyncContextManager[bool]]


UNAUTHORIZED_CLOSE_REASON = '{"code":"unauthorized"}'
MCP_REGISTRATION_WAIT_SECONDS = 9.0


class DeviceTransport(Protocol):
    async def send_text(self, payload: str) -> None: ...

    async def send_binary(self, payload: bytes) -> None: ...

    async def close(self, code: int, reason: str) -> None: ...


async def send_transport_text(
    transport: DeviceTransport,
    payload: str,
    *,
    critical: bool = False,
) -> None:
    """Send text via WebSocketTransport fast lane without re-parsing JSON."""
    send_fast = getattr(transport, "send_text_fast", None)
    if send_fast is not None:
        await send_fast(payload, critical=critical)
    else:
        await transport.send_text(payload)


def config_contains_secrets(config: DeviceConfigFrame) -> bool:
    if any(
        option.client_secret
        or getattr(option.config, "env", {})
        or getattr(option.config, "headers", {})
        for option in config.mcp_connections
    ):
        return True
    for server in config.mcp_servers:
        payload = server.storage_dict()
        values = payload.get("env", payload.get("headers", {}))
        if isinstance(values, dict) and any(bool(value) for value in values.values()):
            return True
    return False


def snapshot_config_frame(snapshot: DeviceSnapshot) -> DeviceConfigFrame:
    from openctopus_server.services import devices

    return DeviceConfigFrame(
        workspace_path=snapshot.workspace_path,
        restrict_to_workspace=snapshot.restrict_to_workspace,
        ssrf_denylist=snapshot.ssrf_denylist,
        shell_timeout_max=snapshot.shell_timeout_max,
        env_allowlist=snapshot.env_allowlist,
        mcp_servers=list(devices.parse_stored_mcp_servers(snapshot.mcp_servers)),
        mcp_connections=[
            McpConnectionOptions.model_validate(option, strict=False)
            for option in snapshot.mcp_connection_options
        ],
    )


def consume_future_exception(future: asyncio.Future[Any]) -> None:
    if not future.cancelled():
        future.exception()


@dataclass(frozen=True, slots=True)
class ConnectionHandle:
    device_id: UUID
    generation: int


@dataclass(frozen=True, slots=True)
class DeviceRouteSnapshot:
    handle: ConnectionHandle
    config_epoch: int
    device_name: str = ""
    owner_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class BridgeRoutePair:
    source: DeviceRouteSnapshot
    destination: DeviceRouteSnapshot


@dataclass(frozen=True, slots=True)
class DeviceLiveMetadata:
    os: str
    default_shell: str
    available_shells: tuple[str, ...]


@dataclass(slots=True)
class _PendingCall:
    future: asyncio.Future[ToolResultFrame]
    caller_user_id: UUID
    byte_weight: int
    max_result_bytes: int
    issued: bool = False


@dataclass(slots=True)
class _PendingConfigApply:
    id: UUID
    config_revision: int
    future: asyncio.Future[ConfigAppliedFrame]
    issued: bool = False
    ack_issuing: bool = False
    ack_done: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass(slots=True)
class _Connection:
    handle: ConnectionHandle
    user_id: UUID | None
    device_name: str
    transport: DeviceTransport
    operating_system: str | None = None
    default_shell: str | None = None
    available_shells: tuple[str, ...] | None = None
    last_pong: float = field(default_factory=time.monotonic)
    expected_pong: UUID | None = None
    ready: bool = True
    config_revision: int = 1
    catalog_digest: str = EMPTY_CATALOG_DIGEST
    config_epoch: int = 0
    mcp_epoch: int = 0
    config_update_in_flight: str | None = None
    config_update_done: asyncio.Event | None = None
    config_apply: _PendingConfigApply | None = None
    secret_transport_safe: bool = False
    pending: dict[UUID, _PendingCall] = field(default_factory=dict)
    call_tombstones: OrderedDict[UUID, int] = field(default_factory=OrderedDict)
    mcp_registration_in_flight: UUID | None = None
    mcp_registration_done: asyncio.Event | None = None
    mcp_registration_deadline: float | None = None
    accepted_mcp_bindings: dict[str, AcceptedMcpBinding] = field(default_factory=dict)


@dataclass(slots=True)
class _PublicationFence:
    user_id: UUID | None
    handle: ConnectionHandle
    released: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass(slots=True)
class _PendingUsage:
    calls: int = 0
    bytes: int = 0


@dataclass(slots=True)
class _KeyedLockEntry:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


class ConnectionStore:
    """Shared state and per-device lifecycle locking for DeviceRegistry modules."""

    def __init__(
        self,
        *,
        pending_calls_max: int = 4096,
        pending_calls_max_per_user: int = 64,
        pending_bytes_max: int = 256 * 1024 * 1024,
        pending_bytes_max_per_user: int = 32 * 1024 * 1024,
        revocation_epoch_max_entries: int = 4096,
        revocation_epoch_ttl_seconds: float = 300.0,
    ) -> None:
        if revocation_epoch_max_entries < 1:
            raise ValueError("revocation epoch cache size must be positive")
        if revocation_epoch_ttl_seconds <= 0:
            raise ValueError("revocation epoch TTL must be positive")
        self.lock = asyncio.Lock()
        self.closed = False
        self.connections: dict[UUID, _Connection] = {}
        self.generations: dict[UUID, int] = {}
        self.pending_calls_max = pending_calls_max
        self.pending_calls_max_per_user = pending_calls_max_per_user
        self.pending_bytes_max = pending_bytes_max
        self.pending_bytes_max_per_user = pending_bytes_max_per_user
        self.pending_calls = 0
        self.pending_bytes = 0
        self.pending_by_user: dict[UUID, _PendingUsage] = {}
        self.revocation_epoch_max_entries = revocation_epoch_max_entries
        self.revocation_epoch_ttl_seconds = revocation_epoch_ttl_seconds
        self.revocation_epochs: OrderedDict[UUID, tuple[int, float]] = OrderedDict()
        self.device_lifecycle_locks: dict[UUID, _KeyedLockEntry] = {}
        self.config_locks: dict[UUID, _KeyedLockEntry] = {}
        self.publication_fences: dict[UUID, _PublicationFence] = {}
        self.cleanup_tasks: set[asyncio.Task[Any]] = set()
        self.retirement_tasks: dict[UUID, set[asyncio.Task[None]]] = {}
        self.transfers: TransferManager | None = None
        self.retire_hook: Callable[..., Coroutine[Any, Any, None]] | None = None

    @staticmethod
    def allows_user(connection: _Connection | None, user_id: UUID | None) -> bool:
        if connection is None:
            return False
        if connection.user_id is None:
            return True
        return user_id is not None and connection.user_id == user_id

    @asynccontextmanager
    async def device_lifecycle_lock(self, device_id: UUID) -> AsyncIterator[None]:
        """Per-device lifecycle lock so slow operations on one device never block others."""
        async with self.lock:
            entry = self.device_lifecycle_locks.get(device_id)
            if entry is None:
                entry = _KeyedLockEntry()
                self.device_lifecycle_locks[device_id] = entry
            entry.users += 1
        try:
            await entry.lock.acquire()
            try:
                yield
            finally:
                entry.lock.release()
        finally:
            async with self.lock:
                entry.users -= 1
                if entry.users == 0 and not entry.lock.locked():
                    self.device_lifecycle_locks.pop(device_id, None)

    @asynccontextmanager
    async def publication_open(self, device_id: UUID) -> AsyncIterator[None]:
        """Serialize handle publication for one device after any short durable transition."""
        while True:
            async with self.device_lifecycle_lock(device_id):
                async with self.lock:
                    fence = self.publication_fences.get(device_id)
                if fence is None:
                    yield
                    return
            await fence.released.wait()

    @asynccontextmanager
    async def config_update_lock(
        self,
        *,
        user_id: UUID | None,
        device_name: str,
        device_id: UUID | None = None,
    ) -> AsyncIterator[None]:
        """Serialize one Device's commit/push cycle across renames."""
        del device_name
        key = device_id or user_id
        if key is None:
            raise ValueError("config_update_lock requires device_id or user_id")
        async with self.lock:
            entry = self.config_locks.get(key)
            if entry is None:
                entry = _KeyedLockEntry()
                self.config_locks[key] = entry
            entry.users += 1
        try:
            await entry.lock.acquire()
            try:
                yield
            finally:
                entry.lock.release()
        finally:
            async with self.lock:
                entry.users -= 1
                if entry.users == 0 and not entry.lock.locked():
                    self.config_locks.pop(key, None)

    def spawn_cleanup(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        """Track a background or cancellation-path cleanup task so close() awaits it."""
        task: asyncio.Task[Any] = asyncio.create_task(coro)
        self.cleanup_tasks.add(task)

        def _consume(completed: asyncio.Task[Any]) -> None:
            self.cleanup_tasks.discard(completed)
            if not completed.cancelled():
                completed.exception()

        task.add_done_callback(_consume)
        return task

    def track_retirement(
        self,
        device_id: UUID,
        retirement: Coroutine[Any, Any, None],
    ) -> asyncio.Task[None]:
        task = asyncio.create_task(retirement)
        tasks = self.retirement_tasks.setdefault(device_id, set())
        tasks.add(task)

        def _completed(completed: asyncio.Task[None]) -> None:
            current = self.retirement_tasks.get(device_id)
            if current is None:
                return
            current.discard(completed)
            if not current:
                self.retirement_tasks.pop(device_id, None)

        task.add_done_callback(_completed)
        return task

    async def wait_for_retirements(self, device_id: UUID) -> None:
        while tasks := tuple(self.retirement_tasks.get(device_id, ())):
            waiter = asyncio.ensure_future(asyncio.gather(*tasks))
            await await_future_cancellation_safe(waiter)

    async def wait_for_all_retirements(self) -> None:
        while tasks := tuple(
            task
            for device_tasks in self.retirement_tasks.values()
            for task in device_tasks
            if not task.done()
        ):
            await asyncio.gather(*tasks, return_exceptions=True)

    async def call_retire(
        self,
        connection: _Connection,
        *,
        close_code: int | None = None,
        close_reason: str = "",
    ) -> None:
        if self.retire_hook is not None:
            await self.retire_hook(
                connection,
                close_code=close_code,
                close_reason=close_reason,
            )
            return
        await self.retire(connection, close_code=close_code, close_reason=close_reason)

    async def retire(
        self,
        connection: _Connection,
        *,
        close_code: int | None = None,
        close_reason: str = "",
    ) -> None:
        if self.transfers is not None:
            await self.transfers.disconnect(connection.handle)
        async with self.lock:
            connection.config_update_in_flight = None
            self.finish_config_update_locked(connection)
            self.finish_all_mcp_registration_locked(connection)
            config_apply = connection.config_apply
            connection.config_apply = None
            pending = list(connection.pending.values())
            connection.pending.clear()
            connection.call_tombstones.clear()
            connection.accepted_mcp_bindings.clear()
            for call in pending:
                self.release_pending_locked(call.caller_user_id, call.byte_weight)
        for call in pending:
            if not call.future.done():
                error: Exception
                if call.issued:
                    error = DeviceOutcomeUnknownError("Device call outcome is unknown")
                else:
                    error = DeviceUnavailableError("Device disconnected")
                call.future.set_exception(error)
        if config_apply is not None:
            config_apply.ack_done.set()
            if not config_apply.future.done():
                config_apply.future.set_exception(DeviceUnavailableError("Device disconnected"))
        if close_code is not None:
            try:
                await connection.transport.close(close_code, close_reason)
            except Exception:
                pass

    def release_publication_fence_locked(
        self,
        device_id: UUID,
        *,
        user_id: UUID | None,
        expected_handle: ConnectionHandle | None = None,
    ) -> None:
        fence = self.publication_fences.get(device_id)
        if (
            fence is None
            or fence.user_id != user_id
            or (expected_handle is not None and fence.handle != expected_handle)
        ):
            return
        self.publication_fences.pop(device_id, None)
        fence.released.set()

    @staticmethod
    def finish_config_update_locked(connection: _Connection) -> None:
        done = connection.config_update_done
        connection.config_update_done = None
        if done is not None:
            done.set()

    @staticmethod
    def finish_mcp_registration_locked(connection: _Connection, frame_id: UUID) -> None:
        if connection.mcp_registration_in_flight != frame_id:
            return
        done = connection.mcp_registration_done
        connection.mcp_registration_in_flight = None
        connection.mcp_registration_done = None
        connection.mcp_registration_deadline = None
        if done is not None:
            done.set()

    @staticmethod
    def finish_all_mcp_registration_locked(connection: _Connection) -> None:
        done = connection.mcp_registration_done
        connection.mcp_registration_in_flight = None
        connection.mcp_registration_done = None
        connection.mcp_registration_deadline = None
        if done is not None:
            done.set()

    def can_send_locked(
        self,
        connection: _Connection,
        handle: ConnectionHandle,
        *,
        expected_device_name: str | None,
        expected_config_epoch: int | None,
        expected_mcp_epoch: int | None,
    ) -> bool:
        current = self.connections.get(handle.device_id)
        return not (
            self.closed
            or current is not connection
            or not current.ready
            or current.handle != handle
            or (expected_config_epoch is not None and current.config_epoch != expected_config_epoch)
            or (expected_mcp_epoch is not None and current.mcp_epoch != expected_mcp_epoch)
            or (
                expected_device_name is not None
                and (
                    current.device_name != expected_device_name
                    or current.config_update_in_flight is not None
                )
            )
        )

    def reserve_pending_locked(self, user_id: UUID, byte_weight: int) -> None:
        usage = self.pending_by_user.get(user_id)
        user_calls = usage.calls if usage is not None else 0
        user_bytes = usage.bytes if usage is not None else 0
        if (
            self.pending_calls >= self.pending_calls_max
            or user_calls >= self.pending_calls_max_per_user
            or self.pending_bytes + byte_weight > self.pending_bytes_max
            or user_bytes + byte_weight > self.pending_bytes_max_per_user
        ):
            raise DeviceBusyError("Device pending-call capacity is exhausted")
        if usage is None:
            usage = _PendingUsage()
            self.pending_by_user[user_id] = usage
        self.pending_calls += 1
        self.pending_bytes += byte_weight
        usage.calls += 1
        usage.bytes += byte_weight

    def release_pending_locked(self, user_id: UUID, byte_weight: int) -> None:
        usage = self.pending_by_user[user_id]
        self.pending_calls -= 1
        self.pending_bytes -= byte_weight
        usage.calls -= 1
        usage.bytes -= byte_weight
        if usage.calls == 0:
            self.pending_by_user.pop(user_id)

    def revocation_epoch_locked(self, device_id: UUID) -> int:
        now = time.monotonic()
        for cached_device, (_, expires_at) in tuple(self.revocation_epochs.items()):
            if expires_at <= now:
                self.revocation_epochs.pop(cached_device, None)
        entry = self.revocation_epochs.get(device_id)
        if entry is None:
            return 0
        self.revocation_epochs.move_to_end(device_id)
        return entry[0]

    def bump_revocation_epoch_locked(self, device_id: UUID) -> int:
        current = self.revocation_epoch_locked(device_id)
        epoch = current + 1
        self.revocation_epochs[device_id] = (
            epoch,
            time.monotonic() + self.revocation_epoch_ttl_seconds,
        )
        self.revocation_epochs.move_to_end(device_id)
        while len(self.revocation_epochs) > self.revocation_epoch_max_entries:
            self.revocation_epochs.popitem(last=False)
        return epoch

    async def publish_registration(
        self,
        *,
        device_id: UUID,
        user_id: UUID | None,
        device_name: str,
        transport: DeviceTransport,
        expected_revocation_epoch: int | None,
        ready: bool,
        operating_system: str | None,
        shells: ShellMetadata | None,
        secret_transport_safe: bool,
        config_revision: int,
        catalog_digest: str,
    ) -> tuple[ConnectionHandle, _Connection | None] | None:
        async with self.lock:
            if self.closed or (
                expected_revocation_epoch is not None
                and self.revocation_epoch_locked(device_id) != expected_revocation_epoch
            ):
                return None
            generation = self.generations.get(device_id, 0) + 1
            self.generations[device_id] = generation
            handle = ConnectionHandle(device_id=device_id, generation=generation)
            replacement = _Connection(
                handle=handle,
                user_id=user_id,
                device_name=device_name,
                transport=transport,
                operating_system=operating_system,
                default_shell=shells.default if shells is not None else None,
                available_shells=tuple(shells.available) if shells is not None else None,
                ready=ready,
                config_revision=config_revision,
                catalog_digest=catalog_digest,
                secret_transport_safe=secret_transport_safe,
            )
            previous = self.connections.get(device_id)
            self.connections[device_id] = replacement
            if not ready:
                self.publication_fences[device_id] = _PublicationFence(
                    user_id=user_id,
                    handle=handle,
                )
            if previous is not None and self.transfers is not None:
                self.transfers.fence_handle(previous.handle)
            return handle, previous

    async def register(
        self,
        *,
        device_id: UUID,
        user_id: UUID | None,
        device_name: str,
        transport: DeviceTransport,
        expected_revocation_epoch: int | None = None,
        ready: bool = True,
        operating_system: str | None = None,
        shells: ShellMetadata | None = None,
        secret_transport_safe: bool = False,
        config_revision: int = 1,
        catalog_digest: str = EMPTY_CATALOG_DIGEST,
    ) -> ConnectionHandle | None:
        async with self.publication_open(device_id):
            result = await self.publish_registration(
                device_id=device_id,
                user_id=user_id,
                device_name=device_name,
                transport=transport,
                expected_revocation_epoch=expected_revocation_epoch,
                ready=ready,
                operating_system=operating_system,
                shells=shells,
                secret_transport_safe=secret_transport_safe,
                config_revision=config_revision,
                catalog_digest=catalog_digest,
            )
            if result is None:
                return None
            handle, previous = result
        if previous is not None:
            retirement = self.track_retirement(
                previous.handle.device_id,
                self.call_retire(
                    previous,
                    close_code=4000,
                    close_reason="connection_replaced",
                ),
            )
            try:
                await await_future_cancellation_safe(retirement)
            except BaseException:
                cleanup = self.spawn_cleanup(self.discard_registration(handle))
                try:
                    await await_future_cancellation_safe(cleanup)
                except asyncio.CancelledError:
                    pass
                raise
        return handle

    async def discard_registration(self, handle: ConnectionHandle) -> None:
        connection: _Connection | None = None
        async with self.device_lifecycle_lock(handle.device_id):
            async with self.lock:
                current = self.connections.get(handle.device_id)
                if current is not None and current.handle == handle:
                    connection = self.connections.pop(handle.device_id)
                    self.release_publication_fence_locked(
                        handle.device_id,
                        user_id=current.user_id,
                        expected_handle=handle,
                    )
        if connection is not None:
            retirement = self.track_retirement(
                handle.device_id,
                self.call_retire(
                    connection,
                    close_code=1001,
                    close_reason="registration_cancelled",
                ),
            )
            await await_future_cancellation_safe(retirement)

    async def unregister(self, handle: ConnectionHandle) -> bool:
        async with self.lock:
            current = self.connections.get(handle.device_id)
            if current is not None and current.handle == handle and not current.ready:
                self.release_publication_fence_locked(
                    handle.device_id,
                    user_id=current.user_id,
                    expected_handle=handle,
                )
        async with self.publication_open(handle.device_id):
            async with self.lock:
                connection = self.connections.get(handle.device_id)
                if connection is None or connection.handle != handle:
                    return False
                self.connections.pop(handle.device_id)
        retirement = self.track_retirement(
            handle.device_id,
            self.call_retire(connection),
        )
        await await_future_cancellation_safe(retirement)
        return True

    def schedule_unregister(self, handle: ConnectionHandle) -> None:
        self.spawn_cleanup(self.unregister(handle))

    async def revoke(self, device_id: UUID) -> bool:
        async with self.publication_open(device_id):
            async with self.lock:
                connection = self.connections.pop(device_id, None)
                self.bump_revocation_epoch_locked(device_id)
                removed = connection is not None
        if connection is not None:
            retirement = self.track_retirement(
                device_id,
                self.call_retire(
                    connection,
                    close_code=4401,
                    close_reason=UNAUTHORIZED_CLOSE_REASON,
                ),
            )
            await await_future_cancellation_safe(retirement)
        await self.wait_for_retirements(device_id)
        return removed

    async def retire_ambiguous_config(
        self,
        connection: _Connection,
        handle: ConnectionHandle,
    ) -> None:
        removed = False
        async with self.lock:
            connection.config_update_in_flight = None
            self.finish_config_update_locked(connection)
            self.finish_all_mcp_registration_locked(connection)
            self.release_publication_fence_locked(
                handle.device_id,
                user_id=connection.user_id,
                expected_handle=handle,
            )
            if self.connections.get(handle.device_id) is connection:
                self.connections.pop(handle.device_id)
                removed = True
        if removed:
            retirement = self.track_retirement(
                handle.device_id,
                self.call_retire(
                    connection,
                    close_code=1011,
                    close_reason="config_update_failed",
                ),
            )
            await await_future_cancellation_safe(retirement)

    async def close(self) -> None:
        async with self.lock:
            if self.closed:
                return
            self.closed = True
            publication_fences = tuple(self.publication_fences.values())
            self.publication_fences.clear()
            for fence in publication_fences:
                fence.released.set()
            connections = list(self.connections.values())
            self.connections.clear()
        if self.transfers is not None:
            await self.transfers.close()
        await asyncio.gather(
            *(
                self.call_retire(
                    connection, close_code=1001, close_reason="server_shutdown"
                )
                for connection in connections
            ),
            return_exceptions=True,
        )
        cleanup_tasks = tuple(self.cleanup_tasks)
        if cleanup_tasks:
            await asyncio.gather(*cleanup_tasks, return_exceptions=True)
        await self.wait_for_all_retirements()
