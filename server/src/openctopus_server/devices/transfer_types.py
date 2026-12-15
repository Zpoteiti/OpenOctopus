"""Device HTTP-ticket transfer contracts, metadata, and terminal result helpers."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol
from uuid import UUID

from openctopus_server.devices.protocol import (
    TransferDirection,
    TransferPurpose,
)

from .transfer_admission import TransferLease

BRIDGE_SOURCE_DELETE_TIMEOUT_SECONDS = 30.0
TRANSFER_TIMEOUT_CODE = "workspace_transfer_timeout"


class TransferProtocolError(RuntimeError):
    """A peer sent a transfer request or metadata payload that cannot be accepted."""

    def __init__(self, message: str, *, code: str = "protocol_transfer_invalid_state") -> None:
        super().__init__(message)
        self.code = code


class TransferIntegrityError(RuntimeError):
    """The declared byte count or SHA-256 does not match the received stream."""

    code = "workspace_transfer_integrity_failed"


class TransferDisconnectedError(RuntimeError):
    code = "peer_disconnected"


class TransferUnavailableError(RuntimeError):
    """The initial route fence rejected a transfer before transport issue."""

    code = "tool_device_unreachable"


class TransferError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class TransferTransport(Protocol):
    async def send_text(
        self,
        handle: Any,
        payload: str,
        *,
        expected_device_name: str | None = None,
        expected_config_epoch: int | None = None,
        on_issued: Callable[[], None] | None = None,
    ) -> bool: ...


class TransferRoute(Protocol):
    @property
    def handle(self) -> object: ...

    @property
    def config_epoch(self) -> int: ...

    @property
    def device_name(self) -> str: ...


class TransferSource(Protocol):
    async def read(self) -> bytes: ...

    async def aclose(self) -> None: ...


class TransferSink(Protocol):
    async def write(self, chunk: bytes) -> None: ...

    async def finish(self) -> Any: ...

    async def abort(self) -> None: ...


@dataclass(frozen=True, slots=True)
class TransferMetadata:
    """Validated transfer metadata reported by a device on HTTP upload start."""

    id: UUID
    direction: TransferDirection
    purpose: TransferPurpose
    src_path: str | None = None
    dst_path: str | None = None
    total_bytes: int | None = None
    etag: str | None = None
    mime: str | None = None


DeleteSource = Callable[[], Awaitable[None]]
DeleteBridgeSource = Callable[[str], Awaitable[None]]
SinkFactory = Callable[[TransferMetadata], Awaitable[TransferSink]]
SourceFactory = Callable[[], Awaitable[TransferSource]]


@dataclass(frozen=True, slots=True)
class TransferCommitResult:
    """Coordinator-only metadata returned by a directory child commit."""

    etag: str
    created: Literal[True] = True
    cancel_after_commit: bool = False

    def __post_init__(self) -> None:
        if not 1 <= len(self.etag) <= 512 or any(
            character in {'"', "\x00"} or not 0x21 <= ord(character) <= 0x7E
            for character in self.etag
        ):
            raise ValueError("transfer commit etag is invalid")


CommitSink = Callable[
    [TransferSink, TransferMetadata, int, str],
    Awaitable[bool | TransferCommitResult | None],
]


@dataclass(frozen=True, slots=True)
class TransferResult:
    bytes_transferred: int
    sha256: str
    warnings: tuple[str, ...] = ()
    etag: str | None = None
    created: bool | None = None

    def __post_init__(self) -> None:
        if self.bytes_transferred < 0:
            raise ValueError("transfer byte count must be non-negative")
        if self.created is not None and self.etag is None:
            raise ValueError("created metadata requires an etag")
        if self.etag is not None and (
            not 1 <= len(self.etag) <= 512
            or any(
                character in {'"', "\x00"} or not 0x21 <= ord(character) <= 0x7E
                for character in self.etag
            )
        ):
            raise ValueError("transfer etag is invalid")


class TransferCommittedAfterCancellation(asyncio.CancelledError):
    """An irreversible transfer commit completed before cancellation."""

    def __init__(self, result: TransferResult) -> None:
        super().__init__()
        self.result = result


@dataclass(slots=True)
class _TransferTicket:
    """Single-use HTTP data-plane transfer ticket owned by TransferManager."""

    ticket: str
    slot_id: UUID
    handle: object
    route: TransferRoute | None
    device_id: UUID
    generation: int
    user_id: UUID
    direction: TransferDirection
    purpose: TransferPurpose
    src_path: str | None
    dst_path: str | None
    total_bytes: int | None
    sha256: str | None
    mode: str
    lease: TransferLease | None
    directory_child: bool
    completion: asyncio.Future[TransferResult]
    source: TransferSource | None = None
    source_etag: str | None = None
    sink_factory: SinkFactory | None = None
    commit_sink: CommitSink | None = None
    delete_source: DeleteSource | None = None
    sink: TransferSink | None = None
    metadata: TransferMetadata | None = None
    connected: asyncio.Event = field(default_factory=asyncio.Event)
    cancelled: asyncio.Event = field(default_factory=asyncio.Event)
    stream_done: asyncio.Event = field(default_factory=asyncio.Event)
    commit_done: asyncio.Event = field(default_factory=asyncio.Event)
    data_claimed: bool = False
    commit_claimed: bool = False
    committing: bool = False
    fenced: bool = False
    issued: bool = False
    server_bytes: int = 0
    server_sha256: str | None = None
    server_digest: Any = field(default_factory=hashlib.sha256)
    stream_error: BaseException | None = None
    committed_result: TransferResult | None = None
    source_factory_task: asyncio.Task[TransferSource] | None = None
    sink_factory_task: asyncio.Task[TransferSink] | None = None
    source_closed: bool = False
    sink_closed: bool = False


def _completed_transfer_result(
    completion: asyncio.Future[TransferResult] | None,
) -> TransferResult | None:
    if completion is None or not completion.done() or completion.cancelled():
        return None
    try:
        return completion.result()
    except BaseException:
        return None


def _handle_identity(handle: object) -> tuple[UUID, int]:
    device_id = getattr(handle, "device_id", None)
    generation = getattr(handle, "generation", None)
    if not isinstance(device_id, UUID) or not isinstance(generation, int):
        raise TypeError("transfer handle must expose device_id and generation")
    return device_id, generation


def _same_handle(left: object, right: object) -> bool:
    try:
        return _handle_identity(left) == _handle_identity(right)
    except TypeError:
        return left == right


def _error_code(exc: BaseException) -> str:
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code:
        return code
    if isinstance(exc, TimeoutError):
        return TRANSFER_TIMEOUT_CODE
    if isinstance(exc, asyncio.CancelledError):
        return "cancelled"
    return "transfer_failed"


def _source_etag(source: TransferSource) -> str | None:
    value = getattr(source, "etag", None)
    return value if isinstance(value, str) and value else None
