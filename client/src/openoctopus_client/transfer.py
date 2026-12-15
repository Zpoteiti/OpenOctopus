"""HTTP-streaming client-side file transfer manager."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import mimetypes
import os
import secrets
import stat
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol
from uuid import UUID

import httpx

from openoctopus_client.protocol import ProtocolError, TransferTicket
from openoctopus_client.tools.common import ToolFailure
from openoctopus_client.tools.fingerprints import opaque_stat_fingerprint
from openoctopus_client.tools.locks import PathLockBusyError, PathLocks
from openoctopus_client.tools.paths import WorkspacePaths
from openoctopus_client.transfer_admission import (
    LOCAL_TRANSFER_CAPACITY,
    LocalTransferAdmission,
    LocalTransferDrainRegistry,
    LocalTransferLease,
)

MAX_ACTIVE_TRANSFER_SLOTS = LOCAL_TRANSFER_CAPACITY
TRANSFER_CHUNK_BYTES = 64 * 1024
TRANSFER_IDLE_TIMEOUT_SECONDS = 30.0
_TO_THREAD_CANCEL_GRACE_SECONDS = 0.1
_SEEN_TICKETS_MAX = 4096


class TransferProtocolError(ProtocolError):
    """A transfer ticket violated slot or state rules."""


class TransferOperationError(RuntimeError):
    """A local transfer operation failed with a stable client-facing code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class _SourceChildAuthorization(Protocol):
    directory_operation_id: UUID
    relative_path: str
    fingerprint: str


class _DestinationChildAuthorization(Protocol):
    directory_operation_id: UUID
    relative_path: str
    destination_path: Path
    expected_size: int


class DirectoryTransferHooks(Protocol):
    def claims_source_transfer(self, transfer_uuid: UUID) -> bool: ...

    def claims_destination_transfer(self, transfer_uuid: UUID) -> bool: ...

    async def consume_source_authorization(
        self, transfer_uuid: UUID, source_path: Path
    ) -> _SourceChildAuthorization: ...

    async def report_source_child_progress(
        self, transfer_uuid: UUID, *, byte_count: int = 0
    ) -> None: ...

    async def complete_source_authorization(
        self, transfer_uuid: UUID, *, success: bool
    ) -> None: ...

    async def consume_destination_authorization(
        self, transfer_uuid: UUID
    ) -> _DestinationChildAuthorization: ...

    def validate_destination_child_parent(self, transfer_uuid: UUID) -> None: ...

    async def report_destination_child_progress(
        self, transfer_uuid: UUID, *, byte_count: int = 0
    ) -> None: ...

    async def complete_destination_authorization(
        self, transfer_uuid: UUID, *, success: bool
    ) -> None: ...

    async def record_destination_commit(
        self,
        directory_operation_id: UUID,
        transfer_uuid: UUID,
        *,
        relative_path: str,
        destination_fingerprint: str,
        verified_size: int,
        verified_sha256: str,
    ) -> None: ...


@dataclass(frozen=True)
class TransferConfigSnapshot:
    """The immutable local policy captured when a transfer ticket starts."""

    workspace_path: Path
    restrict_to_workspace: bool
    ssrf_denylist: tuple[str, ...] = ()
    device_name: str = ""

    @classmethod
    def from_values(
        cls,
        workspace_path: Path,
        *,
        restrict_to_workspace: bool,
        ssrf_denylist: list[str] | tuple[str, ...] = (),
        device_name: str = "",
    ) -> TransferConfigSnapshot:
        return cls(
            workspace_path=workspace_path,
            restrict_to_workspace=restrict_to_workspace,
            ssrf_denylist=tuple(ssrf_denylist),
            device_name=device_name,
        )


@dataclass(frozen=True)
class _DestinationReservation:
    initial_fingerprint: str | None
    created: bool
    temporary: Path


@dataclass
class _TicketSlot:
    slot_id: UUID
    ticket: TransferTicket
    role: Literal["sender", "receiver"]
    snapshot: TransferConfigSnapshot
    lease: LocalTransferLease | None = None
    directory_manager: DirectoryTransferHooks | None = None
    directory_source: _SourceChildAuthorization | None = None
    directory_destination: _DestinationChildAuthorization | None = None
    directory_success: bool = False
    directory_completion_reported: bool = False
    task: asyncio.Task[None] | None = None
    cleanup_task: asyncio.Task[None] | None = None
    destination: Path | None = None
    destination_paths: WorkspacePaths | None = None
    destination_initial_fingerprint: str | None = None
    destination_created: bool | None = None
    temporary: Path | None = None
    temporary_identity: tuple[int, int, int, int, int] | None = None
    destination_handle: Any | None = None
    source_fd: int | None = None
    lock_stack: contextlib.AsyncExitStack | None = None
    abandoned_drains: set[asyncio.Task[None]] = field(default_factory=set)
    received_bytes: int = 0
    committed: bool = False


class TransferManager:
    """Bounded HTTP-streaming client transfer worker.

    Each server-issued :class:`TransferTicket` streams directly over
    ``/api/device-transfers/{ticket}`` using a shared pooled ``httpx.AsyncClient``
    without touching the WebSocket control plane.
    """

    def __init__(
        self,
        workspace: Path | TransferConfigSnapshot,
        *,
        server_url: str,
        token: str,
        http_client: httpx.AsyncClient | None = None,
        restrict_to_workspace: bool = True,
        ssrf_denylist: list[str] | tuple[str, ...] = (),
        device_name: str = "",
        path_locks: PathLocks | None = None,
        admission: LocalTransferAdmission | None = None,
        drain_registry: LocalTransferDrainRegistry | None = None,
        directory_managers: Callable[[], Iterable[DirectoryTransferHooks]] | None = None,
        idle_timeout_seconds: float = TRANSFER_IDLE_TIMEOUT_SECONDS,
    ) -> None:
        if isinstance(workspace, TransferConfigSnapshot):
            snapshot = workspace
        else:
            snapshot = TransferConfigSnapshot.from_values(
                workspace,
                restrict_to_workspace=restrict_to_workspace,
                ssrf_denylist=ssrf_denylist,
                device_name=device_name,
            )
        self._snapshot = snapshot
        self._server_url = server_url.rstrip("/")
        self._token = token
        self._idle_timeout = max(0.1, idle_timeout_seconds)
        self._owns_http = http_client is None
        self._http = http_client or httpx.AsyncClient(
            base_url=self._server_url,
            timeout=httpx.Timeout(
                connect=10.0,
                read=self._idle_timeout,
                write=self._idle_timeout,
                pool=10.0,
            ),
            limits=httpx.Limits(
                max_connections=MAX_ACTIVE_TRANSFER_SLOTS * 2 + 4,
                max_keepalive_connections=MAX_ACTIVE_TRANSFER_SLOTS * 2,
            ),
        )
        self._locks = path_locks or PathLocks()
        self._admission = admission or LocalTransferAdmission(capacity=MAX_ACTIVE_TRANSFER_SLOTS)
        self._drains = drain_registry or LocalTransferDrainRegistry()
        self._directory_managers = directory_managers or (lambda: ())
        self._slots: dict[UUID, _TicketSlot] = {}
        self._seen_slot_ids: dict[UUID, None] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._blocking_tasks: set[asyncio.Task[Any]] = set()
        self._closed = False

    @property
    def active_count(self) -> int:
        return len(self._slots)

    @property
    def active_slot_ids(self) -> frozenset[UUID]:
        return frozenset(self._slots)

    @property
    def path_locks(self) -> PathLocks:
        return self._locks

    def update_config(self, snapshot: TransferConfigSnapshot) -> None:
        """Install policy for future tickets; active transfers keep their snapshot."""
        if self._closed:
            return
        self._snapshot = snapshot

    async def handle_ticket(
        self,
        ticket: TransferTicket,
        *,
        start_snapshot: TransferConfigSnapshot | None = None,
    ) -> None:
        if self._closed:
            raise TransferProtocolError("Transfer manager is closed")
        is_sender = ticket.direction == "client_to_server"
        directory_manager = self._claim_directory_manager(ticket.id, source=is_sender)
        if ticket.id in self._slots or ticket.id in self._seen_slot_ids:
            if directory_manager is not None:
                self._spawn(
                    self._report_abort(ticket.ticket, "workspace_transfer_integrity_failed")
                )
                return
            raise TransferProtocolError("Transfer slot ID is already active or closed")

        lease = self._admission.try_acquire()
        if lease is None:
            self._remember_seen(ticket.id)
            self._spawn(self._report_abort(ticket.ticket, "tool_device_busy"))
            return

        slot = _TicketSlot(
            slot_id=ticket.id,
            ticket=ticket,
            role="sender" if is_sender else "receiver",
            snapshot=start_snapshot or self._snapshot,
            lease=lease,
            directory_manager=directory_manager,
        )
        self._slots[ticket.id] = slot
        coro = self._upload_ticket(slot) if is_sender else self._download_ticket(slot)
        slot.task = self._spawn(coro)

    def reject_busy_start(self, ticket: TransferTicket) -> None:
        """Reject a bounded config-ordered ticket queue overflow."""
        if self._closed:
            raise TransferProtocolError("Transfer manager is closed")
        if ticket.id in self._slots or ticket.id in self._seen_slot_ids:
            raise TransferProtocolError("Transfer slot ID is already active or closed")
        self._remember_seen(ticket.id)
        self._spawn(self._report_abort(ticket.ticket, "tool_device_busy"))

    async def shutdown(self, *, code: str = "peer_disconnected") -> None:
        if self._closed:
            return
        self._closed = True
        slots = list(self._slots.values())
        cleanup_tasks = {
            slot.cleanup_task for slot in slots if slot.cleanup_task is not None
        }
        abort_coros = [
            self._report_abort(slot.ticket.ticket, code)
            for slot in slots
            if not slot.committed
        ]
        # Notify the server of verified pre-commit shutdown BEFORE cancelling
        # the in-flight HTTP GET/PUT streams, so the server records the exact
        # pre-commit code (e.g. tool_device_unreachable) rather than an
        # ambiguous mid-stream disconnect.
        if abort_coros:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    asyncio.gather(*abort_coros, return_exceptions=True),
                    timeout=min(2.0, self._idle_timeout),
                )
        for slot in slots:
            if slot.task is not None and slot.task not in cleanup_tasks:
                slot.task.cancel()
        worker_tasks = tuple(task for task in self._tasks if task not in cleanup_tasks)
        if worker_tasks:
            await asyncio.gather(*worker_tasks, return_exceptions=True)
        if cleanup_tasks:
            await asyncio.gather(
                *(asyncio.shield(task) for task in cleanup_tasks),
                return_exceptions=True,
            )
        if self._blocking_tasks:
            await asyncio.wait(tuple(self._blocking_tasks), timeout=_TO_THREAD_CANCEL_GRACE_SECONDS)
        for slot in list(self._slots.values()):
            await self._cleanup_slot(slot)
        if self._owns_http:
            await self._http.aclose()

    async def close(self) -> None:
        await self.shutdown()

    # ------------------------------------------------------------------
    # Client -> Server HTTP Streaming PUT
    # ------------------------------------------------------------------

    async def _upload_ticket(self, slot: _TicketSlot) -> None:
        ticket = slot.ticket
        assert ticket.src_path is not None
        fd: int | None = None
        stream_error: TransferOperationError | None = None
        try:
            try:
                source = await self._run_filesystem(
                    slot,
                    _resolve_source,
                    slot.snapshot,
                    ticket.src_path,
                )
                if slot.directory_manager is not None:
                    slot.directory_source = (
                        await slot.directory_manager.consume_source_authorization(
                            slot.slot_id, source
                        )
                    )
            except ToolFailure as exc:
                raise TransferOperationError(exc.code, "Source path is unavailable") from exc

            source_lock = contextlib.AsyncExitStack()
            slot.lock_stack = source_lock
            try:
                await source_lock.enter_async_context(
                    self._locks.hold(
                        str(source),
                        owner=(
                            slot.directory_source.directory_operation_id
                            if slot.directory_source is not None
                            else None
                        ),
                    )
                )
            except PathLockBusyError as exc:
                raise TransferOperationError(
                    "workspace_transfer_busy", "Source subtree is reserved"
                ) from exc

            fd, initial = await self._run_filesystem(
                slot,
                _open_source,
                source,
                on_abandoned=_close_open_source_result,
            )
            slot.source_fd = fd
            fingerprint = _fingerprint_from_identity(initial)
            if (
                slot.directory_source is not None
                and fingerprint != slot.directory_source.fingerprint
            ):
                raise TransferOperationError(
                    "workspace_file_changed", "Source changed after directory manifest"
                )

            declared_size = initial[2]
            headers: dict[str, str] = {
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/octet-stream",
                "X-Transfer-Size": str(declared_size),
            }
            if ticket.purpose in {"file_transfer", "http_relay"}:
                headers["X-Transfer-Etag"] = fingerprint
            if ticket.purpose == "http_relay":
                guessed_mime, _ = mimetypes.guess_type(ticket.src_path)
                if guessed_mime:
                    headers["X-Transfer-Mime"] = guessed_mime

            hasher = hashlib.sha256()
            bytes_sent = 0

            async def body_stream() -> AsyncIterator[bytes]:
                nonlocal bytes_sent, fd, stream_error
                assert fd is not None
                while True:
                    chunk = await self._run_filesystem(slot, os.read, fd, TRANSFER_CHUNK_BYTES)
                    if not chunk:
                        break
                    hasher.update(chunk)
                    bytes_sent += len(chunk)
                    if bytes_sent > declared_size:
                        stream_error = TransferOperationError(
                            "workspace_file_changed", "Source grew during transfer"
                        )
                        raise stream_error
                    if slot.directory_manager is not None:
                        await slot.directory_manager.report_source_child_progress(
                            slot.slot_id, byte_count=len(chunk)
                        )
                    yield chunk
                if bytes_sent != declared_size or not await self._run_filesystem(
                    slot, _source_unchanged, source, fd, initial
                ):
                    stream_error = TransferOperationError(
                        "workspace_file_changed", "Source changed during transfer"
                    )
                    raise stream_error
                # Release fd, local path lock, directory source authorization,
                # and local transfer admission BEFORE signaling HTTP EOF.
                # Because HTTP and WS run on independent TCP connections, the
                # server can immediately issue move-mode delete_file or the
                # next directory child over WS as soon as it sees HTTP EOF.
                fd_to_close = fd
                fd = None
                slot.source_fd = None
                with contextlib.suppress(OSError):
                    await self._run_filesystem(slot, os.close, fd_to_close)
                if slot.lock_stack is not None:
                    lock_to_close = slot.lock_stack
                    slot.lock_stack = None
                    await lock_to_close.aclose()
                slot.directory_success = True
                await self._complete_directory_child(slot)
                slot.committed = True
                self._retire_slot(slot)
                if slot.lease is not None:
                    lease_to_release = slot.lease
                    slot.lease = None
                    lease_to_release.release()

            response = await self._http.put(
                f"/api/device-transfers/{ticket.ticket}",
                headers=headers,
                content=body_stream(),
            )
            if response.status_code != 200:
                return
            payload = response.json()
            if (
                payload.get("bytes_transferred") != bytes_sent
                or payload.get("sha256") != hasher.hexdigest()
            ):
                raise TransferOperationError(
                    "workspace_transfer_integrity_failed",
                    "Server upload confirmation mismatched",
                )
            slot.directory_success = True
        except asyncio.CancelledError:
            raise
        except TransferOperationError as exc:
            await self._report_abort(ticket.ticket, exc.code, exc.message)
        except (httpx.TimeoutException, TimeoutError):
            code = stream_error.code if stream_error is not None else "workspace_transfer_timeout"
            await self._report_abort(ticket.ticket, code)
        except httpx.HTTPError:
            if stream_error is not None:
                await self._report_abort(ticket.ticket, stream_error.code, stream_error.message)
        except OSError:
            await self._report_abort(ticket.ticket, "workspace_storage_unavailable")
        except Exception as exc:
            if stream_error is not None:
                await self._report_abort(ticket.ticket, stream_error.code, stream_error.message)
            else:
                raw_code: object = getattr(exc, "code", None)
                code = (
                    raw_code
                    if isinstance(raw_code, str) and raw_code
                    else "workspace_invalid_request"
                )
                await self._report_abort(ticket.ticket, code)
        finally:
            if fd is not None and not _has_pending_drains(slot):
                with contextlib.suppress(OSError):
                    await self._run_filesystem(slot, os.close, fd)
                slot.source_fd = None
            await self._cleanup_slot(slot)

    # ------------------------------------------------------------------
    # Server -> Client HTTP Streaming GET + Commit
    # ------------------------------------------------------------------

    async def _download_ticket(self, slot: _TicketSlot) -> None:
        ticket = slot.ticket
        file_handle = None
        committed = False
        try:
            await self._reserve_destination(slot)
            assert slot.destination is not None
            assert slot.destination_paths is not None
            assert slot.temporary is not None
            assert ticket.dst_path is not None

            try:
                destination_unchanged = await self._run_filesystem(
                    slot,
                    _destination_parent_unchanged,
                    slot.destination_paths,
                    ticket.dst_path,
                    slot.destination,
                )
            except ToolFailure as exc:
                raise TransferOperationError(
                    exc.code, exc.args[0] if exc.args else exc.code
                ) from exc
            if not destination_unchanged:
                raise TransferOperationError(
                    "workspace_file_changed", "Destination parent changed during transfer"
                )

            file_handle, slot.temporary_identity = await self._run_filesystem(
                slot,
                _open_temp,
                slot.temporary,
                on_abandoned=_close_open_temp_result,
            )
            slot.destination_handle = file_handle

            hasher = hashlib.sha256()
            headers = {"Authorization": f"Bearer {self._token}"}
            async with self._http.stream(
                "GET",
                f"/api/device-transfers/{ticket.ticket}",
                headers=headers,
            ) as response:
                if response.status_code != 200:
                    raise TransferOperationError(
                        "workspace_storage_unavailable",
                        f"Server download stream rejected with HTTP {response.status_code}",
                    )
                chunk_iter = aiter(response.aiter_bytes(chunk_size=TRANSFER_CHUNK_BYTES))
                while True:
                    try:
                        async with asyncio.timeout(self._idle_timeout):
                            chunk = await anext(chunk_iter)
                    except StopAsyncIteration:
                        break
                    except TimeoutError as exc:
                        raise TransferOperationError(
                            "workspace_transfer_timeout", "Transfer made no progress"
                        ) from exc
                    if not chunk:
                        continue
                    if (
                        ticket.total_bytes is not None
                        and slot.received_bytes + len(chunk) > ticket.total_bytes
                    ):
                        raise TransferOperationError(
                            "workspace_transfer_integrity_failed",
                            "Transfer sent more bytes than declared",
                        )
                    await self._run_filesystem(slot, file_handle.write, chunk)
                    slot.received_bytes += len(chunk)
                    hasher.update(chunk)
                    if slot.directory_manager is not None:
                        await slot.directory_manager.report_destination_child_progress(
                            slot.slot_id, byte_count=len(chunk)
                        )

            await asyncio.wait_for(
                self._run_filesystem(slot, file_handle.flush), self._idle_timeout
            )
            await asyncio.wait_for(
                self._run_filesystem(slot, os.fsync, file_handle.fileno()),
                self._idle_timeout,
            )
            open_identity = _identity(
                await self._run_filesystem(slot, os.fstat, file_handle.fileno())
            )
            await self._run_filesystem(slot, file_handle.close)
            file_handle = None
            slot.destination_handle = None

            digest = hasher.hexdigest()
            slot.temporary_identity = await self._run_filesystem(
                slot,
                _identity_after_close,
                slot.temporary,
                open_identity,
                slot.received_bytes,
                digest,
            )
            if ticket.total_bytes is not None and slot.received_bytes != ticket.total_bytes:
                raise TransferOperationError(
                    "workspace_transfer_integrity_failed",
                    "Transfer length mismatch",
                )
            if ticket.sha256 is not None and ticket.sha256 != digest:
                raise TransferOperationError(
                    "workspace_transfer_integrity_failed",
                    "Transfer checksum mismatch",
                )

            try:
                destination_unchanged = await self._run_filesystem(
                    slot,
                    _destination_parent_unchanged,
                    slot.destination_paths,
                    ticket.dst_path,
                    slot.destination,
                )
            except ToolFailure as exc:
                raise TransferOperationError(
                    exc.code, exc.args[0] if exc.args else exc.code
                ) from exc
            if not destination_unchanged:
                raise TransferOperationError(
                    "workspace_file_changed", "Destination parent changed during transfer"
                )
            if not await self._run_filesystem(
                slot, _temporary_unchanged, slot.temporary, slot.temporary_identity
            ):
                raise TransferOperationError(
                    "workspace_file_changed", "Temporary destination changed during transfer"
                )
            current_fingerprint = await self._run_filesystem(
                slot, _stat_fingerprint, slot.destination
            )

            commit_etag: str | None = None
            commit_created: bool | None = None
            if slot.directory_destination is not None:
                if current_fingerprint is not None:
                    raise TransferOperationError(
                        "workspace_file_changed", "Destination changed during transfer"
                    )
                commit_etag = await self._commit_directory_destination_cancellation_safe(
                    slot, digest
                )
                commit_created = True
                committed = True
            elif ticket.purpose == "workspace_upload":
                if current_fingerprint != slot.destination_initial_fingerprint:
                    raise TransferOperationError(
                        "workspace_file_changed", "Destination changed during transfer"
                    )
                await self._run_filesystem(
                    slot,
                    _commit_replace,
                    slot.temporary,
                    slot.destination,
                    slot.temporary_identity,
                )
                slot.temporary = None
                committed = True
                committed_etag = await self._run_filesystem(
                    slot, _stat_fingerprint, slot.destination
                )
                if committed_etag is None or slot.destination_created is None:
                    raise TransferOperationError(
                        "workspace_storage_unavailable", "Committed destination is unavailable"
                    )
                commit_etag = committed_etag
                commit_created = slot.destination_created
            else:
                if current_fingerprint is not None:
                    raise TransferOperationError(
                        "workspace_file_changed", "Destination changed during transfer"
                    )
                await self._run_filesystem(
                    slot,
                    _commit_no_replace,
                    slot.temporary,
                    slot.destination,
                    slot.temporary_identity,
                )
                slot.temporary = None
                committed = True

            slot.committed = True
            # Release local path lock and admission permit BEFORE POST /commit
            # so that as soon as the server observes commit and schedules the
            # next WS transfer/directory command, this client slot is already free.
            if slot.lock_stack is not None:
                lock_to_close = slot.lock_stack
                slot.lock_stack = None
                await lock_to_close.aclose()
            self._retire_slot(slot)
            if slot.lease is not None:
                lease_to_release = slot.lease
                slot.lease = None
                lease_to_release.release()

            commit_body: dict[str, Any] = {
                "bytes_transferred": slot.received_bytes,
                "sha256": digest,
            }
            if commit_etag is not None:
                commit_body["etag"] = commit_etag
            if commit_created is not None:
                commit_body["created"] = commit_created
            await self._http.post(
                f"/api/device-transfers/{ticket.ticket}/commit",
                headers={"Authorization": f"Bearer {self._token}"},
                json=commit_body,
            )
        except asyncio.CancelledError:
            raise
        except TransferOperationError as exc:
            if not committed:
                await self._report_abort(ticket.ticket, exc.code, exc.message)
        except (httpx.TimeoutException, TimeoutError):
            if not committed:
                await self._report_abort(ticket.ticket, "workspace_transfer_timeout")
        except httpx.HTTPError:
            if not committed:
                await self._report_abort(ticket.ticket, "workspace_transfer_integrity_failed")
        except (OSError, ValueError, TypeError):
            if not committed:
                await self._report_abort(ticket.ticket, "workspace_storage_unavailable")
        finally:
            if file_handle is not None and not _has_pending_drains(slot):
                with contextlib.suppress(OSError):
                    await self._run_filesystem(slot, file_handle.close)
                slot.destination_handle = None
            await self._cleanup_slot(slot)

    async def _reserve_destination(self, slot: _TicketSlot) -> None:
        ticket = slot.ticket
        if ticket.dst_path is None:
            raise TransferOperationError(
                "workspace_invalid_request", "Transfer destination is missing"
            )
        try:
            if slot.directory_manager is not None:
                slot.directory_destination = (
                    await slot.directory_manager.consume_destination_authorization(slot.slot_id)
                )
                if ticket.total_bytes != slot.directory_destination.expected_size:
                    raise TransferOperationError(
                        "workspace_transfer_integrity_failed",
                        "Transfer size does not match directory manifest",
                    )
            paths, destination = await self._run_filesystem(
                slot,
                _resolve_destination,
                slot.snapshot,
                ticket.dst_path,
            )
            if (
                slot.directory_destination is not None
                and destination != slot.directory_destination.destination_path
            ):
                raise TransferOperationError(
                    "workspace_transfer_integrity_failed",
                    "Authorized destination path does not match",
                )
        except ToolFailure as exc:
            raise TransferOperationError(exc.code, exc.args[0] if exc.args else exc.code) from exc
        except OSError as exc:
            raise TransferOperationError(
                "workspace_permission_denied", "Destination is unavailable"
            ) from exc

        stack = contextlib.AsyncExitStack()
        slot.lock_stack = stack
        try:
            await stack.enter_async_context(
                self._locks.hold(
                    str(destination),
                    owner=(
                        slot.directory_destination.directory_operation_id
                        if slot.directory_destination is not None
                        else None
                    ),
                )
            )
        except PathLockBusyError as exc:
            raise TransferOperationError(
                "workspace_transfer_busy", "Destination subtree is reserved"
            ) from exc

        slot.destination = destination
        slot.destination_paths = paths
        try:
            if slot.directory_manager is not None:
                await self._run_filesystem(
                    slot,
                    slot.directory_manager.validate_destination_child_parent,
                    slot.slot_id,
                )
            reservation = await self._run_filesystem(
                slot,
                _prepare_destination,
                paths,
                destination,
                ticket.purpose,
                ticket.if_match,
                ticket.if_none_match,
                slot.directory_destination is None,
                on_abandoned=_discard_destination_reservation,
            )
            slot.destination_initial_fingerprint = reservation.initial_fingerprint
            slot.destination_created = reservation.created
            slot.temporary = reservation.temporary
        except TransferOperationError:
            await stack.aclose()
            slot.lock_stack = None
            raise
        except (OSError, ToolFailure) as exc:
            await stack.aclose()
            slot.lock_stack = None
            code = exc.code if isinstance(exc, ToolFailure) else "workspace_permission_denied"
            raise TransferOperationError(code, "Destination is unavailable") from exc
        except BaseException:
            await stack.aclose()
            slot.lock_stack = None
            raise

    async def _commit_directory_destination_cancellation_safe(
        self,
        slot: _TicketSlot,
        digest: str,
    ) -> str:
        commit = asyncio.create_task(self._commit_directory_destination(slot, digest))
        cancelled = False
        while True:
            try:
                committed_etag = await asyncio.shield(commit)
            except asyncio.CancelledError:
                cancelled = True
                continue
            except BaseException:
                if cancelled:
                    raise asyncio.CancelledError from None
                raise
            if cancelled:
                raise asyncio.CancelledError
            return committed_etag

    async def _commit_directory_destination(self, slot: _TicketSlot, digest: str) -> str:
        assert slot.temporary is not None and slot.destination is not None
        assert slot.directory_destination is not None and slot.directory_manager is not None
        await self._run_filesystem(
            slot,
            _commit_directory_no_replace,
            slot.temporary,
            slot.destination,
            slot.temporary_identity,
        )
        slot.temporary = None
        if slot.temporary_identity is None or slot.destination_created is not True:
            raise TransferOperationError(
                "workspace_storage_unavailable", "Committed destination is unavailable"
            )
        committed_etag = _fingerprint_from_identity(slot.temporary_identity)
        await slot.directory_manager.record_destination_commit(
            slot.directory_destination.directory_operation_id,
            slot.slot_id,
            relative_path=slot.directory_destination.relative_path,
            destination_fingerprint=committed_etag,
            verified_size=slot.received_bytes,
            verified_sha256=digest,
        )
        slot.directory_success = True
        slot.directory_completion_reported = True
        return committed_etag

    # ------------------------------------------------------------------
    # Helpers & Resource Cleanup
    # ------------------------------------------------------------------

    async def _report_abort(
        self,
        ticket_token: str,
        code: str,
        message: str | None = None,
    ) -> None:
        body: dict[str, Any] = {"code": code}
        if message:
            body["message"] = message[:4096]
        with contextlib.suppress(Exception):
            await asyncio.wait_for(
                self._http.post(
                    f"/api/device-transfers/{ticket_token}/abort",
                    headers={"Authorization": f"Bearer {self._token}"},
                    json=body,
                ),
                timeout=min(5.0, self._idle_timeout),
            )

    def _claim_directory_manager(
        self, transfer_uuid: UUID, *, source: bool
    ) -> DirectoryTransferHooks | None:
        matches = [
            manager
            for manager in self._directory_managers()
            if (
                manager.claims_source_transfer(transfer_uuid)
                if source
                else manager.claims_destination_transfer(transfer_uuid)
            )
        ]
        if len(matches) > 1:
            raise TransferProtocolError("Directory child authorization is ambiguous")
        return matches[0] if matches else None

    def _remember_seen(self, slot_id: UUID) -> None:
        self._seen_slot_ids[slot_id] = None
        while len(self._seen_slot_ids) > _SEEN_TICKETS_MAX:
            self._seen_slot_ids.pop(next(iter(self._seen_slot_ids)))

    def _spawn(self, coroutine: Any) -> asyncio.Task[None]:
        task: asyncio.Task[None] = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if not task.cancelled():
            with contextlib.suppress(BaseException):
                task.exception()

    async def _run_filesystem(
        self,
        slot: _TicketSlot,
        function: Any,
        *args: Any,
        on_abandoned: Callable[[Any], Any] | None = None,
    ) -> Any:
        return await _to_thread_safely(
            function,
            *args,
            tracker=self._blocking_tasks,
            on_abandoned=on_abandoned,
            abandoned_drains=slot.abandoned_drains,
        )

    def _retire_slot(self, slot: _TicketSlot) -> None:
        if self._slots.get(slot.slot_id) is not slot:
            return
        self._slots.pop(slot.slot_id)
        self._remember_seen(slot.slot_id)

    async def _cleanup_slot(self, slot: _TicketSlot) -> None:
        if slot.cleanup_task is not None:
            return
        current_cleanup = asyncio.current_task()
        assert current_cleanup is not None
        slot.cleanup_task = current_cleanup
        lease = slot.lease
        slot.lease = None
        drains = tuple(task for task in slot.abandoned_drains if not task.done())
        if drains:
            self._retire_slot(slot)
            cleanup = asyncio.create_task(self._drain_slot_resources(slot, drains))
            slot.cleanup_task = cleanup
            if lease is not None:
                self._drains.adopt(lease, (cleanup,), owner=self)
            else:
                self._drains.retain(cleanup, owner=self)
            return
        try:
            await self._cleanup_slot_resources(slot)
            await self._complete_directory_child(slot)
        finally:
            self._retire_slot(slot)
            if lease is not None:
                lease.release()

    @staticmethod
    async def _complete_directory_child(slot: _TicketSlot) -> None:
        manager = slot.directory_manager
        if manager is None or slot.directory_completion_reported:
            return
        if slot.directory_source is not None:
            completion = asyncio.create_task(
                manager.complete_source_authorization(slot.slot_id, success=slot.directory_success)
            )
        elif slot.directory_destination is not None:
            completion = asyncio.create_task(
                manager.complete_destination_authorization(slot.slot_id, success=False)
            )
        else:
            return
        slot.directory_completion_reported = True
        cancelled = False
        try:
            while True:
                try:
                    await asyncio.shield(completion)
                    break
                except asyncio.CancelledError:
                    cancelled = True
                    if completion.done():
                        break
            if not completion.cancelled():
                with contextlib.suppress(Exception):
                    completion.result()
        except Exception:
            pass
        finally:
            if not completion.done():
                completion.add_done_callback(_consume_thread_result)
        if cancelled:
            raise asyncio.CancelledError

    async def _drain_slot_resources(
        self,
        slot: _TicketSlot,
        drains: tuple[asyncio.Task[None], ...],
    ) -> None:
        await asyncio.gather(
            *(asyncio.shield(task) for task in drains),
            return_exceptions=True,
        )
        await self._cleanup_slot_resources(slot)
        await self._complete_directory_child(slot)

    @staticmethod
    async def _cleanup_slot_resources(slot: _TicketSlot) -> None:
        if slot.destination_handle is not None:
            with contextlib.suppress(OSError):
                await asyncio.to_thread(slot.destination_handle.close)
            slot.destination_handle = None
        if slot.source_fd is not None:
            with contextlib.suppress(OSError):
                await asyncio.to_thread(os.close, slot.source_fd)
            slot.source_fd = None
        if slot.temporary is not None:
            with contextlib.suppress(OSError):
                await asyncio.to_thread(slot.temporary.unlink)
            slot.temporary = None
        if slot.lock_stack is not None:
            await slot.lock_stack.aclose()
            slot.lock_stack = None


# ----------------------------------------------------------------------
# Hardened Local Filesystem Primitives
# ----------------------------------------------------------------------


def _resolve_destination(
    snapshot: TransferConfigSnapshot,
    dst_path: str,
) -> tuple[WorkspacePaths, Path]:
    paths = WorkspacePaths(
        snapshot.workspace_path,
        restrict_to_workspace=snapshot.restrict_to_workspace,
    )
    return paths, paths.resolve(dst_path, directory=None)


def _prepare_destination(
    paths: WorkspacePaths,
    destination: Path,
    purpose: str,
    if_match: str | None,
    if_none_match: bool | None,
    create_parents: bool = True,
) -> _DestinationReservation:
    initial_fingerprint = _stat_fingerprint(destination)
    if purpose == "workspace_upload":
        if if_match is not None and initial_fingerprint != if_match:
            raise TransferOperationError(
                "workspace_file_changed", "Destination does not match If-Match"
            )
        if if_none_match is True and initial_fingerprint is not None:
            raise TransferOperationError("workspace_file_changed", "Destination already exists")
    elif initial_fingerprint is not None:
        raise TransferOperationError("workspace_file_changed", "Destination already exists")
    if create_parents:
        paths.prepare_parent(destination)
    try:
        parent_info = destination.parent.stat(follow_symlinks=False)
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise TransferOperationError(
            "workspace_file_changed", "Destination parent changed"
        ) from exc
    if (
        stat.S_ISLNK(parent_info.st_mode)
        or bool(
            getattr(parent_info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        )
        or not stat.S_ISDIR(parent_info.st_mode)
    ):
        raise TransferOperationError(
            "workspace_file_changed" if not create_parents else "tool_not_a_directory",
            "Destination parent changed"
            if not create_parents
            else "Destination parent is not a directory",
        )
    try:
        temporary = _create_temp(destination.parent, destination.name)
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise TransferOperationError(
            "workspace_file_changed", "Destination parent changed"
        ) from exc
    return _DestinationReservation(
        initial_fingerprint=initial_fingerprint,
        created=initial_fingerprint is None,
        temporary=temporary,
    )


def _resolve_source(snapshot: TransferConfigSnapshot, src_path: str) -> Path:
    paths = WorkspacePaths(
        snapshot.workspace_path,
        restrict_to_workspace=snapshot.restrict_to_workspace,
    )
    return paths.resolve(src_path, directory=False)


def _destination_parent_unchanged(
    paths: WorkspacePaths,
    path: str,
    destination: Path,
) -> bool:
    return paths.resolve(path, directory=None) == destination and destination.parent.is_dir()


def _discard_destination_reservation(reservation: _DestinationReservation) -> None:
    with contextlib.suppress(OSError):
        reservation.temporary.unlink()


def _close_open_source_result(
    result: tuple[int, tuple[int, int, int, int, int]],
) -> None:
    with contextlib.suppress(OSError):
        os.close(result[0])


def _close_open_temp_result(
    result: tuple[Any, tuple[int, int, int, int, int]],
) -> None:
    with contextlib.suppress(BaseException):
        result[0].close()


def _lexists(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _create_temp(parent: Path, name: str) -> Path:
    for _ in range(16):
        candidate = parent / f".{name}.openoctopus-{secrets.token_hex(12)}.tmp"
        try:
            fd = os.open(
                candidate,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | int(getattr(os, "O_NOFOLLOW", 0)),
                0o600,
            )
            os.close(fd)
            return candidate
        except FileExistsError:
            continue
    raise TransferOperationError(
        "workspace_storage_unavailable", "Temporary destination unavailable"
    )


def _open_temp(path: Path) -> tuple[Any, tuple[int, int, int, int, int]]:
    flags = (
        os.O_WRONLY
        | os.O_TRUNC
        | int(getattr(os, "O_BINARY", 0))
        | int(getattr(os, "O_NOFOLLOW", 0))
    )
    fd: int | None = None
    try:
        fd = os.open(path, flags)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise TransferOperationError(
                "workspace_storage_unavailable", "Temporary destination is not a file"
            )
        handle = os.fdopen(fd, "wb")
        fd = None
        return handle, _identity(info)
    except TransferOperationError:
        raise
    except OSError as exc:
        raise TransferOperationError(
            "workspace_storage_unavailable", "Temporary destination is unavailable"
        ) from exc
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)


def _temporary_unchanged(path: Path, expected: tuple[int, int, int, int, int] | None) -> bool:
    if expected is None:
        return False
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and _identity(info) == expected


def _identity_after_close(
    path: Path,
    open_identity: tuple[int, int, int, int, int],
    expected_bytes: int,
    expected_sha256: str,
) -> tuple[int, int, int, int, int]:
    flags = (
        os.O_RDONLY
        | int(getattr(os, "O_BINARY", 0))
        | int(getattr(os, "O_NOFOLLOW", 0))
        | int(getattr(os, "O_NONBLOCK", 0))
    )
    fd: int | None = None
    try:
        path_before_info = os.lstat(path)
        path_before = _identity(path_before_info)
        if not stat.S_ISREG(path_before_info.st_mode) or path_before[:3] != open_identity[:3]:
            raise TransferOperationError(
                "workspace_file_changed", "Temporary destination changed during transfer"
            )

        fd = os.open(path, flags)
        handle_before_info = os.fstat(fd)
        handle_before = _identity(handle_before_info)
        if not stat.S_ISREG(handle_before_info.st_mode) or handle_before[:4] != path_before[:4]:
            raise TransferOperationError(
                "workspace_file_changed", "Temporary destination changed during transfer"
            )

        digest = hashlib.sha256()
        bytes_read = 0
        while chunk := os.read(fd, TRANSFER_CHUNK_BYTES):
            digest.update(chunk)
            bytes_read += len(chunk)

        handle_after_info = os.fstat(fd)
        path_after_info = os.lstat(path)
        handle_after = _identity(handle_after_info)
        path_after = _identity(path_after_info)
        if (
            not stat.S_ISREG(handle_after_info.st_mode)
            or not stat.S_ISREG(path_after_info.st_mode)
            or handle_after != handle_before
            or path_after != path_before
            or path_after[:4] != handle_after[:4]
            or bytes_read != expected_bytes
            or digest.hexdigest() != expected_sha256
        ):
            raise TransferOperationError(
                "workspace_file_changed", "Temporary destination changed during transfer"
            )
        return path_after
    except TransferOperationError:
        raise
    except OSError as exc:
        raise TransferOperationError(
            "workspace_file_changed", "Temporary destination changed during transfer"
        ) from exc
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)


def _commit_no_replace(
    temporary: Path,
    destination: Path,
    expected_identity: tuple[int, int, int, int, int] | None = None,
) -> None:
    if not _temporary_unchanged(temporary, expected_identity):
        raise TransferOperationError(
            "workspace_file_changed", "Temporary destination changed during transfer"
        )
    linked = False
    try:
        os.link(temporary, destination, follow_symlinks=False)
        linked = True
    except FileExistsError as exc:
        raise TransferOperationError(
            "workspace_file_changed", "Destination already exists"
        ) from exc
    finally:
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()
    if linked:
        _fsync_parent(destination.parent)


def _commit_directory_no_replace(
    temporary: Path,
    destination: Path,
    expected_identity: tuple[int, int, int, int, int] | None = None,
) -> None:
    if not _temporary_unchanged(temporary, expected_identity):
        raise TransferOperationError(
            "workspace_file_changed", "Temporary destination changed during transfer"
        )
    assert expected_identity is not None
    try:
        os.link(temporary, destination, follow_symlinks=False)
    except FileExistsError as exc:
        raise TransferOperationError(
            "workspace_file_changed", "Destination already exists"
        ) from exc

    published_identity: tuple[int, int, int, int, int] | None = None
    try:
        temporary_info = os.lstat(temporary)
        destination_info = os.lstat(destination)
        if (
            not stat.S_ISREG(temporary_info.st_mode)
            or not stat.S_ISREG(destination_info.st_mode)
            or _identity(temporary_info)[:4] != expected_identity[:4]
            or _identity(destination_info)[:4] != expected_identity[:4]
        ):
            raise TransferOperationError(
                "workspace_file_changed", "Published destination changed during transfer"
            )
        published_identity = _identity(destination_info)
        temporary.unlink()
        destination_info = os.lstat(destination)
        if (
            not stat.S_ISREG(destination_info.st_mode)
            or _identity(destination_info)[:4] != expected_identity[:4]
        ):
            raise TransferOperationError(
                "workspace_file_changed", "Published destination changed during transfer"
            )
        published_identity = _identity(destination_info)
        _fsync_parent_strict(destination.parent)
    except BaseException:
        if published_identity is not None and _unlink_regular_if_identity(
            destination,
            published_identity,
        ):
            with contextlib.suppress(OSError):
                _fsync_parent_strict(destination.parent)
        with contextlib.suppress(OSError):
            temporary.unlink()
        raise


def _unlink_regular_if_identity(
    destination: Path,
    expected_identity: tuple[int, int, int, int, int],
) -> bool:
    try:
        info = os.lstat(destination)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode) or _identity(info) != expected_identity:
        return False
    try:
        destination.unlink()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return not _lexists(destination)


def _commit_replace(
    temporary: Path,
    destination: Path,
    expected_identity: tuple[int, int, int, int, int] | None = None,
) -> None:
    if not _temporary_unchanged(temporary, expected_identity):
        raise TransferOperationError(
            "workspace_file_changed", "Temporary destination changed during transfer"
        )
    os.replace(temporary, destination)
    _fsync_parent(destination.parent)


def _fsync_parent(parent: Path) -> None:
    if os.name == "nt":
        return
    fd: int | None = None
    try:
        fd = os.open(parent, os.O_RDONLY | int(getattr(os, "O_DIRECTORY", 0)))
        os.fsync(fd)
    except OSError:
        return
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)


def _fsync_parent_strict(parent: Path) -> None:
    if os.name == "nt":
        return
    unsupported = {
        getattr(errno, name)
        for name in ("EINVAL", "ENOSYS", "ENOTSUP", "EOPNOTSUPP")
        if hasattr(errno, name)
    }
    fd: int | None = None
    try:
        try:
            fd = os.open(parent, os.O_RDONLY | int(getattr(os, "O_DIRECTORY", 0)))
        except OSError as exc:
            if exc.errno in unsupported:
                return
            raise
        try:
            os.fsync(fd)
        except OSError as exc:
            if exc.errno not in unsupported:
                raise
    finally:
        if fd is not None:
            os.close(fd)


def _open_source(path: Path) -> tuple[int, tuple[int, int, int, int, int]]:
    try:
        initial_info = os.lstat(path)
    except FileNotFoundError as exc:
        raise TransferOperationError("workspace_not_found", "Source file was not found") from exc
    except OSError as exc:
        raise TransferOperationError(
            "workspace_permission_denied", "Source file is unavailable"
        ) from exc
    if stat.S_ISLNK(initial_info.st_mode):
        raise TransferOperationError("workspace_symlink_escape", "Source path is a symbolic link")
    if not stat.S_ISREG(initial_info.st_mode):
        raise TransferOperationError("workspace_blocked_path", "Source is not a regular file")
    flags = (
        os.O_RDONLY
        | int(getattr(os, "O_BINARY", 0))
        | int(getattr(os, "O_NOFOLLOW", 0))
        | int(getattr(os, "O_NONBLOCK", 0))
    )
    try:
        fd = os.open(path, flags)
    except FileNotFoundError as exc:
        raise TransferOperationError("workspace_not_found", "Source file was not found") from exc
    except OSError as exc:
        raise TransferOperationError(
            "workspace_permission_denied", "Source file is unavailable"
        ) from exc
    try:
        info = os.fstat(fd)
    except OSError:
        os.close(fd)
        raise
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        raise TransferOperationError("workspace_blocked_path", "Source is not a regular file")
    return fd, _identity(info)


def _identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        getattr(info, "st_ctime_ns", 0),
    )


def _fingerprint_from_identity(identity: tuple[int, int, int, int, int]) -> str:
    """Hash stat identity so inode/device numbers never cross the wire."""
    return opaque_stat_fingerprint(identity[:4])


def _stat_fingerprint(path: Path) -> str | None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise TransferOperationError(
            "workspace_permission_denied", "Destination is unavailable"
        ) from exc
    if stat.S_ISLNK(info.st_mode):
        raise TransferOperationError("workspace_symlink_escape", "Path is a symbolic link")
    if not stat.S_ISREG(info.st_mode):
        raise TransferOperationError("workspace_blocked_path", "Destination is not a regular file")
    return _fingerprint_from_identity(_identity(info))


def _source_unchanged(path: Path, fd: int, initial: tuple[int, int, int, int, int]) -> bool:
    try:
        handle_identity = _identity(os.fstat(fd))
        path_identity = _identity(os.stat(path, follow_symlinks=False))
        return handle_identity == initial and path_identity[:4] == initial[:4]
    except OSError:
        return False


def _has_pending_drains(slot: _TicketSlot) -> bool:
    return any(not task.done() for task in slot.abandoned_drains)


async def _to_thread_safely(
    function: Any,
    *args: Any,
    tracker: set[asyncio.Task[Any]] | None = None,
    on_abandoned: Callable[[Any], Any] | None = None,
    abandoned_drains: set[asyncio.Task[None]] | None = None,
) -> Any:
    """Bound cancellation while a worker-thread filesystem call is running."""
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    if tracker is None:
        task.add_done_callback(_consume_thread_result)
    else:
        tracker.add(task)
        task.add_done_callback(lambda completed: _finish_tracked_thread(completed, tracker))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        drain = asyncio.create_task(_drain_abandoned_thread(task, on_abandoned))
        if abandoned_drains is not None:
            abandoned_drains.add(drain)

            def finish_abandoned(completed: asyncio.Task[None]) -> None:
                abandoned_drains.discard(completed)
                _consume_thread_result(completed)

            drain.add_done_callback(finish_abandoned)
        elif tracker is None:
            drain.add_done_callback(_consume_thread_result)
        else:
            tracker.add(drain)
            drain.add_done_callback(lambda completed: _finish_tracked_thread(completed, tracker))
        with contextlib.suppress(BaseException):
            await asyncio.wait({drain}, timeout=_TO_THREAD_CANCEL_GRACE_SECONDS)
        raise


async def _drain_abandoned_thread(
    task: asyncio.Task[Any], on_abandoned: Callable[[Any], Any] | None
) -> None:
    try:
        result = await asyncio.shield(task)
    except BaseException:
        return
    if on_abandoned is None:
        return
    cleanup = asyncio.create_task(asyncio.to_thread(on_abandoned, result))
    try:
        await asyncio.shield(cleanup)
    except BaseException:
        _consume_thread_result(cleanup)


def _consume_thread_result(task: asyncio.Task[Any]) -> None:
    if task.cancelled():
        return
    with contextlib.suppress(BaseException):
        task.exception()


def _finish_tracked_thread(task: asyncio.Task[Any], tracker: set[asyncio.Task[Any]]) -> None:
    tracker.discard(task)
    _consume_thread_result(task)
