"""Facade composing Device connection lifecycle, config sync, MCP registration, and dispatch."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from uuid import UUID

from openctopus_server.devices.config_sync import DeviceConfigSync
from openctopus_server.devices.connection_store import (
    MCP_REGISTRATION_WAIT_SECONDS,
    UNAUTHORIZED_CLOSE_REASON,
    BridgeRoutePair,
    ConnectionHandle,
    ConnectionStore,
    DeviceBusyError,
    DeviceIssueGuard,
    DeviceLiveMetadata,
    DeviceMcpUnavailableError,
    DeviceOutcomeUnknownError,
    DeviceProtocolError,
    DeviceRouteSnapshot,
    DeviceSecretTransportError,
    DeviceTransport,
    DeviceUnavailableError,
    DeviceValidationError,
    _Connection,
    config_contains_secrets,
    snapshot_config_frame,
)
from openctopus_server.devices.mcp_catalog import EMPTY_CATALOG_DIGEST
from openctopus_server.devices.mcp_registrar import DeviceMcpRegistrar
from openctopus_server.devices.mcp_routes import FrozenMcpEntryRoute, McpRegistrationCandidate
from openctopus_server.devices.protocol import (
    ConfigAppliedFrame,
    DeviceConfigFrame,
    HelloAckFrame,
    PersistedMcpCatalog,
    ShellMetadata,
    ToolResultFrame,
)
from openctopus_server.devices.tool_dispatcher import DeviceToolDispatcher
from openctopus_server.devices.transfer import TransferManager
from openctopus_server.devices.transfer_admission import FairTransferAdmission
from openctopus_server.devices.transfer_types import TransferDisconnectedError


class DeviceRegistry:
    """In-memory Device WebSocket control-plane registry."""

    def __init__(
        self,
        *,
        pending_calls_max: int = 4096,
        pending_calls_max_per_user: int = 64,
        pending_bytes_max: int = 256 * 1024 * 1024,
        pending_bytes_max_per_user: int = 32 * 1024 * 1024,
        transfer_max_concurrency: int = 32,
        transfer_max_concurrency_per_user: int = 2,
        transfer_queue_timeout_seconds: float = 5.0,
        transfer_idle_timeout_seconds: float = 30.0,
        revocation_epoch_max_entries: int = 4096,
        revocation_epoch_ttl_seconds: float = 300.0,
    ) -> None:
        self._store = ConnectionStore(
            pending_calls_max=pending_calls_max,
            pending_calls_max_per_user=pending_calls_max_per_user,
            pending_bytes_max=pending_bytes_max,
            pending_bytes_max_per_user=pending_bytes_max_per_user,
            revocation_epoch_max_entries=revocation_epoch_max_entries,
            revocation_epoch_ttl_seconds=revocation_epoch_ttl_seconds,
        )
        self._config_sync = DeviceConfigSync(self._store)
        self._mcp_registrar = DeviceMcpRegistrar(self._store)
        self._dispatcher = DeviceToolDispatcher(self._store)
        self.transfers = TransferManager(
            self,
            admission=FairTransferAdmission(
                max_concurrency=transfer_max_concurrency,
                max_concurrency_per_user=transfer_max_concurrency_per_user,
                queue_timeout_seconds=transfer_queue_timeout_seconds,
            ),
            idle_timeout_seconds=transfer_idle_timeout_seconds,
        )
        self._store.transfers = self.transfers
        self._store.retire_hook = self._call_retire_hook

    @property
    def _lock(self) -> asyncio.Lock:
        return self._store.lock

    @property
    def _connections(self) -> dict[UUID, _Connection]:
        return self._store.connections

    @property
    def _revocation_epochs(self) -> object:
        return self._store.revocation_epochs

    @property
    def pending_count(self) -> int:
        return sum(len(connection.pending) for connection in self._store.connections.values())

    @property
    def online_count(self) -> int:
        return sum(1 for connection in self._store.connections.values() if connection.ready)

    async def _call_retire_hook(
        self,
        connection: _Connection,
        *,
        close_code: int | None = None,
        close_reason: str = "",
    ) -> None:
        await self._retire(connection, close_code=close_code, close_reason=close_reason)

    async def _retire(
        self,
        connection: _Connection,
        *,
        close_code: int | None = None,
        close_reason: str = "",
    ) -> None:
        await self._store.retire(connection, close_code=close_code, close_reason=close_reason)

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
        return await self._store.register(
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

    async def get_live_metadata(
        self,
        device_id: UUID,
        *,
        user_id: UUID,
    ) -> DeviceLiveMetadata | None:
        async with self._store.lock:
            connection = self._store.connections.get(device_id)
            if (
                self._store.closed
                or connection is None
                or not connection.ready
                or not self._store.allows_user(connection, user_id)
                or connection.operating_system is None
                or connection.default_shell is None
                or connection.available_shells is None
            ):
                return None
            return DeviceLiveMetadata(
                os=connection.operating_system,
                default_shell=connection.default_shell,
                available_shells=connection.available_shells,
            )

    async def activate(
        self,
        handle: ConnectionHandle,
        frame: HelloAckFrame,
        *,
        timeout_seconds: float = 10.0,
    ) -> bool:
        return await self._config_sync.activate(handle, frame, timeout_seconds=timeout_seconds)

    async def resolve_config_applied(
        self,
        handle: ConnectionHandle,
        frame: ConfigAppliedFrame,
    ) -> bool:
        return await self._config_sync.resolve_config_applied(handle, frame)

    async def registration_epoch(self, device_id: UUID) -> int:
        async with self._store.lock:
            return self._store.revocation_epoch_locked(device_id)

    async def unregister(self, handle: ConnectionHandle) -> bool:
        return await self._store.unregister(handle)

    async def revoke(self, device_id: UUID) -> bool:
        return await self._store.revoke(device_id)

    async def remove_device(self, device_id: UUID) -> bool:
        removed = await self.revoke(device_id)
        async with self._store.lock:
            self._store.generations.pop(device_id, None)
        return removed

    async def remove_devices(self, device_ids: tuple[UUID, ...]) -> None:
        for device_id in device_ids:
            await self.remove_device(device_id)

    async def is_online(self, device_id: UUID, *, user_id: UUID | None) -> bool:
        async with self._store.lock:
            connection = self._store.connections.get(device_id)
            return (
                not self._store.closed
                and connection is not None
                and connection.ready
                and self._store.allows_user(connection, user_id)
            )

    async def is_current(self, handle: ConnectionHandle) -> bool:
        async with self._store.lock:
            connection = self._store.connections.get(handle.device_id)
            return (
                not self._store.closed
                and connection is not None
                and connection.ready
                and connection.handle == handle
            )

    async def can_register_mcp(self, handle: ConnectionHandle) -> bool:
        return await self._mcp_registrar.can_register_mcp(handle)

    async def is_registered(self, handle: ConnectionHandle) -> bool:
        async with self._store.lock:
            connection = self._store.connections.get(handle.device_id)
            return (
                not self._store.closed
                and connection is not None
                and connection.handle == handle
            )

    @asynccontextmanager
    async def config_update_lock(
        self,
        *,
        user_id: UUID | None,
        device_name: str,
        device_id: UUID | None = None,
    ) -> AsyncIterator[None]:
        async with self._store.config_update_lock(
            user_id=user_id,
            device_name=device_name,
            device_id=device_id,
        ):
            yield

    async def get_handle(
        self,
        device_id: UUID,
        *,
        user_id: UUID,
        expected_device_name: str | None = None,
    ) -> ConnectionHandle | None:
        async with self._store.lock:
            connection = self._store.connections.get(device_id)
            if (
                self._store.closed
                or connection is None
                or not connection.ready
                or not self._store.allows_user(connection, user_id)
                or connection.config_update_in_flight is not None
                or (
                    expected_device_name is not None
                    and connection.device_name != expected_device_name
                )
            ):
                return None
            return connection.handle

    async def get_route_snapshot(
        self,
        device_id: UUID,
        *,
        user_id: UUID,
        expected_device_name: str,
    ) -> DeviceRouteSnapshot | None:
        async with self._store.lock:
            connection = self._store.connections.get(device_id)
            if (
                self._store.closed
                or connection is None
                or not connection.ready
                or not self._store.allows_user(connection, user_id)
                or connection.device_name != expected_device_name
                or connection.config_update_in_flight is not None
            ):
                return None
            return DeviceRouteSnapshot(
                connection.handle,
                connection.config_epoch,
                connection.device_name,
                connection.user_id,
            )

    async def get_bridge_route_pair(
        self,
        *,
        user_id: UUID,
        source_user_id: UUID | None = None,
        destination_user_id: UUID | None = None,
        source_device_id: UUID,
        source_device_name: str,
        destination_device_id: UUID,
        destination_device_name: str,
    ) -> BridgeRoutePair | None:
        if source_device_id == destination_device_id:
            return None
        resolved_src_user = source_user_id or user_id
        resolved_dst_user = destination_user_id or user_id
        async with self._store.lock:
            source = self._store.connections.get(source_device_id)
            destination = self._store.connections.get(destination_device_id)
            if (
                self._store.closed
                or not self._bridge_connection_matches_locked(
                    source,
                    user_id=resolved_src_user,
                    device_name=source_device_name,
                )
                or not self._bridge_connection_matches_locked(
                    destination,
                    user_id=resolved_dst_user,
                    device_name=destination_device_name,
                )
            ):
                return None
            assert source is not None
            assert destination is not None
            return BridgeRoutePair(
                source=DeviceRouteSnapshot(
                    source.handle,
                    source.config_epoch,
                    source.device_name,
                    source.user_id,
                ),
                destination=DeviceRouteSnapshot(
                    destination.handle,
                    destination.config_epoch,
                    destination.device_name,
                    destination.user_id,
                ),
            )

    async def bridge_routes_current(
        self,
        source_route: DeviceRouteSnapshot,
        destination_route: DeviceRouteSnapshot,
        *,
        user_id: UUID,
        source_user_id: UUID | None = None,
        destination_user_id: UUID | None = None,
    ) -> bool:
        if source_route.handle.device_id == destination_route.handle.device_id:
            return False
        resolved_src_user = source_user_id or user_id
        resolved_dst_user = destination_user_id or user_id
        async with self._store.lock:
            source = self._store.connections.get(source_route.handle.device_id)
            destination = self._store.connections.get(destination_route.handle.device_id)
            return (
                not self._store.closed
                and self._bridge_connection_matches_locked(
                    source,
                    user_id=resolved_src_user,
                    device_name=source_route.device_name,
                )
                and self._bridge_connection_matches_locked(
                    destination,
                    user_id=resolved_dst_user,
                    device_name=destination_route.device_name,
                )
                and source is not None
                and destination is not None
                and source.handle == source_route.handle
                and destination.handle == destination_route.handle
                and source.config_epoch == source_route.config_epoch
                and destination.config_epoch == destination_route.config_epoch
            )

    @staticmethod
    def _bridge_connection_matches_locked(
        connection: _Connection | None,
        *,
        user_id: UUID,
        device_name: str,
    ) -> bool:
        return (
            connection is not None
            and connection.ready
            and ConnectionStore.allows_user(connection, user_id)
            and connection.device_name == device_name
            and connection.config_update_in_flight is None
        )

    async def handle_transfer_frame(self, handle: ConnectionHandle, frame: object) -> bool:
        async with self._store.lock:
            connection = self._store.connections.get(handle.device_id)
            if (
                connection is None
                or connection.handle != handle
                or not connection.ready
                or self._store.closed
            ):
                return False
        try:
            await self.transfers.handle_frame(handle, frame)
        except TransferDisconnectedError:
            return False
        async with self._store.lock:
            current = self._store.connections.get(handle.device_id)
            return (
                not self._store.closed
                and current is connection
                and current.ready
                and current.handle == handle
            )

    async def handle_transfer_binary(self, handle: ConnectionHandle, payload: bytes) -> bool:
        async with self._store.lock:
            connection = self._store.connections.get(handle.device_id)
            if (
                connection is None
                or connection.handle != handle
                or not connection.ready
                or self._store.closed
            ):
                return False
        try:
            await self.transfers.handle_binary(handle, payload)
        except TransferDisconnectedError:
            return False
        async with self._store.lock:
            current = self._store.connections.get(handle.device_id)
            return (
                not self._store.closed
                and current is connection
                and current.ready
                and current.handle == handle
            )

    async def publish_mcp_registration(
        self,
        handle: ConnectionHandle,
        candidate: McpRegistrationCandidate,
        *,
        timeout_seconds: float = 10.0,
    ) -> bool:
        return await self._mcp_registrar.publish_mcp_registration(
            handle, candidate, timeout_seconds=timeout_seconds
        )

    async def dispatch_mcp_tool(
        self,
        *,
        route: FrozenMcpEntryRoute,
        user_id: UUID,
        name: str,
        args: dict[str, object],
        max_result_bytes: int,
        timeout_seconds: float,
        chat_session_id: UUID | None = None,
        on_issued: Callable[[], None] | None = None,
        issue_guard: DeviceIssueGuard | None = None,
    ) -> ToolResultFrame:
        return await self._dispatcher.dispatch_mcp_tool(
            route=route,
            user_id=user_id,
            name=name,
            args=args,
            max_result_bytes=max_result_bytes,
            timeout_seconds=timeout_seconds,
            chat_session_id=chat_session_id,
            on_issued=on_issued,
            issue_guard=issue_guard,
        )

    async def dispatch_tool(
        self,
        *,
        device_id: UUID,
        user_id: UUID,
        name: str,
        args: dict[str, object],
        max_result_bytes: int,
        timeout_seconds: float,
        expected_device_name: str | None = None,
        chat_session_id: UUID | None = None,
        on_issued: Callable[[], None] | None = None,
    ) -> ToolResultFrame:
        return await self._dispatcher.dispatch_tool(
            device_id=device_id,
            user_id=user_id,
            name=name,
            args=args,
            max_result_bytes=max_result_bytes,
            timeout_seconds=timeout_seconds,
            expected_device_name=expected_device_name,
            chat_session_id=chat_session_id,
            on_issued=on_issued,
        )

    async def dispatch_tool_on_snapshot(
        self,
        *,
        route: DeviceRouteSnapshot,
        user_id: UUID,
        expected_device_name: str,
        name: str,
        args: dict[str, object],
        max_result_bytes: int,
        timeout_seconds: float,
        chat_session_id: UUID | None = None,
        on_issued: Callable[[], None] | None = None,
    ) -> ToolResultFrame:
        return await self._dispatcher.dispatch_tool_on_snapshot(
            route=route,
            user_id=user_id,
            expected_device_name=expected_device_name,
            name=name,
            args=args,
            max_result_bytes=max_result_bytes,
            timeout_seconds=timeout_seconds,
            chat_session_id=chat_session_id,
            on_issued=on_issued,
        )

    async def resolve_tool_result(
        self,
        handle: ConnectionHandle,
        result: ToolResultFrame,
        *,
        encoded_bytes: int | None = None,
    ) -> bool:
        return await self._dispatcher.resolve_tool_result(
            handle, result, encoded_bytes=encoded_bytes
        )

    async def send_text(
        self,
        handle: ConnectionHandle,
        payload: str,
        *,
        critical: bool = False,
        expected_device_name: str | None = None,
        expected_config_epoch: int | None = None,
        expected_mcp_epoch: int | None = None,
        issued_call_id: UUID | None = None,
        on_issued: Callable[[], None] | None = None,
        issue_guard: DeviceIssueGuard | None = None,
    ) -> bool:
        return await self._dispatcher.send_text(
            handle,
            payload,
            critical=critical,
            expected_device_name=expected_device_name,
            expected_config_epoch=expected_config_epoch,
            expected_mcp_epoch=expected_mcp_epoch,
            issued_call_id=issued_call_id,
            on_issued=on_issued,
            issue_guard=issue_guard,
        )

    async def send_binary(
        self,
        handle: ConnectionHandle,
        payload: bytes,
        *,
        expected_device_name: str | None = None,
        expected_config_epoch: int | None = None,
    ) -> bool:
        return await self._dispatcher.send_binary(
            handle,
            payload,
            expected_device_name=expected_device_name,
            expected_config_epoch=expected_config_epoch,
        )

    async def send_ping(self, handle: ConnectionHandle, ping_id: UUID, payload: str) -> bool:
        return await self._dispatcher.send_ping(handle, ping_id, payload)

    async def push_config(
        self,
        *,
        device_id: UUID,
        user_id: UUID | None,
        device_name: str,
        config: DeviceConfigFrame,
        config_revision: int = 1,
        mcp_catalog: PersistedMcpCatalog | None = None,
        frame_id: UUID | None = None,
        expected_handle: ConnectionHandle | None = None,
        timeout_seconds: float = 10.0,
        handoff_future: asyncio.Future[bool] | None = None,
    ) -> bool:
        return await self._config_sync.push_config(
            device_id=device_id,
            user_id=user_id,
            device_name=device_name,
            config=config,
            config_revision=config_revision,
            mcp_catalog=mcp_catalog,
            frame_id=frame_id,
            expected_handle=expected_handle,
            timeout_seconds=timeout_seconds,
            handoff_future=handoff_future,
        )

    async def begin_config_update(
        self,
        *,
        device_id: UUID,
        user_id: UUID | None,
        expected_handle: ConnectionHandle | None = None,
    ) -> bool:
        return await self._config_sync.begin_config_update(
            device_id=device_id,
            user_id=user_id,
            expected_handle=expected_handle,
        )

    async def abort_config_update(self, *, device_id: UUID, user_id: UUID | None) -> None:
        await self._config_sync.abort_config_update(device_id=device_id, user_id=user_id)

    async def retire_config_update(self, *, device_id: UUID, user_id: UUID | None) -> None:
        await self._config_sync.retire_config_update(device_id=device_id, user_id=user_id)

    async def mark_pong(
        self,
        handle: ConnectionHandle,
        pong_id: UUID,
        *,
        at: float | None = None,
    ) -> bool:
        return await self._dispatcher.mark_pong(handle, pong_id, at=at)

    async def last_pong(self, handle: ConnectionHandle) -> float | None:
        return await self._dispatcher.last_pong(handle)

    async def close(self) -> None:
        await self._store.close()


__all__ = [
    "MCP_REGISTRATION_WAIT_SECONDS",
    "UNAUTHORIZED_CLOSE_REASON",
    "BridgeRoutePair",
    "ConnectionHandle",
    "DeviceBusyError",
    "DeviceIssueGuard",
    "DeviceLiveMetadata",
    "DeviceMcpUnavailableError",
    "DeviceOutcomeUnknownError",
    "DeviceProtocolError",
    "DeviceRegistry",
    "DeviceRouteSnapshot",
    "DeviceSecretTransportError",
    "DeviceTransport",
    "DeviceUnavailableError",
    "DeviceValidationError",
    "config_contains_secrets",
    "snapshot_config_frame",
]
