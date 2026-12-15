"""Unit tests for the client HTTP-streaming TransferManager."""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from pydantic import ValidationError

from openoctopus_client.protocol import TransferTicket, new_uuid7
from openoctopus_client.tools.fingerprints import opaque_stat_fingerprint
from openoctopus_client.tools.locks import PathLocks
from openoctopus_client.transfer import (
    TRANSFER_CHUNK_BYTES,
    TransferConfigSnapshot,
    TransferManager,
    TransferProtocolError,
)
from openoctopus_client.transfer_admission import LocalTransferAdmission

TOKEN = "openoctopus_dev_testtoken"
TICKET_1 = "ticket_one_0123456789abcdef_ABCDEF0123456789"
TICKET_2 = "ticket_two_0123456789abcdef_ABCDEF0123456789"
TICKET_3 = "ticket_thr_0123456789abcdef_ABCDEF0123456789"


@dataclass
class _MockServer:
    downloads: dict[str, bytes]
    uploads: dict[str, tuple[dict[str, str], bytes]]
    commits: dict[str, dict[str, Any]]
    aborts: dict[str, dict[str, Any]]
    done_events: dict[str, asyncio.Event]
    hold_put: asyncio.Event | None = None

    @classmethod
    def create(cls) -> _MockServer:
        return cls(
            downloads={},
            uploads={},
            commits={},
            aborts={},
            done_events={},
        )

    def event(self, ticket: str) -> asyncio.Event:
        return self.done_events.setdefault(ticket, asyncio.Event())

    async def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == f"Bearer {TOKEN}"
        parts = request.url.path.strip("/").split("/")
        assert parts[:2] == ["api", "device-transfers"]
        ticket = parts[2]
        action = parts[3] if len(parts) > 3 else None

        if request.method == "PUT" and action is None:
            if self.hold_put is not None:
                await self.hold_put.wait()
            body = await request.aread()
            self.uploads[ticket] = (dict(request.headers), body)
            self.event(ticket).set()
            return httpx.Response(
                200,
                json={
                    "bytes_transferred": len(body),
                    "sha256": hashlib.sha256(body).hexdigest(),
                },
            )
        if request.method == "GET" and action is None:
            payload = self.downloads.get(ticket)
            if payload is None:
                return httpx.Response(404)
            return httpx.Response(200, content=payload)
        if request.method == "POST" and action == "commit":
            self.commits[ticket] = json.loads(request.content.decode("utf-8"))
            self.event(ticket).set()
            return httpx.Response(200, json={"ok": True})
        if request.method == "POST" and action == "abort":
            self.aborts[ticket] = json.loads(request.content.decode("utf-8"))
            self.event(ticket).set()
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)


def _client(server: _MockServer) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.MockTransport(server.handle),
        base_url="https://example.test",
    )


async def _wait_idle(manager: TransferManager) -> None:
    async with asyncio.timeout(5.0):
        while manager.active_count > 0:
            await asyncio.sleep(0.005)


def test_transfer_ticket_validation_enforces_direction_and_purpose() -> None:
    slot = new_uuid7()
    ticket = TransferTicket(
        id=slot,
        direction="client_to_server",
        purpose="file_transfer",
        ticket=TICKET_1,
        src_path="a.txt",
        dst_path="b.txt",
    )
    assert ticket.ticket == TICKET_1

    with pytest.raises(ValidationError):
        TransferTicket(
            id=slot,
            direction="client_to_server",
            purpose="http_relay",
            ticket=TICKET_1,
            src_path="a.txt",
            dst_path="b.txt",
        )
    with pytest.raises(ValidationError):
        TransferTicket(
            id=slot,
            direction="server_to_client",
            purpose="http_relay",
            ticket=TICKET_1,
            dst_path="b.txt",
        )
    with pytest.raises(ValidationError):
        TransferTicket(
            id=slot,
            direction="server_to_client",
            purpose="workspace_upload",
            ticket=TICKET_1,
            dst_path="b.txt",
            if_match="etag",
            if_none_match=True,
        )


def test_client_to_server_streams_multichunk_file_and_releases_locks(tmp_path: Path) -> None:
    payload = b"x" * (TRANSFER_CHUNK_BYTES * 2 + 123)
    src = tmp_path / "big.bin"
    src.write_bytes(payload)

    async def exercise() -> None:
        server = _MockServer.create()
        http_client = _client(server)
        locks = PathLocks()
        manager = TransferManager(
            tmp_path,
            server_url="https://example.test",
            token=TOKEN,
            http_client=http_client,
            path_locks=locks,
        )
        try:
            await manager.handle_ticket(
                TransferTicket(
                    id=new_uuid7(),
                    direction="client_to_server",
                    purpose="file_transfer",
                    ticket=TICKET_1,
                    src_path="big.bin",
                    dst_path="remote/big.bin",
                )
            )
            await asyncio.wait_for(server.event(TICKET_1).wait(), timeout=5)
            await _wait_idle(manager)
            headers, uploaded = server.uploads[TICKET_1]
            assert uploaded == payload
            assert headers["x-transfer-size"] == str(len(payload))
            assert "x-transfer-etag" in headers
            # Path lock must be completely free after completion.
            async with locks.hold(str(src.resolve())):
                pass
        finally:
            await manager.shutdown()
            await http_client.aclose()

    asyncio.run(exercise())


def test_client_to_server_reports_not_found_and_symlink_escape(tmp_path: Path) -> None:
    outside = tmp_path.parent / f"outside-{new_uuid7()}.txt"
    outside.write_text("secret", encoding="utf-8")
    link = tmp_path / "escape.txt"
    link.symlink_to(outside)

    async def exercise() -> None:
        server = _MockServer.create()
        http_client = _client(server)
        manager = TransferManager(
            tmp_path,
            server_url="https://example.test",
            token=TOKEN,
            http_client=http_client,
        )
        try:
            await manager.handle_ticket(
                TransferTicket(
                    id=new_uuid7(),
                    direction="client_to_server",
                    purpose="http_relay",
                    ticket=TICKET_1,
                    src_path="missing.txt",
                )
            )
            await asyncio.wait_for(server.event(TICKET_1).wait(), timeout=5)
            assert server.aborts[TICKET_1]["code"] == "workspace_not_found"

            await manager.handle_ticket(
                TransferTicket(
                    id=new_uuid7(),
                    direction="client_to_server",
                    purpose="http_relay",
                    ticket=TICKET_2,
                    src_path="escape.txt",
                )
            )
            await asyncio.wait_for(server.event(TICKET_2).wait(), timeout=5)
            assert server.aborts[TICKET_2]["code"] in {
                "workspace_symlink_escape",
                "tool_path_outside_workspace",
            }
            await _wait_idle(manager)
        finally:
            await manager.shutdown()
            await http_client.aclose()
            outside.unlink(missing_ok=True)

    asyncio.run(exercise())


def test_server_to_client_file_transfer_creates_atomically_and_blocks_overwrite(
    tmp_path: Path,
) -> None:
    payload = b"hello http streaming world"
    digest = hashlib.sha256(payload).hexdigest()

    async def exercise() -> None:
        server = _MockServer.create()
        server.downloads[TICKET_1] = payload
        server.downloads[TICKET_2] = b"overwrite"
        http_client = _client(server)
        manager = TransferManager(
            tmp_path,
            server_url="https://example.test",
            token=TOKEN,
            http_client=http_client,
        )
        try:
            await manager.handle_ticket(
                TransferTicket(
                    id=new_uuid7(),
                    direction="server_to_client",
                    purpose="file_transfer",
                    ticket=TICKET_1,
                    src_path="remote.txt",
                    dst_path="nested/result.txt",
                    total_bytes=len(payload),
                    sha256=digest,
                )
            )
            await asyncio.wait_for(server.event(TICKET_1).wait(), timeout=5)
            await _wait_idle(manager)
            assert (tmp_path / "nested" / "result.txt").read_bytes() == payload
            assert server.commits[TICKET_1] == {
                "bytes_transferred": len(payload),
                "sha256": digest,
            }

            # Existing destination must fail create-without-overwrite.
            await manager.handle_ticket(
                TransferTicket(
                    id=new_uuid7(),
                    direction="server_to_client",
                    purpose="file_transfer",
                    ticket=TICKET_2,
                    src_path="remote.txt",
                    dst_path="nested/result.txt",
                    total_bytes=9,
                )
            )
            await asyncio.wait_for(server.event(TICKET_2).wait(), timeout=5)
            await _wait_idle(manager)
            assert server.aborts[TICKET_2]["code"] == "workspace_file_changed"
            assert (tmp_path / "nested" / "result.txt").read_bytes() == payload
        finally:
            await manager.shutdown()
            await http_client.aclose()

    asyncio.run(exercise())


def test_workspace_upload_honors_if_match_and_if_none_match(tmp_path: Path) -> None:
    target = tmp_path / "doc.txt"
    target.write_bytes(b"v1")
    info = target.lstat()
    etag_v1 = opaque_stat_fingerprint((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))

    async def exercise() -> None:
        server = _MockServer.create()
        server.downloads[TICKET_1] = b"v2"
        server.downloads[TICKET_2] = b"v3"
        server.downloads[TICKET_3] = b"v4"
        http_client = _client(server)
        manager = TransferManager(
            tmp_path,
            server_url="https://example.test",
            token=TOKEN,
            http_client=http_client,
        )
        try:
            # If-None-Match fails when file exists.
            await manager.handle_ticket(
                TransferTicket(
                    id=new_uuid7(),
                    direction="server_to_client",
                    purpose="workspace_upload",
                    ticket=TICKET_1,
                    dst_path="doc.txt",
                    if_none_match=True,
                )
            )
            await asyncio.wait_for(server.event(TICKET_1).wait(), timeout=5)
            assert server.aborts[TICKET_1]["code"] == "workspace_file_changed"

            # Wrong If-Match fails.
            await manager.handle_ticket(
                TransferTicket(
                    id=new_uuid7(),
                    direction="server_to_client",
                    purpose="workspace_upload",
                    ticket=TICKET_2,
                    dst_path="doc.txt",
                    if_match="wrong-etag",
                )
            )
            await asyncio.wait_for(server.event(TICKET_2).wait(), timeout=5)
            assert server.aborts[TICKET_2]["code"] == "workspace_file_changed"

            # Matching If-Match replaces atomically and reports created=False + new etag.
            await manager.handle_ticket(
                TransferTicket(
                    id=new_uuid7(),
                    direction="server_to_client",
                    purpose="workspace_upload",
                    ticket=TICKET_3,
                    dst_path="doc.txt",
                    total_bytes=2,
                    if_match=etag_v1,
                )
            )
            await asyncio.wait_for(server.event(TICKET_3).wait(), timeout=5)
            await _wait_idle(manager)
            assert target.read_bytes() == b"v4"
            assert server.commits[TICKET_3]["created"] is False
            assert isinstance(server.commits[TICKET_3]["etag"], str)
        finally:
            await manager.shutdown()
            await http_client.aclose()

    asyncio.run(exercise())


def test_server_to_client_checksum_mismatch_aborts_without_committing(tmp_path: Path) -> None:
    async def exercise() -> None:
        server = _MockServer.create()
        server.downloads[TICKET_1] = b"corrupted"
        http_client = _client(server)
        manager = TransferManager(
            tmp_path,
            server_url="https://example.test",
            token=TOKEN,
            http_client=http_client,
        )
        try:
            await manager.handle_ticket(
                TransferTicket(
                    id=new_uuid7(),
                    direction="server_to_client",
                    purpose="file_transfer",
                    ticket=TICKET_1,
                    src_path="remote.txt",
                    dst_path="clean.txt",
                    total_bytes=len(b"corrupted"),
                    sha256="0" * 64,
                )
            )
            await asyncio.wait_for(server.event(TICKET_1).wait(), timeout=5)
            await _wait_idle(manager)
            assert server.aborts[TICKET_1]["code"] == "workspace_transfer_integrity_failed"
            assert not (tmp_path / "clean.txt").exists()
            assert list(tmp_path.iterdir()) == []
        finally:
            await manager.shutdown()
            await http_client.aclose()

    asyncio.run(exercise())


def test_admission_limit_and_duplicate_slot_rejection(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_bytes(b"a")

    async def exercise() -> None:
        server = _MockServer.create()
        server.hold_put = asyncio.Event()
        http_client = _client(server)
        manager = TransferManager(
            tmp_path,
            server_url="https://example.test",
            token=TOKEN,
            http_client=http_client,
            admission=LocalTransferAdmission(capacity=1),
        )
        try:
            slot1 = new_uuid7()
            await manager.handle_ticket(
                TransferTicket(
                    id=slot1,
                    direction="client_to_server",
                    purpose="file_transfer",
                    ticket=TICKET_1,
                    src_path="a.txt",
                    dst_path="b.txt",
                )
            )
            with pytest.raises(TransferProtocolError):
                await manager.handle_ticket(
                    TransferTicket(
                        id=slot1,
                        direction="client_to_server",
                        purpose="file_transfer",
                        ticket=TICKET_2,
                        src_path="a.txt",
                        dst_path="b.txt",
                    )
                )

            # Second slot exceeds capacity=1 and reports tool_device_busy via HTTP abort.
            await manager.handle_ticket(
                TransferTicket(
                    id=new_uuid7(),
                    direction="client_to_server",
                    purpose="file_transfer",
                    ticket=TICKET_2,
                    src_path="a.txt",
                    dst_path="c.txt",
                )
            )
            await asyncio.wait_for(server.event(TICKET_2).wait(), timeout=5)
            assert server.aborts[TICKET_2]["code"] == "tool_device_busy"

            server.hold_put.set()
            await asyncio.wait_for(server.event(TICKET_1).wait(), timeout=5)
            await _wait_idle(manager)
        finally:
            await manager.shutdown()
            await http_client.aclose()

    asyncio.run(exercise())


def test_config_snapshot_isolates_active_transfer_from_update_config(tmp_path: Path) -> None:
    old_dir = tmp_path / "old"
    new_dir = tmp_path / "new"
    old_dir.mkdir()
    new_dir.mkdir()
    (old_dir / "file.txt").write_bytes(b"from-old")
    (new_dir / "file.txt").write_bytes(b"from-new")

    async def exercise() -> None:
        server = _MockServer.create()
        http_client = _client(server)
        manager = TransferManager(
            old_dir,
            server_url="https://example.test",
            token=TOKEN,
            http_client=http_client,
        )
        try:
            manager.update_config(
                TransferConfigSnapshot.from_values(new_dir, restrict_to_workspace=True)
            )
            await manager.handle_ticket(
                TransferTicket(
                    id=new_uuid7(),
                    direction="client_to_server",
                    purpose="file_transfer",
                    ticket=TICKET_1,
                    src_path="file.txt",
                    dst_path="out.txt",
                )
            )
            await asyncio.wait_for(server.event(TICKET_1).wait(), timeout=5)
            await _wait_idle(manager)
            assert server.uploads[TICKET_1][1] == b"from-new"
        finally:
            await manager.shutdown()
            await http_client.aclose()

    asyncio.run(exercise())
