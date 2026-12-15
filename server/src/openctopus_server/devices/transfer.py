"""HTTP-streaming ticket transfer manager for Device data-plane operations."""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Awaitable, Callable
from typing import Any, Literal
from uuid import UUID

from openctopus_server.async_utils import await_future_cancellation_safe
from openctopus_server.devices.protocol import (
    TransferDirection,
    TransferPurpose,
    TransferTicketFrame,
    new_uuid7,
)
from openctopus_server.workspace.storage import (
    TRANSFER_TEMP_PREFIX,
    ObjectStorage,
    get_object_storage,
)

from .transfer_admission import FairTransferAdmission, TransferLease
from .transfer_io import send_transfer_text
from .transfer_types import (
    TRANSFER_TIMEOUT_CODE,
    CommitSink,
    DeleteBridgeSource,
    DeleteSource,
    SinkFactory,
    SourceFactory,
    TransferCommitResult,
    TransferCommittedAfterCancellation,
    TransferDisconnectedError,
    TransferError,
    TransferIntegrityError,
    TransferMetadata,
    TransferProtocolError,
    TransferResult,
    TransferRoute,
    TransferSink,
    TransferSource,
    TransferTransport,
    TransferUnavailableError,
    _completed_transfer_result,
    _handle_identity,
    _same_handle,
    _source_etag,
    _TransferTicket,
)


class TransferManager:
    """Issue single-use HTTP transfer tickets and coordinate device data-plane streams."""

    def __init__(
        self,
        transport: TransferTransport,
        *,
        admission: FairTransferAdmission,
        idle_timeout_seconds: float = 30.0,
        temp_storage: ObjectStorage | None = None,
        is_handle_current: Callable[[Any], Awaitable[bool]] | None = None,
    ) -> None:
        if idle_timeout_seconds <= 0:
            raise ValueError("transfer idle timeout must be positive")
        self._transport = transport
        self._admission = admission
        self._idle_timeout_seconds = idle_timeout_seconds
        self._temp_storage = temp_storage
        self._is_handle_current = is_handle_current
        self._lock = asyncio.Lock()
        self._tickets: dict[str, _TransferTicket] = {}
        self._cleanup_tasks: set[asyncio.Task[None]] = set()

    @property
    def active_slots(self) -> int:
        return len(self._tickets)

    @property
    def slot_ids(self) -> tuple[UUID, ...]:
        return tuple(ticket.slot_id for ticket in self._tickets.values())

    @property
    def idle_timeout_seconds(self) -> float:
        """Timeout shared by file tickets and private directory controllers."""
        return self._idle_timeout_seconds

    async def acquire_operation(self, user_id: UUID) -> TransferLease:
        """Acquire one transfer credit owned by a multi-file coordinator."""
        return await self._admission.acquire(user_id)

    def fence_handle(self, handle: object) -> None:
        """Synchronously prevent a retired generation from making more progress."""
        for ticket in tuple(self._tickets.values()):
            if _same_handle(ticket.handle, handle):
                self._fence_ticket(ticket)

    def fence_route(self, route: TransferRoute) -> None:
        """Fence only tickets that have not crossed their initial WS send boundary."""
        for ticket in tuple(self._tickets.values()):
            if ticket.route == route and not ticket.issued:
                self._fence_ticket(ticket)

    @staticmethod
    def _fence_ticket(ticket: _TransferTicket) -> None:
        if ticket.fenced:
            return
        ticket.fenced = True
        ticket.cancelled.set()
        if ticket.source_factory_task is not None and not ticket.source_factory_task.done():
            ticket.source_factory_task.cancel()
        if ticket.sink_factory_task is not None and not ticket.sink_factory_task.done():
            ticket.sink_factory_task.cancel()
        if not ticket.completion.done():
            error: BaseException = (
                TransferUnavailableError("device route was unavailable before send")
                if not ticket.issued
                else TransferDisconnectedError("device transfer outcome is unknown")
            )
            ticket.completion.set_exception(error)

    async def disconnect(self, handle: object) -> None:
        """Abort every ticket owned by a retired or disconnected socket generation."""
        async with self._lock:
            matching = [
                ticket
                for ticket in self._tickets.values()
                if _same_handle(ticket.handle, handle)
            ]
        await asyncio.gather(
            *(
                self._abort_ticket(
                    ticket,
                    TransferDisconnectedError("device transfer outcome is unknown"),
                )
                for ticket in matching
            ),
            return_exceptions=True,
        )

    async def close(self) -> None:
        async with self._lock:
            tickets = list(self._tickets.values())
        await asyncio.gather(
            *(
                self._abort_ticket(
                    ticket,
                    TransferDisconnectedError("device transfer outcome is unknown"),
                )
                for ticket in tickets
            ),
            return_exceptions=True,
        )
        if self._cleanup_tasks:
            await asyncio.gather(*tuple(self._cleanup_tasks), return_exceptions=True)

    # ------------------------------------------------------------------
    # Server -> Client
    # ------------------------------------------------------------------

    async def start_server_to_client(
        self,
        *,
        handle: object,
        route: TransferRoute | None = None,
        user_id: UUID,
        src_path: str | None,
        dst_path: str,
        source: TransferSource | None = None,
        source_factory: SourceFactory | None = None,
        total_bytes: int | None = None,
        sha256: str | None = None,
        mime: str | None = None,
        purpose: TransferPurpose = "file_transfer",
        if_match: str | None = None,
        if_none_match: bool | None = None,
        mode: str = "copy",
        delete_source: DeleteSource | None = None,
        src_device: str = "server",
        dst_device: str | None = None,
        on_issued: Callable[[], None] | None = None,
        _slot_id: UUID | None = None,
        _operation_lease: TransferLease | None = None,
        _directory_child: bool = False,
    ) -> TransferResult:
        del mime, src_device, dst_device
        if mode not in {"copy", "move"}:
            raise ValueError("transfer mode must be copy or move")
        if (source is None) == (source_factory is None):
            raise ValueError("exactly one transfer source or source factory is required")
        if purpose != "workspace_upload" and (if_match is not None or if_none_match is not None):
            raise ValueError("transfer preconditions are only valid for workspace_upload")
        if if_none_match is False:
            if_none_match = None

        lease = await self._resolve_lease(
            user_id=user_id,
            slot_id=_slot_id,
            operation_lease=_operation_lease,
        )
        ticket: _TransferTicket | None = None
        try:
            ticket = await self._register_ticket(
                handle=handle,
                route=route,
                user_id=user_id,
                direction="server_to_client",
                purpose=purpose,
                src_path=src_path,
                dst_path=dst_path,
                total_bytes=total_bytes,
                sha256=sha256,
                mode=mode,
                lease=lease,
                directory_child=_directory_child,
                slot_id=_slot_id,
                source=source,
                source_etag=_source_etag(source) if source is not None else None,
                delete_source=delete_source,
            )
            lease = None  # Now owned by ticket.
            if source_factory is not None:
                resolved_source = await self._prepare_source(ticket, source_factory)
                ticket.source = resolved_source
                ticket.source_etag = _source_etag(resolved_source)
                if ticket.total_bytes is None:
                    source_size = getattr(resolved_source, "size", None)
                    if not isinstance(source_size, int) or source_size < 0:
                        raise TransferProtocolError("transfer source did not declare its size")
                    ticket.total_bytes = source_size
            assert ticket.source is not None
            if ticket.fenced:
                raise TransferUnavailableError("device route was unavailable before send")
        except BaseException:
            if ticket is not None:
                await self._cleanup_ticket(ticket)
            else:
                if source is not None:
                    await self._close_source_safely(source)
                if lease is not None:
                    await self._close_lease_safely(lease)
            raise

        frame = TransferTicketFrame(
            id=ticket.slot_id,
            direction="server_to_client",
            purpose=purpose,
            ticket=ticket.ticket,
            src_path=src_path,
            dst_path=dst_path,
            total_bytes=ticket.total_bytes,
            sha256=sha256,
            if_match=if_match,
            if_none_match=if_none_match,
        )
        return await self._drive_ticket(
            ticket,
            frame=frame,
            on_issued=on_issued,
            wait_stream_then_commit=True,
        )

    async def start_server_to_client_admitted(
        self,
        *,
        handle: object,
        operation_lease: TransferLease,
        slot_id: UUID,
        route: TransferRoute | None = None,
        user_id: UUID,
        src_path: str | None,
        dst_path: str,
        source: TransferSource | None = None,
        source_factory: SourceFactory | None = None,
        total_bytes: int | None = None,
        sha256: str | None = None,
        mime: str | None = None,
        purpose: TransferPurpose = "file_transfer",
        if_match: str | None = None,
        if_none_match: bool | None = None,
        src_device: str = "server",
        dst_device: str | None = None,
        on_issued: Callable[[], None] | None = None,
    ) -> TransferResult:
        """Run one copy child while the caller retains the operation lease."""
        return await self.start_server_to_client(
            handle=handle,
            route=route,
            user_id=user_id,
            src_path=src_path,
            dst_path=dst_path,
            source=source,
            source_factory=source_factory,
            total_bytes=total_bytes,
            sha256=sha256,
            mime=mime,
            purpose=purpose,
            if_match=if_match,
            if_none_match=if_none_match,
            mode="copy",
            src_device=src_device,
            dst_device=dst_device,
            on_issued=on_issued,
            _slot_id=slot_id,
            _operation_lease=operation_lease,
            _directory_child=True,
        )

    async def start_server_to_client_regular_admitted(
        self,
        *,
        handle: object,
        operation_lease: TransferLease,
        slot_id: UUID,
        route: TransferRoute | None = None,
        user_id: UUID,
        src_path: str | None,
        dst_path: str,
        source: TransferSource | None = None,
        source_factory: SourceFactory | None = None,
        total_bytes: int | None = None,
        sha256: str | None = None,
        mime: str | None = None,
        purpose: TransferPurpose = "file_transfer",
        mode: str,
        delete_source: DeleteSource | None,
        src_device: str = "server",
        dst_device: str | None = None,
        on_issued: Callable[[], None] | None = None,
    ) -> TransferResult:
        """Run one regular file while the caller retains operation admission."""
        return await self.start_server_to_client(
            handle=handle,
            route=route,
            user_id=user_id,
            src_path=src_path,
            dst_path=dst_path,
            source=source,
            source_factory=source_factory,
            total_bytes=total_bytes,
            sha256=sha256,
            mime=mime,
            purpose=purpose,
            mode=mode,
            delete_source=delete_source,
            src_device=src_device,
            dst_device=dst_device,
            on_issued=on_issued,
            _slot_id=slot_id,
            _operation_lease=operation_lease,
            _directory_child=False,
        )

    # ------------------------------------------------------------------
    # Client -> Server
    # ------------------------------------------------------------------

    async def start_client_to_server(
        self,
        *,
        handle: object,
        route: TransferRoute | None = None,
        user_id: UUID,
        src_path: str,
        dst_path: str | None,
        sink_factory: SinkFactory,
        commit_sink: CommitSink | None = None,
        delete_source: DeleteSource | None = None,
        purpose: TransferPurpose = "file_transfer",
        mode: str = "copy",
        on_issued: Callable[[], None] | None = None,
        _slot_id: UUID | None = None,
        _operation_lease: TransferLease | None = None,
        _directory_child: bool = False,
    ) -> TransferResult:
        if mode not in {"copy", "move"}:
            raise ValueError("transfer mode must be copy or move")
        lease = await self._resolve_lease(
            user_id=user_id,
            slot_id=_slot_id,
            operation_lease=_operation_lease,
        )
        try:
            ticket = await self._register_ticket(
                handle=handle,
                route=route,
                user_id=user_id,
                direction="client_to_server",
                purpose=purpose,
                src_path=src_path,
                dst_path=dst_path,
                total_bytes=None,
                sha256=None,
                mode=mode,
                lease=lease,
                directory_child=_directory_child,
                slot_id=_slot_id,
                sink_factory=sink_factory,
                commit_sink=commit_sink,
                delete_source=delete_source,
            )
            lease = None
        except BaseException:
            if lease is not None:
                await self._close_lease_safely(lease)
            raise

        frame = TransferTicketFrame(
            id=ticket.slot_id,
            direction="client_to_server",
            purpose=purpose,
            ticket=ticket.ticket,
            src_path=src_path,
            dst_path=dst_path,
        )
        return await self._drive_ticket(
            ticket,
            frame=frame,
            on_issued=on_issued,
            wait_stream_then_commit=False,
        )

    async def start_client_to_server_admitted(
        self,
        *,
        handle: object,
        operation_lease: TransferLease,
        slot_id: UUID,
        route: TransferRoute | None = None,
        user_id: UUID,
        src_path: str,
        dst_path: str | None,
        sink_factory: SinkFactory,
        commit_sink: CommitSink | None = None,
        purpose: TransferPurpose = "file_transfer",
        on_issued: Callable[[], None] | None = None,
    ) -> TransferResult:
        """Run one copy child while the caller retains the operation lease."""
        return await self.start_client_to_server(
            handle=handle,
            route=route,
            user_id=user_id,
            src_path=src_path,
            dst_path=dst_path,
            sink_factory=sink_factory,
            commit_sink=commit_sink,
            purpose=purpose,
            mode="copy",
            on_issued=on_issued,
            _slot_id=slot_id,
            _operation_lease=operation_lease,
            _directory_child=True,
        )

    async def start_client_to_server_regular_admitted(
        self,
        *,
        handle: object,
        operation_lease: TransferLease,
        slot_id: UUID,
        route: TransferRoute | None = None,
        user_id: UUID,
        src_path: str,
        dst_path: str | None,
        sink_factory: SinkFactory,
        commit_sink: CommitSink | None = None,
        purpose: TransferPurpose = "file_transfer",
        mode: str,
        delete_source: DeleteSource | None,
        on_issued: Callable[[], None] | None = None,
    ) -> TransferResult:
        """Run one regular file while the caller retains operation admission."""
        return await self.start_client_to_server(
            handle=handle,
            route=route,
            user_id=user_id,
            src_path=src_path,
            dst_path=dst_path,
            sink_factory=sink_factory,
            commit_sink=commit_sink,
            delete_source=delete_source,
            purpose=purpose,
            mode=mode,
            on_issued=on_issued,
            _slot_id=slot_id,
            _operation_lease=operation_lease,
            _directory_child=False,
        )

    # ------------------------------------------------------------------
    # Client -> Client (via temporary RustFS object staging)
    # ------------------------------------------------------------------

    async def start_client_to_client(
        self,
        *,
        source_route: TransferRoute,
        destination_route: TransferRoute,
        user_id: UUID,
        src_path: str,
        dst_path: str,
        mode: Literal["copy", "move"],
        delete_source: DeleteBridgeSource | None,
        on_issued: Callable[[], None] | None,
        _slot_id: UUID | None = None,
        _operation_lease: TransferLease | None = None,
        _directory_child: bool = False,
        _expected_source_size: int | None = None,
        _expected_source_fingerprint: str | None = None,
    ) -> TransferResult:
        if mode not in {"copy", "move"}:
            raise ValueError("transfer mode must be copy or move")
        has_expected_source = (
            _expected_source_size is not None and _expected_source_fingerprint is not None
        )
        if (_expected_source_size is None) != (_expected_source_fingerprint is None) or (
            _directory_child and not has_expected_source
        ):
            raise ValueError("pre-probed bridge source requires expected size and fingerprint")
        if _expected_source_size is not None and _expected_source_size < 0:
            raise ValueError("pre-probed source size is invalid")
        if _expected_source_fingerprint is not None and (
            not 1 <= len(_expected_source_fingerprint) <= 512
            or not _expected_source_fingerprint.isascii()
            or any(
                not 0x21 <= ord(character) <= 0x7E for character in _expected_source_fingerprint
            )
        ):
            raise ValueError("pre-probed source fingerprint is invalid")
        source_identity = _handle_identity(source_route.handle)
        destination_identity = _handle_identity(destination_route.handle)
        if source_identity[0] == destination_identity[0]:
            raise ValueError("client bridge requires two distinct devices")

        slot_id = _slot_id or new_uuid7()
        owned_lease: TransferLease | None = None
        if _operation_lease is None:
            owned_lease = await self._admission.acquire(user_id)
            active_lease = owned_lease
        else:
            if _slot_id is None:
                raise ValueError("already-admitted transfer requires a slot id")
            _operation_lease.validate(self._admission, user_id=user_id, slot_id=_slot_id)
            active_lease = _operation_lease

        storage = self._temp_storage or get_object_storage()
        temp_key = f"{TRANSFER_TEMP_PREFIX}bridge-{new_uuid7()}.bin"
        temp_created = False
        captured_etag: str | None = None

        async def stage_sink_factory(meta: TransferMetadata) -> TransferSink:
            nonlocal captured_etag, temp_created
            if (
                _expected_source_size is not None
                and meta.total_bytes != _expected_source_size
            ) or (
                _expected_source_fingerprint is not None
                and meta.etag != _expected_source_fingerprint
            ):
                raise TransferError("workspace_file_changed")
            captured_etag = meta.etag
            temp_created = True
            return storage.begin_upload(temp_key, length=meta.total_bytes)

        async def stage_source_factory() -> TransferSource:
            return await storage.open_stream(temp_key)

        async def delete_bridge_source() -> None:
            if delete_source is None or captured_etag is None:
                raise RuntimeError("bridge source delete callback or fingerprint is missing")
            await delete_source(captured_etag)

        try:
            leg1 = await self.start_client_to_server(
                handle=source_route.handle,
                route=source_route,
                user_id=user_id,
                src_path=src_path,
                dst_path=dst_path,
                sink_factory=stage_sink_factory,
                commit_sink=None,
                purpose="file_transfer",
                mode="copy",
                on_issued=None,
                _slot_id=slot_id,
                _operation_lease=active_lease,
                _directory_child=_directory_child,
            )
            return await self.start_server_to_client(
                handle=destination_route.handle,
                route=destination_route,
                user_id=user_id,
                src_path=src_path,
                dst_path=dst_path,
                source_factory=stage_source_factory,
                total_bytes=leg1.bytes_transferred,
                sha256=leg1.sha256,
                purpose="file_transfer",
                mode=mode,
                delete_source=delete_bridge_source if mode == "move" else None,
                on_issued=on_issued,
                _slot_id=slot_id,
                _operation_lease=active_lease,
                _directory_child=_directory_child,
            )
        finally:
            if temp_created:
                await self._delete_temp_object_safely(storage, temp_key)
            if owned_lease is not None:
                await self._close_lease_safely(owned_lease)

    async def start_client_to_client_admitted(
        self,
        *,
        source_route: TransferRoute,
        destination_route: TransferRoute,
        operation_lease: TransferLease,
        slot_id: UUID,
        user_id: UUID,
        src_path: str,
        dst_path: str,
        expected_source_size: int,
        expected_source_fingerprint: str,
        on_issued: Callable[[], None] | None,
    ) -> TransferResult:
        """Relay one copy child while the caller retains the operation lease."""
        return await self.start_client_to_client(
            source_route=source_route,
            destination_route=destination_route,
            user_id=user_id,
            src_path=src_path,
            dst_path=dst_path,
            mode="copy",
            delete_source=None,
            on_issued=on_issued,
            _slot_id=slot_id,
            _operation_lease=operation_lease,
            _directory_child=True,
            _expected_source_size=expected_source_size,
            _expected_source_fingerprint=expected_source_fingerprint,
        )

    async def start_client_to_client_regular_admitted(
        self,
        *,
        source_route: TransferRoute,
        destination_route: TransferRoute,
        operation_lease: TransferLease,
        slot_id: UUID,
        user_id: UUID,
        src_path: str,
        dst_path: str,
        expected_source_size: int,
        expected_source_fingerprint: str,
        mode: Literal["copy", "move"],
        delete_source: DeleteBridgeSource | None,
        on_issued: Callable[[], None] | None,
    ) -> TransferResult:
        """Relay one regular file while the caller retains operation admission."""
        return await self.start_client_to_client(
            source_route=source_route,
            destination_route=destination_route,
            user_id=user_id,
            src_path=src_path,
            dst_path=dst_path,
            mode=mode,
            delete_source=delete_source,
            on_issued=on_issued,
            _slot_id=slot_id,
            _operation_lease=operation_lease,
            _directory_child=False,
            _expected_source_size=expected_source_size,
            _expected_source_fingerprint=expected_source_fingerprint,
        )

    # ------------------------------------------------------------------
    # HTTP Data-Plane Hooks (called by api/device_transfers.py)
    # ------------------------------------------------------------------

    async def claim_upload(
        self,
        ticket_token: str,
        *,
        device_id: UUID,
        total_bytes: int,
        etag: str | None,
        mime: str | None,
    ) -> _TransferTicket:
        ticket = await self._lookup_ticket_for_device(
            ticket_token,
            device_id=device_id,
            expected_direction="client_to_server",
        )
        async with self._lock:
            if ticket.cancelled.is_set() or ticket.completion.done():
                raise TransferDisconnectedError("transfer ticket is no longer active")
            if ticket.data_claimed:
                raise TransferProtocolError("transfer upload ticket has already been used")
            ticket.data_claimed = True
            ticket.connected.set()
            ticket.total_bytes = total_bytes
            ticket.source_etag = etag
            metadata = TransferMetadata(
                id=ticket.slot_id,
                direction="client_to_server",
                purpose=ticket.purpose,
                src_path=ticket.src_path,
                dst_path=ticket.dst_path,
                total_bytes=total_bytes,
                etag=etag,
                mime=mime,
            )
            ticket.metadata = metadata
        assert ticket.sink_factory is not None
        sink_factory = ticket.sink_factory

        async def _call_sink() -> TransferSink:
            return await sink_factory(metadata)

        sink_task: asyncio.Task[TransferSink] = asyncio.create_task(_call_sink())
        ticket.sink_factory_task = sink_task
        try:
            async with asyncio.timeout(self._idle_timeout_seconds):
                sink = await sink_task
        except BaseException as exc:
            if not sink_task.done():
                sink_task.cancel()
            await self.fail_ticket(ticket, exc)
            raise
        finally:
            ticket.sink_factory_task = None
        if ticket.cancelled.is_set() or ticket.completion.done():
            await self._abort_sink_safely(sink)
            raise TransferDisconnectedError("transfer ticket was cancelled while preparing sink")
        ticket.sink = sink
        return ticket

    async def complete_upload(
        self,
        ticket: _TransferTicket,
        *,
        bytes_transferred: int,
        sha256: str,
    ) -> TransferResult:
        assert ticket.sink is not None
        assert ticket.metadata is not None
        if ticket.total_bytes is not None and bytes_transferred != ticket.total_bytes:
            error = TransferIntegrityError("uploaded byte count did not match declared size")
            await self.fail_ticket(ticket, error)
            raise error
        try:
            async with asyncio.timeout(self._idle_timeout_seconds):
                await ticket.sink.finish()
        except BaseException as exc:
            await self.fail_ticket(ticket, exc)
            raise
        ticket.sink_closed = True

        cancel_after_commit = False
        destination_etag: str | None = None
        destination_created: bool | None = None
        has_commit_metadata = False
        if ticket.commit_sink is not None:
            ticket.committing = True
            try:
                async with asyncio.timeout(self._idle_timeout_seconds):
                    commit_result = await ticket.commit_sink(
                        ticket.sink,
                        ticket.metadata,
                        bytes_transferred,
                        sha256,
                    )
                if isinstance(commit_result, TransferCommitResult):
                    has_commit_metadata = True
                    destination_etag = commit_result.etag
                    destination_created = commit_result.created
                    cancel_after_commit = commit_result.cancel_after_commit
                else:
                    cancel_after_commit = bool(commit_result)
            except BaseException as exc:
                ticket.committing = False
                ticket.commit_done.set()
                await self.fail_ticket(ticket, exc)
                raise

        include_commit_meta = has_commit_metadata or (
            ticket.directory_child and ticket.commit_sink is not None
        )
        result_etag = (
            destination_etag
            if include_commit_meta
            else ticket.metadata.etag
            if ticket.purpose == "http_relay"
            else None
        )
        result_created = destination_created if include_commit_meta else None

        warnings: list[str] = []
        if ticket.mode == "move":
            if ticket.delete_source is None:
                warnings.append("source_delete_failed")
            else:
                try:
                    await ticket.delete_source()
                except Exception:
                    warnings.append("source_delete_failed")

        result = TransferResult(
            bytes_transferred=bytes_transferred,
            sha256=sha256,
            warnings=tuple(warnings),
            etag=result_etag,
            created=result_created,
        )
        ticket.committed_result = result
        ticket.committing = False
        ticket.commit_done.set()
        if not ticket.completion.done():
            if cancel_after_commit:
                ticket.completion.set_exception(TransferCommittedAfterCancellation(result))
            else:
                ticket.completion.set_result(result)
        await self._cleanup_ticket(ticket)
        return result

    async def claim_download(
        self,
        ticket_token: str,
        *,
        device_id: UUID,
    ) -> _TransferTicket:
        ticket = await self._lookup_ticket_for_device(
            ticket_token,
            device_id=device_id,
            expected_direction="server_to_client",
        )
        async with self._lock:
            if ticket.cancelled.is_set() or ticket.completion.done():
                raise TransferDisconnectedError("transfer ticket is no longer active")
            if ticket.data_claimed:
                raise TransferProtocolError("transfer download ticket has already been used")
            ticket.data_claimed = True
            ticket.connected.set()
        return ticket

    async def complete_download_commit(
        self,
        ticket_token: str,
        *,
        device_id: UUID,
        bytes_transferred: int,
        sha256: str,
        etag: str | None,
        created: bool | None,
    ) -> TransferResult:
        ticket = await self._lookup_ticket_for_device(
            ticket_token,
            device_id=device_id,
            expected_direction="server_to_client",
        )
        async with self._lock:
            if ticket.commit_claimed:
                raise TransferProtocolError("transfer commit has already been processed")
            if not ticket.data_claimed:
                raise TransferProtocolError("transfer commit arrived before download stream")
            ticket.commit_claimed = True
            ticket.committing = True
        try:
            async with asyncio.timeout(self._idle_timeout_seconds):
                await ticket.stream_done.wait()
            if ticket.stream_error is not None:
                raise ticket.stream_error
            if (
                ticket.server_sha256 is None
                or bytes_transferred != ticket.server_bytes
                or sha256.lower() != ticket.server_sha256
            ):
                raise TransferIntegrityError("receiver commit digest or size mismatched")
            if (
                ticket.purpose != "workspace_upload"
                and not ticket.directory_child
                and (etag is not None or created is not None)
            ):
                raise TransferProtocolError("transfer metadata is only valid for workspace_upload")
            if ticket.directory_child and (etag is None or created is not True):
                raise TransferProtocolError(
                    "directory child result is missing destination metadata"
                )
            include_meta = ticket.purpose == "workspace_upload" or ticket.directory_child
            if include_meta and (etag is None or created is None):
                raise TransferProtocolError("transfer commit is missing destination metadata")

            warnings: list[str] = []
            if ticket.mode == "move":
                if ticket.delete_source is None:
                    warnings.append("source_delete_failed")
                else:
                    try:
                        await ticket.delete_source()
                    except Exception:
                        warnings.append("source_delete_failed")

            result = TransferResult(
                bytes_transferred=bytes_transferred,
                sha256=ticket.server_sha256,
                warnings=tuple(warnings),
                etag=etag if include_meta else None,
                created=created if include_meta else None,
            )
            ticket.committed_result = result
            if not ticket.completion.done():
                ticket.completion.set_result(result)
            return result
        except BaseException as exc:
            await self.fail_ticket(ticket, exc)
            raise
        finally:
            ticket.committing = False
            ticket.commit_done.set()
            await self._cleanup_ticket(ticket)

    async def abort_by_client(
        self,
        ticket_token: str,
        *,
        device_id: UUID,
        code: str,
        message: str | None = None,
    ) -> None:
        del message
        async with self._lock:
            ticket = self._tickets.get(ticket_token)
        if ticket is None:
            return
        if ticket.device_id != device_id:
            raise TransferProtocolError("ticket does not belong to this device")
        ticket.connected.set()
        if not ticket.completion.done():
            error: BaseException = (
                TransferIntegrityError("device reported transfer integrity failure")
                if code == TransferIntegrityError.code
                else TransferError(code or "transfer_rejected")
            )
            await self.fail_ticket(ticket, error)

    async def fail_ticket(self, ticket: _TransferTicket, error: BaseException) -> None:
        ticket.cancelled.set()
        ticket.connected.set()
        if not ticket.completion.done():
            ticket.completion.set_exception(error)
        await self._cleanup_ticket(ticket)

    # ------------------------------------------------------------------
    # Internal Lifecycle & Cleanup
    # ------------------------------------------------------------------

    async def _drive_ticket(
        self,
        ticket: _TransferTicket,
        *,
        frame: TransferTicketFrame,
        on_issued: Callable[[], None] | None,
        wait_stream_then_commit: bool,
    ) -> TransferResult:
        def mark_issued() -> None:
            ticket.issued = True
            if on_issued is not None:
                on_issued()

        try:
            sent = await send_transfer_text(
                self._transport,
                ticket.handle,
                frame.model_dump_json(exclude_none=True),
                route=ticket.route,
                on_issued=mark_issued,
            )
            if not sent:
                raise TransferUnavailableError("device route was unavailable before send")
            ticket.route = None

            # Phase 1: bounded wait for the device to hit HTTP PUT / GET / abort.
            await self._wait_event_or_completion(
                ticket.connected,
                ticket.completion,
                timeout=self._idle_timeout_seconds,
            )
            if ticket.completion.done():
                return await asyncio.shield(ticket.completion)

            if wait_stream_then_commit:
                # Phase 2 (S2C): GET handler enforces per-chunk idle timeout while streaming.
                await self._wait_event_or_completion(
                    ticket.stream_done,
                    ticket.completion,
                    timeout=None,
                )
                if ticket.completion.done():
                    return await asyncio.shield(ticket.completion)
                # Phase 3 (S2C): bounded wait for client POST /commit after GET EOF.
                async with asyncio.timeout(self._idle_timeout_seconds):
                    return await asyncio.shield(ticket.completion)

            # Phase 2 (C2S): PUT handler enforces per-chunk idle timeout and settles completion.
            return await asyncio.shield(ticket.completion)
        except asyncio.CancelledError:
            if ticket.committing:
                try:
                    await await_future_cancellation_safe(
                        asyncio.create_task(ticket.commit_done.wait())
                    )
                except asyncio.CancelledError:
                    pass
            committed = ticket.committed_result or _completed_transfer_result(ticket.completion)
            if committed is not None:
                await self._cleanup_ticket(ticket)
                raise TransferCommittedAfterCancellation(committed) from None
            await self._abort_ticket(ticket, asyncio.CancelledError())
            raise
        except TimeoutError:
            error = TransferError(TRANSFER_TIMEOUT_CODE)
            await self._abort_ticket(ticket, error)
            raise error from None
        except BaseException as exc:
            await self._abort_ticket(ticket, exc)
            raise
        finally:
            await self._cleanup_ticket(ticket)

    @staticmethod
    async def _wait_event_or_completion(
        event: asyncio.Event,
        completion: asyncio.Future[TransferResult],
        *,
        timeout: float | None,
    ) -> None:
        if event.is_set() or completion.done():
            return
        event_task: asyncio.Future[Any] = asyncio.create_task(event.wait())
        wait_set: set[asyncio.Future[Any]] = {event_task, completion}
        try:
            async with asyncio.timeout(timeout):
                done, _ = await asyncio.wait(
                    wait_set,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                del done
        finally:
            if not event_task.done():
                event_task.cancel()
            await asyncio.gather(event_task, return_exceptions=True)

    async def _lookup_ticket_for_device(
        self,
        ticket_token: str,
        *,
        device_id: UUID,
        expected_direction: TransferDirection,
    ) -> _TransferTicket:
        async with self._lock:
            ticket = self._tickets.get(ticket_token)
        if ticket is None:
            raise KeyError("transfer ticket not found")
        if ticket.device_id != device_id:
            raise PermissionError("transfer ticket does not belong to this device")
        if ticket.direction != expected_direction:
            raise TransferProtocolError("transfer ticket direction mismatch")
        if self._is_handle_current is not None and not await self._is_handle_current(
            ticket.handle
        ):
            error = TransferDisconnectedError("device connection is no longer current")
            await self.fail_ticket(ticket, error)
            raise error
        return ticket

    async def _register_ticket(
        self,
        *,
        handle: object,
        route: TransferRoute | None,
        user_id: UUID,
        direction: TransferDirection,
        purpose: TransferPurpose,
        src_path: str | None,
        dst_path: str | None,
        total_bytes: int | None,
        sha256: str | None,
        mode: str,
        lease: TransferLease | None,
        directory_child: bool,
        slot_id: UUID | None,
        source: TransferSource | None = None,
        source_etag: str | None = None,
        sink_factory: SinkFactory | None = None,
        commit_sink: CommitSink | None = None,
        delete_source: DeleteSource | None = None,
    ) -> _TransferTicket:
        device_id, generation = _handle_identity(handle)
        resolved_slot_id = slot_id or new_uuid7()
        if resolved_slot_id.version != 7:
            raise ValueError("transfer slot id must be UUIDv7")
        token = secrets.token_urlsafe(32)
        loop = asyncio.get_running_loop()
        completion: asyncio.Future[TransferResult] = loop.create_future()
        completion.add_done_callback(_consume_future_exception)
        ticket = _TransferTicket(
            ticket=token,
            slot_id=resolved_slot_id,
            handle=handle,
            route=route,
            device_id=device_id,
            generation=generation,
            user_id=user_id,
            direction=direction,
            purpose=purpose,
            src_path=src_path,
            dst_path=dst_path,
            total_bytes=total_bytes,
            sha256=sha256,
            mode=mode,
            lease=lease,
            directory_child=directory_child,
            completion=completion,
            source=source,
            source_etag=source_etag,
            sink_factory=sink_factory,
            commit_sink=commit_sink,
            delete_source=delete_source,
        )
        async with self._lock:
            self._tickets[token] = ticket
        return ticket

    async def _abort_ticket(self, ticket: _TransferTicket, error: BaseException) -> None:
        ticket.cancelled.set()
        ticket.connected.set()
        if ticket.source_factory_task is not None and not ticket.source_factory_task.done():
            ticket.source_factory_task.cancel()
        if ticket.sink_factory_task is not None and not ticket.sink_factory_task.done():
            ticket.sink_factory_task.cancel()
        if not ticket.completion.done():
            if isinstance(error, asyncio.CancelledError):
                ticket.completion.cancel()
            else:
                ticket.completion.set_exception(error)
        await self._cleanup_ticket(ticket)

    async def _cleanup_ticket(self, ticket: _TransferTicket) -> None:
        async with self._lock:
            self._tickets.pop(ticket.ticket, None)
            lease = ticket.lease
            ticket.lease = None
            source = ticket.source if not ticket.source_closed else None
            ticket.source_closed = True
            sink = ticket.sink if not ticket.sink_closed else None
            ticket.sink_closed = True
        if source is not None:
            await self._close_source_safely(source)
        if sink is not None:
            await self._abort_sink_safely(sink)
        if lease is not None:
            await self._close_lease_safely(lease)

    async def _resolve_lease(
        self,
        *,
        user_id: UUID,
        slot_id: UUID | None,
        operation_lease: TransferLease | None,
    ) -> TransferLease | None:
        if operation_lease is None:
            return await self._admission.acquire(user_id)
        if slot_id is None:
            raise ValueError("already-admitted transfer requires a slot id")
        operation_lease.validate(self._admission, user_id=user_id, slot_id=slot_id)
        return None

    async def _prepare_source(
        self,
        ticket: _TransferTicket,
        source_factory: SourceFactory,
    ) -> TransferSource:
        async def _call() -> TransferSource:
            return await source_factory()

        task: asyncio.Task[TransferSource] = asyncio.create_task(_call())
        ticket.source_factory_task = task
        try:
            async with asyncio.timeout(self._idle_timeout_seconds):
                return await task
        except asyncio.CancelledError:
            if ticket.fenced:
                if not task.done():
                    task.cancel()
                self._track_cleanup(self._drain_abandoned_source(task))
                raise TransferUnavailableError(
                    "device route was unavailable before send"
                ) from None
            if not task.done():
                task.cancel()
            self._track_cleanup(self._drain_abandoned_source(task))
            raise
        except BaseException:
            if not task.done():
                task.cancel()
            self._track_cleanup(self._drain_abandoned_source(task))
            raise
        finally:
            ticket.source_factory_task = None

    async def _drain_abandoned_source(self, task: asyncio.Task[TransferSource]) -> None:
        try:
            source = await task
        except BaseException:
            return
        await self._close_source_safely(source)

    def _track_cleanup(self, coro: Any) -> None:
        task: asyncio.Task[None] = asyncio.create_task(coro)
        self._cleanup_tasks.add(task)
        task.add_done_callback(self._cleanup_tasks.discard)

    @staticmethod
    async def _close_source_safely(source: TransferSource) -> None:
        try:
            await await_future_cancellation_safe(asyncio.create_task(source.aclose()))
        except BaseException:
            pass

    @staticmethod
    async def _abort_sink_safely(sink: TransferSink) -> None:
        try:
            await await_future_cancellation_safe(asyncio.create_task(sink.abort()))
        except BaseException:
            pass

    @staticmethod
    async def _close_lease_safely(lease: TransferLease) -> None:
        try:
            await await_future_cancellation_safe(asyncio.create_task(lease.aclose()))
        except BaseException:
            pass

    @staticmethod
    async def _delete_temp_object_safely(storage: ObjectStorage, temp_key: str) -> None:
        async def _delete() -> None:
            try:
                await storage.delete(temp_key)
            except Exception:
                pass

        try:
            await await_future_cancellation_safe(asyncio.create_task(_delete()))
        except BaseException:
            pass


def _consume_future_exception(future: asyncio.Future[Any]) -> None:
    if not future.cancelled():
        try:
            future.exception()
        except BaseException:
            pass


__all__ = [
    "TRANSFER_TIMEOUT_CODE",
    "TransferManager",
]
