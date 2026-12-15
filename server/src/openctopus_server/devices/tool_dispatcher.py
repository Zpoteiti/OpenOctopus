"""Device tool dispatch, heartbeat liveness, and bounded transport sends."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from uuid import UUID

from openctopus_server.devices.connection_store import (
    ConnectionHandle,
    ConnectionStore,
    DeviceIssueGuard,
    DeviceMcpUnavailableError,
    DeviceOutcomeUnknownError,
    DeviceProtocolError,
    DeviceRouteSnapshot,
    DeviceUnavailableError,
    _Connection,
    _PendingCall,
    consume_future_exception,
    send_transport_text,
)
from openctopus_server.devices.mcp_routes import FrozenMcpEntryRoute
from openctopus_server.devices.protocol import (
    MAX_TEXT_FRAME_BYTES,
    McpRoute,
    ToolCallFrame,
    ToolResultFrame,
    encode_server_frame,
    new_uuid7,
)


class DeviceToolDispatcher:
    """Dispatch bounded tool/MCP RPCs and pings without cross-device send locks."""

    def __init__(self, store: ConnectionStore) -> None:
        self._store = store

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
        return await self._dispatch_tool(
            device_id=route.device_id,
            user_id=user_id,
            name=name,
            args=args,
            max_result_bytes=max_result_bytes,
            timeout_seconds=timeout_seconds,
            expected_device_name=route.canonical_device_name or route.device_name,
            route=None,
            frozen_mcp_route=route,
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
        return await self._dispatch_tool(
            device_id=device_id,
            user_id=user_id,
            name=name,
            args=args,
            max_result_bytes=max_result_bytes,
            timeout_seconds=timeout_seconds,
            expected_device_name=expected_device_name,
            route=None,
            frozen_mcp_route=None,
            chat_session_id=chat_session_id,
            on_issued=on_issued,
            issue_guard=None,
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
        """Dispatch one private operation only through a captured route/config."""
        return await self._dispatch_tool(
            device_id=route.handle.device_id,
            user_id=user_id,
            name=name,
            args=args,
            max_result_bytes=max_result_bytes,
            timeout_seconds=timeout_seconds,
            expected_device_name=expected_device_name,
            route=route,
            frozen_mcp_route=None,
            chat_session_id=chat_session_id,
            on_issued=on_issued,
            issue_guard=None,
        )

    async def _dispatch_tool(
        self,
        *,
        device_id: UUID,
        user_id: UUID,
        name: str,
        args: dict[str, object],
        max_result_bytes: int,
        timeout_seconds: float,
        expected_device_name: str | None,
        route: DeviceRouteSnapshot | None,
        frozen_mcp_route: FrozenMcpEntryRoute | None,
        chat_session_id: UUID | None,
        on_issued: Callable[[], None] | None,
        issue_guard: DeviceIssueGuard | None,
    ) -> ToolResultFrame:
        call_id = new_uuid7()
        future: asyncio.Future[ToolResultFrame] = asyncio.get_running_loop().create_future()
        future.add_done_callback(consume_future_exception)
        async with self._store.lock:
            connection = self._store.connections.get(device_id)
            if (
                self._store.closed
                or connection is None
                or not connection.ready
                or not self._store.allows_user(connection, user_id)
                or (
                    route is not None
                    and (
                        connection.handle != route.handle
                        or connection.config_epoch != route.config_epoch
                    )
                )
            ):
                raise DeviceUnavailableError("Device is not connected")
            if connection.config_update_in_flight is not None or (
                expected_device_name is not None and connection.device_name != expected_device_name
            ):
                if frozen_mcp_route is not None:
                    raise DeviceMcpUnavailableError("MCP route is not currently available")
                raise DeviceUnavailableError("Device is not connected")
            expected_mcp_epoch: int | None = None
            wire_mcp_route: McpRoute | None = None
            if frozen_mcp_route is not None:
                binding = connection.accepted_mcp_bindings.get(frozen_mcp_route.server)
                if (
                    name != frozen_mcp_route.final_name
                    or frozen_mcp_route.device_id != device_id
                    or binding is None
                    or binding.config_revision != frozen_mcp_route.config_revision
                    or binding.catalog_digest != frozen_mcp_route.catalog_digest
                    or frozen_mcp_route.entry_id not in binding.entry_ids
                ):
                    raise DeviceMcpUnavailableError("MCP route is not currently available")
                wire_mcp_route = McpRoute(
                    entry_id=frozen_mcp_route.entry_id,
                    config_revision=binding.config_revision,
                    catalog_digest=binding.catalog_digest,
                    runtime_generation=binding.runtime_generation,
                )
                expected_mcp_epoch = connection.mcp_epoch
            frame = ToolCallFrame(
                id=call_id,
                name=name,
                args=args,
                max_result_bytes=max_result_bytes,
                chat_session_id=chat_session_id,
                mcp_route=wire_mcp_route,
            )
            payload = encode_server_frame(frame)
            payload_bytes = len(payload.encode("utf-8"))
            if payload_bytes > MAX_TEXT_FRAME_BYTES:
                raise DeviceProtocolError("Tool call exceeds the 12 MiB text-frame limit")
            byte_weight = payload_bytes + max_result_bytes
            self._store.reserve_pending_locked(user_id, byte_weight)
            connection.pending[call_id] = _PendingCall(
                future=future,
                caller_user_id=user_id,
                byte_weight=byte_weight,
                max_result_bytes=max_result_bytes,
            )
            handle = connection.handle

        try:
            sent = await self.send_text(
                handle,
                payload,
                critical=False,
                expected_device_name=expected_device_name,
                expected_config_epoch=(route.config_epoch if route is not None else None),
                expected_mcp_epoch=expected_mcp_epoch,
                issued_call_id=call_id,
                on_issued=on_issued,
                issue_guard=issue_guard,
            )
        except asyncio.CancelledError:
            await self._remove_pending(handle, call_id, future, remember_expired=True)
            raise
        except Exception as exc:
            await self._store.unregister(handle)
            raise DeviceOutcomeUnknownError("Device call outcome is unknown") from exc
        if not sent:
            await self._remove_pending(handle, call_id, future)
            if frozen_mcp_route is not None:
                async with self._store.lock:
                    current = self._store.connections.get(device_id)
                    if current is connection and current.ready:
                        raise DeviceMcpUnavailableError(
                            "MCP route changed before the call was issued"
                        )
            raise DeviceUnavailableError("Device connection was replaced")

        try:
            try:
                async with asyncio.timeout(timeout_seconds):
                    return await asyncio.shield(future)
            except TimeoutError as exc:
                raise DeviceOutcomeUnknownError("Device call outcome is unknown") from exc
        finally:
            await self._remove_pending(handle, call_id, future, remember_expired=True)

    async def resolve_tool_result(
        self,
        handle: ConnectionHandle,
        result: ToolResultFrame,
        *,
        encoded_bytes: int | None = None,
    ) -> bool:
        async with self._store.lock:
            connection = self._store.connections.get(handle.device_id)
            if (
                self._store.closed
                or connection is None
                or not connection.ready
                or connection.handle != handle
            ):
                return False
            pending = connection.pending.get(result.id)
            if pending is not None:
                result_bytes = encoded_bytes
                if result_bytes is None:
                    result_bytes = len(result.model_dump_json(exclude_none=True).encode("utf-8"))
                if result_bytes > pending.max_result_bytes:
                    raise DeviceProtocolError("Tool result exceeded its reserved response credit")
                connection.pending.pop(result.id)
                self._store.release_pending_locked(pending.caller_user_id, pending.byte_weight)
            else:
                credit = connection.call_tombstones.pop(result.id, None)
                if credit is None:
                    return False
                result_bytes = encoded_bytes
                if result_bytes is None:
                    result_bytes = len(result.model_dump_json(exclude_none=True).encode("utf-8"))
                if result_bytes > credit:
                    raise DeviceProtocolError("Tool result exceeded its reserved response credit")
                return True
        if pending.future.done():
            return False
        pending.future.set_result(result)
        return True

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
        """Send only while ``handle`` remains the current device generation."""
        async with self._store.lock:
            connection = self._store.connections.get(handle.device_id)
            if self._store.closed or connection is None or connection.handle != handle:
                return False
        try:
            if expected_mcp_epoch is not None:
                while True:
                    async with self._store.lock:
                        current = self._store.connections.get(handle.device_id)
                        if (
                            self._store.closed
                            or current is not connection
                            or current.handle != handle
                        ):
                            return False
                        reg_done = (
                            current.mcp_registration_done
                            if current.mcp_registration_in_flight is not None
                            else None
                        )
                    if reg_done is None:
                        break
                    await reg_done.wait()
            if issued_call_id is not None:
                if issue_guard is None:
                    if not await self._mark_call_issued(
                        connection,
                        handle,
                        issued_call_id,
                        expected_device_name=expected_device_name,
                        expected_config_epoch=expected_config_epoch,
                        expected_mcp_epoch=expected_mcp_epoch,
                        on_issued=on_issued,
                    ):
                        return False
                else:
                    async with issue_guard() as issue_allowed:
                        if not issue_allowed or not await self._mark_call_issued(
                            connection,
                            handle,
                            issued_call_id,
                            expected_device_name=expected_device_name,
                            expected_config_epoch=expected_config_epoch,
                            expected_mcp_epoch=expected_mcp_epoch,
                            on_issued=on_issued,
                        ):
                            return False
            else:
                async with self._store.lock:
                    if not self._store.can_send_locked(
                        connection,
                        handle,
                        expected_device_name=expected_device_name,
                        expected_config_epoch=expected_config_epoch,
                        expected_mcp_epoch=expected_mcp_epoch,
                    ):
                        return False
                    if on_issued is not None:
                        on_issued()
            await send_transport_text(connection.transport, payload, critical=critical)
        except Exception:
            self._store.schedule_unregister(handle)
            raise
        return True

    async def send_binary(
        self,
        handle: ConnectionHandle,
        payload: bytes,
        *,
        expected_device_name: str | None = None,
        expected_config_epoch: int | None = None,
    ) -> bool:
        """Send one transfer frame while fencing stale generations."""
        async with self._store.lock:
            connection = self._store.connections.get(handle.device_id)
            if (
                connection is None
                or not self._store.can_send_locked(
                    connection,
                    handle,
                    expected_device_name=expected_device_name,
                    expected_config_epoch=expected_config_epoch,
                    expected_mcp_epoch=None,
                )
            ):
                return False
        sender = getattr(connection.transport, "send_binary", None)
        if sender is None:
            raise DeviceUnavailableError("Device transport does not support binary frames")
        try:
            await sender(payload)
        except Exception:
            self._store.schedule_unregister(handle)
            raise
        return True

    async def send_ping(self, handle: ConnectionHandle, ping_id: UUID, payload: str) -> bool:
        async with self._store.lock:
            connection = self._store.connections.get(handle.device_id)
            if (
                connection is None
                or not self._store.can_send_locked(
                    connection,
                    handle,
                    expected_device_name=None,
                    expected_config_epoch=None,
                    expected_mcp_epoch=None,
                )
            ):
                return False
            connection.expected_pong = ping_id
        try:
            await send_transport_text(connection.transport, payload, critical=True)
        except Exception:
            async with self._store.lock:
                if self._store.connections.get(handle.device_id) is connection:
                    connection.expected_pong = None
            await self._store.unregister(handle)
            raise
        return True

    async def mark_pong(
        self,
        handle: ConnectionHandle,
        pong_id: UUID,
        *,
        at: float | None = None,
    ) -> bool:
        async with self._store.lock:
            connection = self._store.connections.get(handle.device_id)
            if (
                self._store.closed
                or connection is None
                or connection.handle != handle
                or connection.expected_pong != pong_id
            ):
                return False
            connection.last_pong = time.monotonic() if at is None else at
            connection.expected_pong = None
            return True

    async def last_pong(self, handle: ConnectionHandle) -> float | None:
        async with self._store.lock:
            connection = self._store.connections.get(handle.device_id)
            if self._store.closed or connection is None or connection.handle != handle:
                return None
            return connection.last_pong

    async def _mark_call_issued(
        self,
        connection: _Connection,
        handle: ConnectionHandle,
        call_id: UUID,
        *,
        expected_device_name: str | None,
        expected_config_epoch: int | None,
        expected_mcp_epoch: int | None,
        on_issued: Callable[[], None] | None,
    ) -> bool:
        async with self._store.lock:
            pending = connection.pending.get(call_id)
            if (
                not self._store.can_send_locked(
                    connection,
                    handle,
                    expected_device_name=expected_device_name,
                    expected_config_epoch=expected_config_epoch,
                    expected_mcp_epoch=expected_mcp_epoch,
                )
                or pending is None
            ):
                return False
            pending.issued = True
            if on_issued is not None:
                on_issued()
            return True

    async def _remove_pending(
        self,
        handle: ConnectionHandle,
        call_id: UUID,
        future: asyncio.Future[ToolResultFrame],
        *,
        remember_expired: bool = False,
    ) -> None:
        retire = False
        async with self._store.lock:
            connection = self._store.connections.get(handle.device_id)
            if connection is not None and connection.handle == handle:
                current = connection.pending.get(call_id)
                if current is not None and current.future is future:
                    if remember_expired and current.issued:
                        connection.pending.pop(call_id)
                        self._store.release_pending_locked(
                            current.caller_user_id, current.byte_weight
                        )
                        if len(connection.call_tombstones) >= 256:
                            retire = True
                            connection.ready = False
                        else:
                            connection.call_tombstones[call_id] = current.max_result_bytes
                    else:
                        connection.pending.pop(call_id)
                        self._store.release_pending_locked(
                            current.caller_user_id, current.byte_weight
                        )
        if not future.done():
            future.cancel()
        if retire:
            self._store.schedule_unregister(handle)
