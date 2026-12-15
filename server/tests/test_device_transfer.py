"""Unit, HTTP ASGI, and Client<->Server tests for HTTP-streaming device transfers."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from openoctopus_client.protocol import TransferTicket as ClientTransferTicket
from openoctopus_client.transfer import TransferManager as ClientTransferManager

import openctopus_server.api.device_transfers as device_transfers_api
from openctopus_server.api.device_transfers import (
    _get_transfer_engine,
)
from openctopus_server.api.device_transfers import (
    router as device_transfers_router,
)
from openctopus_server.devices.dependencies import get_device_registry
from openctopus_server.devices.protocol import (
    TransferTicketFrame,
    new_uuid7,
    parse_server_frame,
)
from openctopus_server.devices.registry import ConnectionHandle, DeviceRouteSnapshot
from openctopus_server.devices.transfer import TransferManager
from openctopus_server.devices.transfer_admission import FairTransferAdmission, TransferBusyError
from openctopus_server.devices.transfer_types import (
    TransferCommitResult,
    TransferCommittedAfterCancellation,
    TransferDisconnectedError,
    TransferError,
    TransferIntegrityError,
    TransferMetadata,
    TransferResult,
    TransferSink,
    TransferSource,
    TransferUnavailableError,
)
from openctopus_server.workspace.storage import TRANSFER_TEMP_PREFIX


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass
class _Transport:
    text: list[tuple[object, str]] = field(default_factory=list)
    text_event: asyncio.Event = field(default_factory=asyncio.Event)
    on_frame: Callable[[object, TransferTicketFrame], Awaitable[None]] | None = None
    fail_send: bool = False

    async def send_text(
        self,
        handle: object,
        payload: str,
        *,
        expected_device_name: str | None = None,
        expected_config_epoch: int | None = None,
        on_issued: Callable[[], None] | None = None,
    ) -> bool:
        del expected_device_name, expected_config_epoch
        if self.fail_send:
            return False
        if on_issued is not None:
            on_issued()
        self.text.append((handle, payload))
        self.text_event.set()
        if self.on_frame is not None:
            frame = parse_server_frame(payload)
            if isinstance(frame, TransferTicketFrame):
                await self.on_frame(handle, frame)
        return True


@dataclass
class _Source:
    chunks: list[bytes]
    etag: str | None = None
    closed: bool = False

    @property
    def size(self) -> int:
        return sum(len(chunk) for chunk in self.chunks)

    async def read(self) -> bytes:
        await asyncio.sleep(0)
        return self.chunks.pop(0) if self.chunks else b""

    async def aclose(self) -> None:
        self.closed = True


@dataclass
class _Sink:
    chunks: list[bytes] = field(default_factory=list)
    finished: bool = False
    aborted: bool = False

    async def write(self, chunk: bytes) -> None:
        self.chunks.append(chunk)

    async def finish(self) -> None:
        self.finished = True

    async def abort(self) -> None:
        self.aborted = True

    @property
    def data(self) -> bytes:
        return b"".join(self.chunks)


class _MemoryTempStorage:
    """In-memory ObjectStorage subset sufficient for TransferManager bridge staging."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.uploaded_keys: list[str] = []
        self.deleted_keys: list[str] = []
        self.fail_open_stream: bool = False

    def begin_upload(
        self,
        object_name: str,
        *,
        length: int = -1,
        content_type: str = "application/octet-stream",
    ) -> TransferSink:
        del length, content_type
        storage = self

        class _UploadSink:
            def __init__(self) -> None:
                self._buf = bytearray()

            async def write(self, chunk: bytes) -> None:
                self._buf.extend(chunk)

            async def finish(self) -> None:
                storage.objects[object_name] = bytes(self._buf)
                storage.uploaded_keys.append(object_name)

            async def abort(self) -> None:
                storage.objects.pop(object_name, None)

        return _UploadSink()

    async def open_stream(self, object_name: str) -> TransferSource:
        if self.fail_open_stream:
            raise RuntimeError("injected temp storage read failure")
        data = self.objects[object_name]
        # Split into 32 KiB chunks to exercise multi-chunk bridge streaming.
        chunks = [data[i : i + 32_768] for i in range(0, len(data), 32_768)] or [b""]
        return _Source(chunks=chunks, etag=_sha256(data))

    async def delete(self, object_name: str) -> None:
        self.deleted_keys.append(object_name)
        self.objects.pop(object_name, None)


class _DummyAsyncSession:
    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    async def __aenter__(self) -> _DummyAsyncSession:
        return self

    async def __aexit__(self, *_args: Any) -> None:
        return None


def _build_asgi_app(
    monkeypatch: pytest.MonkeyPatch,
    manager: TransferManager,
    token_to_device: dict[str, UUID],
) -> FastAPI:
    async def fake_find_by_token(_db: Any, token: str) -> SimpleNamespace | None:
        device_id = token_to_device.get(token)
        if device_id is None:
            return None
        return SimpleNamespace(id=device_id)

    monkeypatch.setattr(device_transfers_api, "AsyncSession", _DummyAsyncSession)
    monkeypatch.setattr(device_transfers_api.devices, "find_by_token", fake_find_by_token)

    app = FastAPI()
    app.include_router(device_transfers_router)
    app.dependency_overrides[get_device_registry] = lambda: SimpleNamespace(transfers=manager)
    app.dependency_overrides[_get_transfer_engine] = lambda: object()
    return app


def _make_manager(
    transport: _Transport,
    *,
    max_concurrency: int = 4,
    max_concurrency_per_user: int = 2,
    idle_timeout_seconds: float = 2.0,
    temp_storage: Any = None,
    is_handle_current: Callable[[Any], Awaitable[bool]] | None = None,
) -> TransferManager:
    return TransferManager(
        transport,
        admission=FairTransferAdmission(
            max_concurrency=max_concurrency,
            max_concurrency_per_user=max_concurrency_per_user,
            queue_timeout_seconds=0.1,
        ),
        idle_timeout_seconds=idle_timeout_seconds,
        temp_storage=temp_storage,
        is_handle_current=is_handle_current,
    )


async def _wait_for_ticket(transport: _Transport, *, index: int = 0) -> TransferTicketFrame:
    for _ in range(200):
        if len(transport.text) > index:
            frame = parse_server_frame(transport.text[index][1])
            assert isinstance(frame, TransferTicketFrame)
            return frame
        await asyncio.sleep(0.005)
    raise AssertionError(f"timed out waiting for TransferTicketFrame #{index}")


# ---------------------------------------------------------------------------
# 1. Authentication, lookup, fencing, and replay guards
# ---------------------------------------------------------------------------


async def test_http_endpoints_enforce_auth_device_ownership_handle_fencing_and_single_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _Transport()
    device_a = uuid4()
    device_b = uuid4()
    user_id = uuid4()
    handle_a = ConnectionHandle(device_a, 1)
    current_handles: set[ConnectionHandle] = {handle_a}

    async def is_current(handle: Any) -> bool:
        return handle in current_handles

    manager = _make_manager(transport, is_handle_current=is_current)
    app = _build_asgi_app(
        monkeypatch,
        manager,
        {"token-a": device_a, "token-b": device_b},
    )

    sink = _Sink()

    async def make_sink(_meta: TransferMetadata) -> TransferSink:
        return sink

    transfer_task = asyncio.create_task(
        manager.start_client_to_server(
            handle=handle_a,
            user_id=user_id,
            src_path="notes.txt",
            dst_path="notes.txt",
            sink_factory=make_sink,
        )
    )
    frame = await _wait_for_ticket(transport)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # Missing / invalid / unknown Bearer token -> 401
        r = await client.put(f"/api/device-transfers/{frame.ticket}", content=b"hi")
        assert r.status_code == 401
        r = await client.put(
            f"/api/device-transfers/{frame.ticket}",
            headers={"Authorization": "Basic abc", "X-Transfer-Size": "2"},
            content=b"hi",
        )
        assert r.status_code == 401
        r = await client.put(
            f"/api/device-transfers/{frame.ticket}",
            headers={"Authorization": "Bearer wrong-token", "X-Transfer-Size": "2"},
            content=b"hi",
        )
        assert r.status_code == 401

        # Unknown ticket -> 404
        r = await client.put(
            "/api/device-transfers/nonexistent-ticket",
            headers={"Authorization": "Bearer token-a", "X-Transfer-Size": "2"},
            content=b"hi",
        )
        assert r.status_code == 404

        # Wrong device -> 403
        r = await client.put(
            f"/api/device-transfers/{frame.ticket}",
            headers={"Authorization": "Bearer token-b", "X-Transfer-Size": "2"},
            content=b"hi",
        )
        assert r.status_code == 403

        # Invalid headers -> 400
        r = await client.put(
            f"/api/device-transfers/{frame.ticket}",
            headers={"Authorization": "Bearer token-a"},
            content=b"hi",
        )
        assert r.status_code == 400
        r = await client.put(
            f"/api/device-transfers/{frame.ticket}",
            headers={"Authorization": "Bearer token-a", "X-Transfer-Size": "-1"},
            content=b"hi",
        )
        assert r.status_code == 400

        # Stale handle -> 409 (and cleans up the stale ticket)
        current_handles.clear()
        r = await client.put(
            f"/api/device-transfers/{frame.ticket}",
            headers={"Authorization": "Bearer token-a", "X-Transfer-Size": "2"},
            content=b"hi",
        )
        assert r.status_code == 409
        with pytest.raises(TransferDisconnectedError):
            await transfer_task
        assert manager.active_slots == 0

        # Restore current handle on a fresh ticket and succeed once
        current_handles.add(handle_a)
        transfer_task2 = asyncio.create_task(
            manager.start_client_to_server(
                handle=handle_a,
                user_id=user_id,
                src_path="notes.txt",
                dst_path="notes.txt",
                sink_factory=make_sink,
            )
        )
        frame2 = await _wait_for_ticket(transport, index=1)
        r = await client.put(
            f"/api/device-transfers/{frame2.ticket}",
            headers={
                "Authorization": "Bearer token-a",
                "X-Transfer-Size": "2",
                "X-Transfer-Etag": "v1",
                "X-Transfer-Mime": "text/plain",
            },
            content=b"hi",
        )
        assert r.status_code == 200
        assert r.json() == {"bytes_transferred": 2, "sha256": _sha256(b"hi")}

        result = await transfer_task2
        assert result == TransferResult(2, _sha256(b"hi"))
        assert sink.data == b"hi"
        assert sink.finished is True
        assert manager.active_slots == 0

        # Ticket replay after completion -> 404
        r = await client.put(
            f"/api/device-transfers/{frame2.ticket}",
            headers={"Authorization": "Bearer token-a", "X-Transfer-Size": "2"},
            content=b"hi",
        )
        assert r.status_code == 404


# ---------------------------------------------------------------------------
# 2. Client-to-Server HTTP PUT streaming & commit semantics
# ---------------------------------------------------------------------------


async def test_client_to_server_large_stream_move_and_zero_byte(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _Transport()
    device_id = uuid4()
    user_id = uuid4()
    handle = ConnectionHandle(device_id, 1)
    manager = _make_manager(transport)
    app = _build_asgi_app(monkeypatch, manager, {"dev-tok": device_id})

    payload = (b"chunked-c2s-data\x00\xff" * 12_000) + b"tail"  # ~216 KiB (> 64 KiB)
    seen_meta: list[TransferMetadata] = []
    events: list[str] = []
    sink = _Sink()

    async def make_sink(meta: TransferMetadata) -> TransferSink:
        seen_meta.append(meta)
        events.append("sink_factory")
        return sink

    async def commit_sink(
        _sink: TransferSink,
        meta: TransferMetadata,
        size: int,
        sha256: str,
    ) -> TransferCommitResult:
        assert size == len(payload)
        assert sha256 == _sha256(payload)
        assert meta.etag == "src-etag-1"
        assert meta.mime == "application/octet-stream"
        events.append("commit_sink")
        return TransferCommitResult(etag="dst-etag-1", created=True)

    async def delete_source() -> None:
        assert events == ["sink_factory", "commit_sink"]
        events.append("delete_source")

    task = asyncio.create_task(
        manager.start_client_to_server(
            handle=handle,
            user_id=user_id,
            src_path="big.bin",
            dst_path="big.bin",
            sink_factory=make_sink,
            commit_sink=commit_sink,
            delete_source=delete_source,
            mode="move",
        )
    )
    frame = await _wait_for_ticket(transport)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        resp = await client.put(
            f"/api/device-transfers/{frame.ticket}",
            headers={
                "Authorization": "Bearer dev-tok",
                "X-Transfer-Size": str(len(payload)),
                "X-Transfer-Etag": "src-etag-1",
                "X-Transfer-Mime": "application/octet-stream",
            },
            content=payload,
        )
        assert resp.status_code == 200
        result = await task
        assert result == TransferResult(
            len(payload),
            _sha256(payload),
            etag="dst-etag-1",
            created=True,
        )
        assert sink.data == payload
        assert sink.finished is True
        assert events == ["sink_factory", "commit_sink", "delete_source"]

        # 0-byte upload + failing delete_source yields warning
        zero_sink = _Sink()

        async def zero_sink_factory(_meta: TransferMetadata) -> TransferSink:
            return zero_sink

        async def broken_delete() -> None:
            raise RuntimeError("unlink permission denied")

        zero_task = asyncio.create_task(
            manager.start_client_to_server(
                handle=handle,
                user_id=user_id,
                src_path="empty.txt",
                dst_path="empty.txt",
                sink_factory=zero_sink_factory,
                delete_source=broken_delete,
                mode="move",
            )
        )
        zero_frame = await _wait_for_ticket(transport, index=1)
        resp2 = await client.put(
            f"/api/device-transfers/{zero_frame.ticket}",
            headers={"Authorization": "Bearer dev-tok", "X-Transfer-Size": "0"},
            content=b"",
        )
        assert resp2.status_code == 200
        zero_result = await zero_task
        assert zero_result == TransferResult(
            0,
            _sha256(b""),
            warnings=("source_delete_failed",),
        )
        assert zero_sink.data == b""
        assert zero_sink.finished is True
        assert manager.active_slots == 0


async def test_client_to_server_size_mismatch_aborts_sink_and_raises_integrity_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _Transport()
    device_id = uuid4()
    handle = ConnectionHandle(device_id, 1)
    manager = _make_manager(transport)
    app = _build_asgi_app(monkeypatch, manager, {"tok": device_id})

    sink = _Sink()

    async def make_sink(_meta: TransferMetadata) -> TransferSink:
        return sink

    task = asyncio.create_task(
        manager.start_client_to_server(
            handle=handle,
            user_id=uuid4(),
            src_path="bad.bin",
            dst_path="bad.bin",
            sink_factory=make_sink,
        )
    )
    frame = await _wait_for_ticket(transport)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        resp = await client.put(
            f"/api/device-transfers/{frame.ticket}",
            headers={"Authorization": "Bearer tok", "X-Transfer-Size": "10"},
            content=b"short",
        )
        assert resp.status_code == 409

    with pytest.raises(TransferIntegrityError):
        await task
    assert sink.aborted is True
    assert sink.finished is False
    assert manager.active_slots == 0


async def test_client_to_server_commit_after_cancellation_propagates_to_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _Transport()
    device_id = uuid4()
    handle = ConnectionHandle(device_id, 1)
    manager = _make_manager(transport)
    app = _build_asgi_app(monkeypatch, manager, {"tok": device_id})
    sink = _Sink()

    async def make_sink(_meta: TransferMetadata) -> TransferSink:
        return sink

    async def commit_cancelled(
        _sink: TransferSink,
        _meta: TransferMetadata,
        _size: int,
        _sha: str,
    ) -> TransferCommitResult:
        return TransferCommitResult(etag="late-etag", created=True, cancel_after_commit=True)

    task = asyncio.create_task(
        manager.start_client_to_server(
            handle=handle,
            user_id=uuid4(),
            src_path="race.bin",
            dst_path="race.bin",
            sink_factory=make_sink,
            commit_sink=commit_cancelled,
        )
    )
    frame = await _wait_for_ticket(transport)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        resp = await client.put(
            f"/api/device-transfers/{frame.ticket}",
            headers={"Authorization": "Bearer tok", "X-Transfer-Size": "4"},
            content=b"data",
        )
        assert resp.status_code == 200

    with pytest.raises(TransferCommittedAfterCancellation) as caught:
        await task
    assert caught.value.result == TransferResult(
        4,
        _sha256(b"data"),
        etag="late-etag",
        created=True,
    )
    assert manager.active_slots == 0


# ---------------------------------------------------------------------------
# 3. Server-to-Client HTTP GET + POST /commit & /abort
# ---------------------------------------------------------------------------


async def test_server_to_client_get_and_commit_and_abort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _Transport()
    device_id = uuid4()
    user_id = uuid4()
    handle = ConnectionHandle(device_id, 1)
    manager = _make_manager(transport)
    app = _build_asgi_app(monkeypatch, manager, {"tok": device_id})

    payload = (b"s2c-stream-chunk\xaa\x55" * 10_000) + b"end"
    deleted = False

    async def delete_source() -> None:
        nonlocal deleted
        deleted = True

    source = _Source([payload[:100_000], payload[100_000:]])
    task = asyncio.create_task(
        manager.start_server_to_client(
            handle=handle,
            user_id=user_id,
            src_path=None,
            dst_path="dst.bin",
            source=source,
            total_bytes=len(payload),
            sha256=_sha256(payload),
            purpose="workspace_upload",
            if_none_match=True,
            mode="move",
            delete_source=delete_source,
        )
    )
    frame = await _wait_for_ticket(transport)
    assert frame.direction == "server_to_client"
    assert frame.if_none_match is True
    assert frame.total_bytes == len(payload)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        dl = await client.get(
            f"/api/device-transfers/{frame.ticket}",
            headers={"Authorization": "Bearer tok"},
        )
        assert dl.status_code == 200
        assert dl.content == payload
        assert dl.headers["content-length"] == str(len(payload))
        assert dl.headers["x-transfer-sha256"] == _sha256(payload)
        assert deleted is False  # Source must NOT be deleted before durable commit!

        # Wrong sha256 rejected with 409 and fails the transfer.
        bad_commit = await client.post(
            f"/api/device-transfers/{frame.ticket}/commit",
            headers={"Authorization": "Bearer tok"},
            json={
                "bytes_transferred": len(payload),
                "sha256": "0" * 64,
                "etag": "v1",
                "created": True,
            },
        )
        assert bad_commit.status_code == 409
    with pytest.raises(TransferIntegrityError):
        await task
    assert deleted is False
    assert source.closed is True
    assert manager.active_slots == 0

    # Successful S2C move + commit returns etag/created and deletes source.
    source2 = _Source([payload])
    task2 = asyncio.create_task(
        manager.start_server_to_client(
            handle=handle,
            user_id=user_id,
            src_path=None,
            dst_path="dst.bin",
            source=source2,
            total_bytes=len(payload),
            purpose="workspace_upload",
            mode="move",
            delete_source=delete_source,
        )
    )
    frame2 = await _wait_for_ticket(transport, index=1)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        dl2 = await client.get(
            f"/api/device-transfers/{frame2.ticket}",
            headers={"Authorization": "Bearer tok"},
        )
        assert dl2.status_code == 200
        assert dl2.content == payload
        commit2 = await client.post(
            f"/api/device-transfers/{frame2.ticket}/commit",
            headers={"Authorization": "Bearer tok"},
            json={
                "bytes_transferred": len(payload),
                "sha256": _sha256(payload),
                "etag": "client-etag-2",
                "created": False,
            },
        )
        assert commit2.status_code == 200
    result2 = await task2
    assert result2 == TransferResult(
        len(payload),
        _sha256(payload),
        etag="client-etag-2",
        created=False,
    )
    assert deleted is True
    assert manager.active_slots == 0

    # Client-side abort via POST /abort maps code cleanly.
    source3 = _Source([b"abc"])
    task3 = asyncio.create_task(
        manager.start_server_to_client(
            handle=handle,
            user_id=user_id,
            src_path="src.bin",
            dst_path="dst.bin",
            source=source3,
            total_bytes=3,
        )
    )
    frame3 = await _wait_for_ticket(transport, index=2)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        abort_resp = await client.post(
            f"/api/device-transfers/{frame3.ticket}/abort",
            headers={"Authorization": "Bearer tok"},
            json={"code": "workspace_file_changed", "message": "already exists"},
        )
        assert abort_resp.status_code == 200
    with pytest.raises(TransferError) as caught:
        await task3
    assert caught.value.code == "workspace_file_changed"
    assert source3.closed is True
    assert manager.active_slots == 0


# ---------------------------------------------------------------------------
# 4. Idle timeouts, preflight fencing, and disconnect cleanup
# ---------------------------------------------------------------------------


async def test_idle_timeouts_when_client_never_connects_or_never_commits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _Transport()
    device_id = uuid4()
    user_id = uuid4()
    handle = ConnectionHandle(device_id, 1)
    manager = _make_manager(transport, idle_timeout_seconds=0.08)
    app = _build_asgi_app(monkeypatch, manager, {"tok": device_id})

    # Case A: client receives TransferTicketFrame and never connects over HTTP.
    async def never_called_sink(_meta: TransferMetadata) -> TransferSink:
        raise AssertionError("sink factory must not run if client never connects")

    with pytest.raises(TransferError) as caught_a:
        await manager.start_client_to_server(
            handle=handle,
            user_id=user_id,
            src_path="ghost.bin",
            dst_path="ghost.bin",
            sink_factory=never_called_sink,
        )
    assert caught_a.value.code == "workspace_transfer_timeout"
    assert manager.active_slots == 0

    # Case B: client downloads GET body but never calls POST /commit.
    source = _Source([b"hello"])
    task_b = asyncio.create_task(
        manager.start_server_to_client(
            handle=handle,
            user_id=user_id,
            src_path="no-commit.bin",
            dst_path="no-commit.bin",
            source=source,
            total_bytes=5,
        )
    )
    frame_b = await _wait_for_ticket(transport, index=1)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        resp = await client.get(
            f"/api/device-transfers/{frame_b.ticket}",
            headers={"Authorization": "Bearer tok"},
        )
        assert resp.status_code == 200
        assert resp.content == b"hello"
    with pytest.raises(TransferError) as caught_b:
        await task_b
    assert caught_b.value.code == "workspace_transfer_timeout"
    assert source.closed is True
    assert manager.active_slots == 0


async def test_preflight_route_fencing_and_disconnect_abort() -> None:
    transport = _Transport()
    device_id = uuid4()
    handle = ConnectionHandle(device_id, 1)
    route = DeviceRouteSnapshot(handle, 0, "laptop")
    manager = _make_manager(transport, idle_timeout_seconds=2.0)

    factory_started = asyncio.Event()

    async def slow_source_factory() -> TransferSource:
        factory_started.set()
        await asyncio.Future()
        raise AssertionError("unreachable")

    task = asyncio.create_task(
        manager.start_server_to_client(
            handle=handle,
            route=route,
            user_id=uuid4(),
            src_path="a.bin",
            dst_path="b.bin",
            source_factory=slow_source_factory,
        )
    )
    await asyncio.wait_for(factory_started.wait(), timeout=1.0)
    manager.fence_route(route)
    with pytest.raises(TransferUnavailableError):
        await asyncio.wait_for(task, timeout=1.0)
    assert manager.active_slots == 0

    # Active ticket fails with TransferDisconnectedError on disconnect(handle)
    source = _Source([b"abc"])
    task2 = asyncio.create_task(
        manager.start_server_to_client(
            handle=handle,
            route=route,
            user_id=uuid4(),
            src_path="a.bin",
            dst_path="b.bin",
            source=source,
            total_bytes=3,
        )
    )
    await _wait_for_ticket(transport, index=0)
    await manager.disconnect(handle)
    with pytest.raises(TransferDisconnectedError):
        await asyncio.wait_for(task2, timeout=1.0)
    assert source.closed is True
    assert manager.active_slots == 0


# ---------------------------------------------------------------------------
# 5. Client-to-Client Bridge via temporary RustFS object
# ---------------------------------------------------------------------------


async def test_client_to_client_bridge_stages_in_temp_storage_and_always_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src_device = uuid4()
    dst_device = uuid4()
    user_id = uuid4()
    src_route = DeviceRouteSnapshot(ConnectionHandle(src_device, 1), 0, "source-dev")
    dst_route = DeviceRouteSnapshot(ConnectionHandle(dst_device, 1), 0, "dest-dev")
    temp_storage = _MemoryTempStorage()
    payload = (b"bridge-payload\x00\xff" * 6_000) + b"eof"
    received_on_dst: list[bytes] = []
    seen_slot_ids: list[UUID] = []
    seen_tickets: list[str] = []

    transport = _Transport()
    manager = _make_manager(transport, temp_storage=temp_storage)
    app = _build_asgi_app(
        monkeypatch,
        manager,
        {"src-tok": src_device, "dst-tok": dst_device},
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        bg_tasks: set[asyncio.Task[None]] = set()
        send_directory_meta = False

        async def drive_peer(handle: object, frame: TransferTicketFrame) -> None:
            seen_slot_ids.append(frame.id)
            seen_tickets.append(frame.ticket)
            include_meta = send_directory_meta

            async def _run() -> None:
                if frame.direction == "client_to_server":
                    assert handle == src_route.handle
                    r = await client.put(
                        f"/api/device-transfers/{frame.ticket}",
                        headers={
                            "Authorization": "Bearer src-tok",
                            "X-Transfer-Size": str(len(payload)),
                            "X-Transfer-Etag": "src-fp-1",
                        },
                        content=payload,
                    )
                    assert r.status_code == 200
                else:
                    assert handle == dst_route.handle
                    dl = await client.get(
                        f"/api/device-transfers/{frame.ticket}",
                        headers={"Authorization": "Bearer dst-tok"},
                    )
                    assert dl.status_code == 200
                    received_on_dst.append(dl.content)
                    commit_body: dict[str, Any] = {
                        "bytes_transferred": len(dl.content),
                        "sha256": _sha256(dl.content),
                    }
                    if include_meta:
                        commit_body["etag"] = "dst-fp-1"
                        commit_body["created"] = True
                    cm = await client.post(
                        f"/api/device-transfers/{frame.ticket}/commit",
                        headers={"Authorization": "Bearer dst-tok"},
                        json=commit_body,
                    )
                    assert cm.status_code == 200

            t = asyncio.create_task(_run())
            bg_tasks.add(t)
            t.add_done_callback(bg_tasks.discard)

        transport.on_frame = drive_peer

        deleted_etags: list[str] = []

        async def delete_bridge_source(etag: str) -> None:
            deleted_etags.append(etag)

        # Validation: distinct devices required
        with pytest.raises(ValueError, match="two distinct devices"):
            await manager.start_client_to_client(
                source_route=src_route,
                destination_route=src_route,
                user_id=user_id,
                src_path="a.bin",
                dst_path="b.bin",
                mode="copy",
                delete_source=None,
                on_issued=None,
            )

        # Move across two distinct devices
        result = await manager.start_client_to_client(
            source_route=src_route,
            destination_route=dst_route,
            user_id=user_id,
            src_path="a.bin",
            dst_path="b.bin",
            mode="move",
            delete_source=delete_bridge_source,
            on_issued=None,
        )
        await asyncio.gather(*tuple(bg_tasks))

        assert result == TransferResult(len(payload), _sha256(payload))
        assert received_on_dst == [payload]
        assert deleted_etags == ["src-fp-1"]
        assert len(temp_storage.uploaded_keys) == 1
        assert temp_storage.uploaded_keys[0].startswith(f"{TRANSFER_TEMP_PREFIX}bridge-")
        assert temp_storage.deleted_keys == temp_storage.uploaded_keys
        assert temp_storage.objects == {}  # Zero leaked staging objects!
        assert len(seen_slot_ids) == 2 and seen_slot_ids[0] == seen_slot_ids[1]
        assert len(seen_tickets) == 2 and seen_tickets[0] != seen_tickets[1]

        # Admitted directory child preserves slot_id and returns destination etag/created
        send_directory_meta = True
        lease = await manager.acquire_operation(user_id)
        child_slot = new_uuid7()
        try:
            child_result = await manager.start_client_to_client_admitted(
                source_route=src_route,
                destination_route=dst_route,
                operation_lease=lease,
                slot_id=child_slot,
                user_id=user_id,
                src_path="dir/a.bin",
                dst_path="out/a.bin",
                expected_source_size=len(payload),
                expected_source_fingerprint="src-fp-1",
                on_issued=None,
            )
            await asyncio.gather(*tuple(bg_tasks))
        finally:
            send_directory_meta = False
            await lease.aclose()
        assert child_result == TransferResult(
            len(payload),
            _sha256(payload),
            etag="dst-fp-1",
            created=True,
        )
        assert temp_storage.objects == {}

        # Pre-probed mismatch fails with workspace_file_changed and leaves zero temp objects
        lease2 = await manager.acquire_operation(user_id)
        try:
            with pytest.raises(TransferError) as mismatch:
                await manager.start_client_to_client_admitted(
                    source_route=src_route,
                    destination_route=dst_route,
                    operation_lease=lease2,
                    slot_id=new_uuid7(),
                    user_id=user_id,
                    src_path="dir/a.bin",
                    dst_path="out/a.bin",
                    expected_source_size=len(payload),
                    expected_source_fingerprint="different-fp",
                    on_issued=None,
                )
            assert mismatch.value.code == "workspace_file_changed"
        finally:
            await lease2.aclose()
        await asyncio.gather(*tuple(bg_tasks), return_exceptions=True)
        assert temp_storage.objects == {}

        # Leg 2 failure STILL cleans up the temporary RustFS staging object!
        temp_storage.fail_open_stream = True
        with pytest.raises(RuntimeError, match="injected temp storage read failure"):
            await manager.start_client_to_client(
                source_route=src_route,
                destination_route=dst_route,
                user_id=user_id,
                src_path="a.bin",
                dst_path="b.bin",
                mode="copy",
                delete_source=None,
                on_issued=None,
            )
        await asyncio.gather(*tuple(bg_tasks), return_exceptions=True)
        assert temp_storage.objects == {}
        assert manager.active_slots == 0


# ---------------------------------------------------------------------------
# 6. Real Client TransferManager <-> Server TransferManager ASGI E2E
# ---------------------------------------------------------------------------


async def test_real_client_and_server_transfer_managers_asgi_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Exercise real client TransferManager against real FastAPI /api/device-transfers."""
    src_dir = tmp_path / "src-device"
    dst_dir = tmp_path / "dst-device"
    src_dir.mkdir()
    dst_dir.mkdir()

    src_device = uuid4()
    dst_device = uuid4()
    user_id = uuid4()
    src_route = DeviceRouteSnapshot(ConnectionHandle(src_device, 1), 0, "src-client")
    dst_route = DeviceRouteSnapshot(ConnectionHandle(dst_device, 1), 0, "dst-client")

    temp_storage = _MemoryTempStorage()
    transport = _Transport()
    server_manager = _make_manager(transport, temp_storage=temp_storage)
    app = _build_asgi_app(
        monkeypatch,
        server_manager,
        {"src-secret": src_device, "dst-secret": dst_device},
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as asgi_http:
        src_client = ClientTransferManager(
            src_dir,
            server_url="http://testserver",
            token="src-secret",
            http_client=asgi_http,
            restrict_to_workspace=True,
        )
        dst_client = ClientTransferManager(
            dst_dir,
            server_url="http://testserver",
            token="dst-secret",
            http_client=asgi_http,
            restrict_to_workspace=True,
        )

        async def dispatch_to_real_client(handle: object, frame: TransferTicketFrame) -> None:
            client_frame = ClientTransferTicket.model_validate_json(
                frame.model_dump_json(exclude_none=True)
            )
            if handle == src_route.handle:
                await src_client.handle_ticket(client_frame)
            elif handle == dst_route.handle:
                await dst_client.handle_ticket(client_frame)
            else:
                raise AssertionError(f"unexpected handle {handle}")

        transport.on_frame = dispatch_to_real_client
        try:
            # 1. Server -> Client workspace_upload (create + conditional If-Match replace)
            initial = (b"hello real client!\n" * 4096) + b"end"
            up1 = await server_manager.start_server_to_client(
                handle=dst_route.handle,
                route=dst_route,
                user_id=user_id,
                src_path=None,
                dst_path="reports/out.bin",
                source=_Source([initial[:50_000], initial[50_000:]]),
                total_bytes=len(initial),
                sha256=_sha256(initial),
                purpose="workspace_upload",
                if_none_match=True,
            )
            assert up1.bytes_transferred == len(initial)
            assert up1.sha256 == _sha256(initial)
            assert up1.created is True
            assert up1.etag is not None
            assert (dst_dir / "reports" / "out.bin").read_bytes() == initial

            replaced = b"updated payload"
            up2 = await server_manager.start_server_to_client(
                handle=dst_route.handle,
                route=dst_route,
                user_id=user_id,
                src_path=None,
                dst_path="reports/out.bin",
                source=_Source([replaced]),
                total_bytes=len(replaced),
                sha256=_sha256(replaced),
                purpose="workspace_upload",
                if_match=up1.etag,
            )
            assert up2.created is False
            assert up2.etag is not None and up2.etag != up1.etag
            assert (dst_dir / "reports" / "out.bin").read_bytes() == replaced

            # 2. Client -> Server move (verify source path lock is released BEFORE delete_source!)
            c2s_bytes = (b"from-client-move\x00" * 5000) + b"done"
            src_file = src_dir / "outgoing.bin"
            src_file.write_bytes(c2s_bytes)
            sink = _Sink()

            async def make_sink(_meta: TransferMetadata) -> TransferSink:
                return sink

            async def delete_from_src() -> None:
                # Must acquire client path lock cleanly without deadlocking!
                async with src_client.path_locks.hold(str(src_file.resolve())):
                    src_file.unlink()

            c2s_res = await server_manager.start_client_to_server(
                handle=src_route.handle,
                route=src_route,
                user_id=user_id,
                src_path="outgoing.bin",
                dst_path="incoming.bin",
                sink_factory=make_sink,
                mode="move",
                delete_source=delete_from_src,
            )
            assert c2s_res == TransferResult(len(c2s_bytes), _sha256(c2s_bytes))
            assert sink.data == c2s_bytes
            assert not src_file.exists()

            # 3. Client -> Client bridge move across both real clients
            bridge_bytes = (b"bridge-real-clients\xff" * 6000) + b"fin"
            bridge_src = src_dir / "bridge.bin"
            bridge_src.write_bytes(bridge_bytes)

            async def delete_bridge_src(_etag: str) -> None:
                async with src_client.path_locks.hold(str(bridge_src.resolve())):
                    bridge_src.unlink()

            bridge_res = await server_manager.start_client_to_client(
                source_route=src_route,
                destination_route=dst_route,
                user_id=user_id,
                src_path="bridge.bin",
                dst_path="bridged/result.bin",
                mode="move",
                delete_source=delete_bridge_src,
                on_issued=None,
            )
            assert bridge_res == TransferResult(len(bridge_bytes), _sha256(bridge_bytes))
            assert not bridge_src.exists()
            assert (dst_dir / "bridged" / "result.bin").read_bytes() == bridge_bytes
            assert temp_storage.objects == {}
            assert not list(src_dir.rglob(".*.openoctopus-*.tmp"))
            assert not list(dst_dir.rglob(".*.openoctopus-*.tmp"))
            assert server_manager.active_slots == 0
        finally:
            await src_client.close()
            await dst_client.close()


async def test_admission_busy_rejects_excess_concurrent_transfers() -> None:
    transport = _Transport()
    user_id = uuid4()
    handle = ConnectionHandle(uuid4(), 1)
    manager = _make_manager(
        transport,
        max_concurrency=1,
        max_concurrency_per_user=1,
        idle_timeout_seconds=2.0,
    )

    async def sink_factory(_meta: TransferMetadata) -> TransferSink:
        return _Sink()

    first = asyncio.create_task(
        manager.start_client_to_server(
            handle=handle,
            user_id=user_id,
            src_path="one.bin",
            dst_path="one.bin",
            sink_factory=sink_factory,
        )
    )
    await _wait_for_ticket(transport)
    try:
        with pytest.raises(TransferBusyError):
            await manager.start_client_to_server(
                handle=handle,
                user_id=user_id,
                src_path="two.bin",
                dst_path="two.bin",
                sink_factory=sink_factory,
            )
    finally:
        await manager.close()
        with pytest.raises(TransferDisconnectedError):
            await first
