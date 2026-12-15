"""Device configuration activation, push, and pre-commit fencing."""

from __future__ import annotations

import asyncio
from uuid import UUID

from openctopus_server.async_utils import await_future_cancellation_safe
from openctopus_server.devices.connection_store import (
    MCP_REGISTRATION_WAIT_SECONDS,
    ConnectionHandle,
    ConnectionStore,
    DeviceBusyError,
    DeviceRouteSnapshot,
    _PendingConfigApply,
    _PublicationFence,
    config_contains_secrets,
    consume_future_exception,
    send_transport_text,
)
from openctopus_server.devices.mcp_catalog import EMPTY_CATALOG_DIGEST
from openctopus_server.devices.protocol import (
    ConfigAppliedAckFrame,
    ConfigAppliedFrame,
    ConfigUpdateFrame,
    DeviceConfigFrame,
    HelloAckFrame,
    PersistedMcpCatalog,
    encode_server_frame,
    new_uuid7,
)


class DeviceConfigSync:
    """Manage hello config activation and live config updates without holding send locks."""

    def __init__(self, store: ConnectionStore) -> None:
        self._store = store

    async def activate(
        self,
        handle: ConnectionHandle,
        frame: HelloAckFrame,
        *,
        timeout_seconds: float = 10.0,
    ) -> bool:
        """Complete hello config apply before publishing a routable generation."""
        future: asyncio.Future[ConfigAppliedFrame] = asyncio.get_running_loop().create_future()
        future.add_done_callback(consume_future_exception)
        pending = _PendingConfigApply(frame.id, frame.config_revision, future)
        async with self._store.lock:
            connection = self._store.connections.get(handle.device_id)
            if (
                self._store.closed
                or connection is None
                or connection.handle != handle
                or connection.ready
                or connection.config_apply is not None
                or connection.config_revision != frame.config_revision
                or connection.catalog_digest != frame.mcp_catalog.digest
                or (config_contains_secrets(frame.config) and not connection.secret_transport_safe)
            ):
                return False
            connection.config_apply = pending
            pending.issued = True
        try:
            await send_transport_text(
                connection.transport,
                encode_server_frame(frame),
                critical=True,
            )
            async with asyncio.timeout(timeout_seconds):
                await asyncio.shield(future)
            ack = ConfigAppliedAckFrame(id=frame.id, config_revision=frame.config_revision)
            async with self._store.lock:
                if (
                    self._store.connections.get(handle.device_id) is not connection
                    or connection.config_apply is not pending
                ):
                    return False
                pending.ack_issuing = True
            await send_transport_text(
                connection.transport,
                encode_server_frame(ack),
                critical=True,
            )
            async with self._store.lock:
                if (
                    self._store.connections.get(handle.device_id) is not connection
                    or connection.config_apply is not pending
                ):
                    return False
                connection.device_name = frame.device_name
                connection.config_apply = None
                connection.ready = True
                pending.ack_done.set()
                self._store.release_publication_fence_locked(
                    handle.device_id,
                    user_id=connection.user_id,
                    expected_handle=handle,
                )
            return True
        except asyncio.CancelledError:
            cleanup = self._store.spawn_cleanup(
                self._store.retire_ambiguous_config(connection, handle)
            )
            try:
                await await_future_cancellation_safe(cleanup)
            except asyncio.CancelledError:
                pass
            raise
        except Exception:
            await self._store.retire_ambiguous_config(connection, handle)
            return False

    async def resolve_config_applied(
        self,
        handle: ConnectionHandle,
        frame: ConfigAppliedFrame,
    ) -> bool:
        async with self._store.lock:
            connection = self._store.connections.get(handle.device_id)
            if self._store.closed or connection is None or connection.handle != handle:
                return False
            pending = connection.config_apply
            if (
                pending is None
                or pending.id != frame.id
                or pending.config_revision != frame.config_revision
                or not pending.issued
                or pending.future.done()
            ):
                return False
        pending.future.set_result(frame)
        return True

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
        catalog = mcp_catalog or PersistedMcpCatalog(
            version=1,
            digest=EMPTY_CATALOG_DIGEST,
            servers=[],
        )
        frame = ConfigUpdateFrame(
            id=frame_id or new_uuid7(),
            device_name=device_name,
            config_revision=config_revision,
            config=config,
            mcp_catalog=catalog,
        )
        future: asyncio.Future[ConfigAppliedFrame] = asyncio.get_running_loop().create_future()
        future.add_done_callback(consume_future_exception)
        pending = _PendingConfigApply(frame.id, frame.config_revision, future)
        async with self._store.lock:
            connection = self._store.connections.get(device_id)
            if (
                self._store.closed
                or connection is None
                or not connection.ready
                or connection.user_id != user_id
                or (expected_handle is not None and connection.handle != expected_handle)
            ):
                self._store.release_publication_fence_locked(
                    device_id,
                    user_id=user_id,
                    expected_handle=expected_handle,
                )
                if handoff_future is not None and not handoff_future.done():
                    handoff_future.set_result(False)
                return False
            if connection.config_apply is not None:
                raise DeviceBusyError("Device configuration apply is already in progress")
            handle = connection.handle
            insecure_secret_transport = (
                config_contains_secrets(config) and not connection.secret_transport_safe
            )
            if not insecure_secret_transport:
                if connection.config_update_in_flight is None:
                    connection.config_update_in_flight = device_name
                    connection.config_update_done = asyncio.Event()
                connection.config_apply = pending
                pending.issued = True
            self._store.release_publication_fence_locked(
                device_id,
                user_id=user_id,
                expected_handle=handle,
            )
            if handoff_future is not None and not handoff_future.done():
                handoff_future.set_result(not insecure_secret_transport)
        if insecure_secret_transport:
            await self._store.retire_ambiguous_config(connection, handle)
            return False
        try:
            await send_transport_text(
                connection.transport,
                encode_server_frame(frame),
                critical=True,
            )
            async with asyncio.timeout(timeout_seconds):
                await asyncio.shield(future)
            ack = ConfigAppliedAckFrame(id=frame.id, config_revision=frame.config_revision)
            async with self._store.lock:
                current = self._store.connections.get(device_id)
                if (
                    current is not connection
                    or current.handle != handle
                    or connection.config_apply is not pending
                ):
                    return False
                pending.ack_issuing = True
            await send_transport_text(
                connection.transport,
                encode_server_frame(ack),
                critical=True,
            )
            async with self._store.lock:
                current = self._store.connections.get(device_id)
                if (
                    current is not connection
                    or current.handle != handle
                    or connection.config_apply is not pending
                ):
                    return False
                previous_route = DeviceRouteSnapshot(
                    handle,
                    connection.config_epoch,
                    connection.device_name,
                    owner_id=connection.user_id,
                )
                if self._store.transfers is not None:
                    self._store.transfers.fence_route(previous_route)
                connection.device_name = device_name
                connection.config_revision = config_revision
                connection.catalog_digest = catalog.digest
                connection.config_epoch += 1
                connection.mcp_epoch += 1
                connection.accepted_mcp_bindings.clear()
                connection.config_apply = None
                connection.config_update_in_flight = None
                self._store.finish_config_update_locked(connection)
        except asyncio.CancelledError:
            cleanup = self._store.spawn_cleanup(
                self._store.retire_ambiguous_config(connection, handle)
            )
            try:
                await await_future_cancellation_safe(cleanup)
            except asyncio.CancelledError:
                pass
            raise
        except Exception:
            await self._store.retire_ambiguous_config(connection, handle)
            return False
        return True

    async def begin_config_update(
        self,
        *,
        device_id: UUID,
        user_id: UUID | None,
        expected_handle: ConnectionHandle | None = None,
    ) -> bool:
        """Fence new tool calls before the corresponding DB policy commit."""
        wait_budget_deadline = asyncio.get_running_loop().time() + MCP_REGISTRATION_WAIT_SECONDS
        while True:
            registration_done: asyncio.Event | None = None
            registration_deadline: float | None = None
            registration_handle: ConnectionHandle | None = None
            async with self._store.publication_open(device_id):
                async with self._store.lock:
                    connection = self._store.connections.get(device_id)
                    if (
                        self._store.closed
                        or connection is None
                        or not connection.ready
                        or connection.user_id != user_id
                        or (expected_handle is not None and connection.handle != expected_handle)
                    ):
                        return False
                    if (
                        connection.config_update_in_flight is not None
                        or device_id in self._store.publication_fences
                    ):
                        raise DeviceBusyError("Device configuration is already updating")
                    if connection.mcp_registration_in_flight is not None:
                        registration_done = connection.mcp_registration_done
                        registration_deadline = connection.mcp_registration_deadline
                        registration_handle = connection.handle
                        assert registration_done is not None
                        assert registration_deadline is not None
                    else:
                        connection.config_update_in_flight = "__precommit__"
                        connection.config_update_done = asyncio.Event()
                        self._store.publication_fences[device_id] = _PublicationFence(
                            user_id=user_id,
                            handle=connection.handle,
                        )
                        return True
            assert registration_done is not None
            assert registration_deadline is not None
            assert registration_handle is not None
            try:
                async with asyncio.timeout_at(min(registration_deadline, wait_budget_deadline)):
                    await registration_done.wait()
            except TimeoutError:
                async with self._store.lock:
                    current = self._store.connections.get(device_id)
                    if (
                        current is not None
                        and current.handle == registration_handle
                        and current.mcp_registration_done is registration_done
                    ):
                        current.ready = False
                        self._store.schedule_unregister(current.handle)
                return False

    async def abort_config_update(self, *, device_id: UUID, user_id: UUID | None) -> None:
        """Release a pre-commit fence when the database mutation rolls back."""
        async with self._store.lock:
            connection = self._store.connections.get(device_id)
            if connection is not None and connection.user_id == user_id:
                if connection.config_update_in_flight == "__precommit__":
                    connection.config_update_in_flight = None
                    self._store.finish_config_update_locked(connection)
            self._store.release_publication_fence_locked(device_id, user_id=user_id)

    async def retire_config_update(self, *, device_id: UUID, user_id: UUID | None) -> None:
        """Retire a fenced generation when the policy commit outcome is unknown."""
        async with self._store.lock:
            connection = self._store.connections.get(device_id)
            self._store.release_publication_fence_locked(device_id, user_id=user_id)
            if connection is None or connection.user_id != user_id:
                return
            handle = connection.handle
        await self._store.retire_ambiguous_config(connection, handle)
