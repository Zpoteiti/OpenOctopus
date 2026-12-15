"""Device MCP registration publication and acknowledgement."""

from __future__ import annotations

import asyncio

from openctopus_server.async_utils import await_future_cancellation_safe
from openctopus_server.devices.connection_store import (
    ConnectionHandle,
    ConnectionStore,
    DeviceBusyError,
    _Connection,
    send_transport_text,
)
from openctopus_server.devices.mcp_routes import McpRegistrationCandidate
from openctopus_server.devices.protocol import (
    RegisterMcpAckFrame,
    RejectedMcpRegistration,
    encode_server_frame,
)


class DeviceMcpRegistrar:
    """Publish client-reported MCP capabilities atomically per config revision."""

    def __init__(self, store: ConnectionStore) -> None:
        self._store = store

    async def can_register_mcp(self, handle: ConnectionHandle) -> bool:
        """Accept registration while the config ACK is serialized, but not yet published."""
        async with self._store.lock:
            connection = self._store.connections.get(handle.device_id)
            pending = connection.config_apply if connection is not None else None
            return (
                not self._store.closed
                and connection is not None
                and connection.handle == handle
                and (connection.ready or (pending is not None and pending.ack_issuing))
            )

    async def publish_mcp_registration(
        self,
        handle: ConnectionHandle,
        candidate: McpRegistrationCandidate,
        *,
        timeout_seconds: float = 10.0,
    ) -> bool:
        """ACK one aggregate registration before atomically publishing its bindings."""
        frame_id = candidate.ack.id
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        connection: _Connection | None = None
        try:
            async with asyncio.timeout_at(deadline):
                while True:
                    wait_event: asyncio.Event | None = None
                    async with self._store.lock:
                        connection = self._store.connections.get(handle.device_id)
                        pending = connection.config_apply if connection is not None else None
                        if (
                            self._store.closed
                            or connection is None
                            or connection.handle != handle
                            or not (
                                connection.ready or (pending is not None and pending.ack_issuing)
                            )
                        ):
                            return False
                        if not connection.ready and pending is not None and pending.ack_issuing:
                            wait_event = pending.ack_done
                        elif connection.config_update_in_flight is not None:
                            wait_event = connection.config_update_done
                            assert wait_event is not None
                        else:
                            if connection.mcp_registration_in_flight is not None:
                                raise DeviceBusyError(
                                    "Device MCP registration is already in progress"
                                )
                            registration_done = asyncio.Event()
                            connection.mcp_registration_in_flight = frame_id
                            connection.mcp_registration_done = registration_done
                            connection.mcp_registration_deadline = deadline
                            break
                    assert wait_event is not None
                    await wait_event.wait()

                assert connection is not None
                async with self._store.lock:
                    current = self._store.connections.get(handle.device_id)
                    if (
                        current is not connection
                        or not current.ready
                        or current.config_update_in_flight is not None
                        or current.mcp_registration_in_flight != frame_id
                    ):
                        return False
                    stale = (
                        current.config_revision != candidate.ack.config_revision
                        or current.catalog_digest != candidate.ack.catalog_digest
                        or any(
                            result.code == "mcp_registration_stale"
                            for result in candidate.ack.results
                        )
                    )
                    acknowledgement = (
                        _stale_mcp_registration_ack(candidate.ack) if stale else candidate.ack
                    )
                await send_transport_text(
                    connection.transport,
                    encode_server_frame(acknowledgement),
                    critical=True,
                )
                async with self._store.lock:
                    current = self._store.connections.get(handle.device_id)
                    if (
                        current is not connection
                        or not current.ready
                        or current.mcp_registration_in_flight != frame_id
                    ):
                        return False
                    current.accepted_mcp_bindings = {
                        binding.name: binding
                        for binding in (() if stale else candidate.bindings)
                    }
                    current.mcp_epoch += 1
                    self._store.finish_mcp_registration_locked(current, frame_id)
            return True
        except asyncio.CancelledError:
            if connection is not None:
                cleanup = self._store.spawn_cleanup(
                    self._store.retire_ambiguous_config(connection, handle)
                )
                try:
                    await await_future_cancellation_safe(cleanup)
                except asyncio.CancelledError:
                    pass
            raise
        except Exception:
            if connection is not None:
                await self._store.retire_ambiguous_config(connection, handle)
            return False
        finally:
            async with self._store.lock:
                if connection is not None:
                    self._store.finish_mcp_registration_locked(connection, frame_id)


def _stale_mcp_registration_ack(frame: RegisterMcpAckFrame) -> RegisterMcpAckFrame:
    return RegisterMcpAckFrame(
        id=frame.id,
        config_revision=frame.config_revision,
        catalog_digest=frame.catalog_digest,
        results=[
            RejectedMcpRegistration(
                name=result.name,
                runtime_generation=result.runtime_generation,
                accepted=False,
                code="mcp_registration_stale",
            )
            for result in frame.results
        ],
    )
