"""Dual-replica cross-node device RPC hard gate (Phase 2 P2-PR1 DoD).

Two REAL uvicorn processes share the local Docker PostgreSQL + NATS:

- The device WebSocket connects to **replica A** (A holds the socket and the
  NATS RPC subscription).
- Every API/agent request in this test is sent to **replica B** — B has no
  WebSocket at all. The request must still complete because NATS routes
  ``ovo.device.{team}.{device}.rpc`` to A, which bridges it to the device.

Asserted operations (all from replica B):

- ``file.list("")`` — empty path normalizes to ``"."`` (never 500),
- ``file.read`` — windowed content matches what the device holds,
- ``exec.run`` — real command executes on the device,
- hard capability switch OFF -> ``device_capability_disabled`` + audit row,
- device disconnected -> ``device_offline`` (503, never a hang).

Each RPC round-trip is timed; the DoD asks for millisecond-level routing,
so every call must finish well under one second.
"""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from ovo_server.core.db import Database
from ovo_server.models import AuditLog
from tests.conftest import auth_header, register_user
from tests.device_sim import SimulatedDevice

SERVER_DIR = Path(__file__).resolve().parents[1]

RPC_LATENCY_BUDGET_SECONDS = 1.0


@dataclass
class Replica:
    name: str
    process: subprocess.Popen[bytes]
    base_url: str


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _launch_replica(name: str) -> Replica:
    port = _free_port()
    env = dict(os.environ)
    env["OVO_TEST_MODE"] = "1"
    env["OVO_LOG_LEVEL"] = "warning"
    env["OVO_DB_POOL_SIZE"] = "6"
    env["OVO_DB_MAX_OVERFLOW"] = "6"
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "ovo_server.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--loop",
            "uvloop",
            "--log-level",
            "warning",
        ],
        cwd=SERVER_DIR,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return Replica(name=name, process=process, base_url=f"http://127.0.0.1:{port}")


async def _wait_ready(client: httpx.AsyncClient, timeout: float = 40.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        try:
            response = await client.get("/health")
            if response.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        await asyncio.sleep(0.25)
    raise RuntimeError("replica did not become ready in time")


@pytest.fixture(scope="module")
async def replica_pair() -> Any:
    """Two independent uvicorn processes sharing PG + NATS."""
    replica_a = _launch_replica("replica-a")
    replica_b = _launch_replica("replica-b")
    try:
        async with httpx.AsyncClient(timeout=30.0) as client_a, httpx.AsyncClient(
            timeout=30.0
        ) as client_b:
            client_a.base_url = replica_a.base_url
            client_b.base_url = replica_b.base_url
            await _wait_ready(client_a)
            await _wait_ready(client_b)
            yield (replica_a, replica_b), (client_a, client_b)
    finally:
        for replica in (replica_a, replica_b):
            replica.process.terminate()
            try:
                replica.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                replica.process.kill()


async def test_cross_replica_device_rpc(
    database: Database, replica_pair: Any
) -> None:
    """Device on replica A; every RPC issued from replica B."""
    (replica_a, replica_b), (client_a, client_b) = replica_pair

    # -- Setup on replica A: user + pairing code. ------------------------------
    token, _user = await register_user(client_a, display_name="Cross-Replica User")
    headers = auth_header(token)

    team_response = await client_a.get("/api/v2/teams/me/space", headers=headers)
    assert team_response.status_code == 200, team_response.text
    team_id = str(team_response.json()["id"])

    code_response = await client_a.post(
        f"/api/v2/teams/{team_id}/devices/pairing-codes", headers=headers
    )
    assert code_response.status_code == 201, code_response.text
    pairing_code = str(code_response.json()["code"])

    # -- Device WebSocket connects to REPLICA A only. ---------------------------
    device_root = Path(tempfile.mkdtemp(prefix="ovo-crossrep-"))
    (device_root / "notes.txt").write_text(
        "hello from replica A device\nline two\n", encoding="utf-8"
    )
    (device_root / "docs").mkdir()
    (device_root / "docs" / "guide.md").write_text("# guide\n", encoding="utf-8")

    device = SimulatedDevice(f"{replica_a.base_url}", device_root, token)
    paired = await device.connect_and_pair(
        pairing_code, device_name="cross-replica", platform="linux"
    )
    device_id = str(paired.device_id)
    assert paired.team_id == uuid.UUID(team_id)

    try:
        # -- Enable capabilities THROUGH replica B. ------------------------------
        patch = await client_b.patch(
            f"/api/v2/teams/{team_id}/devices/{device_id}",
            headers=headers,
            json={"allow_exec": True, "allow_file_write": True},
        )
        assert patch.status_code == 200, patch.text

        # -- 1) file.list("") from replica B — empty path -> "." -----------------
        started = time.monotonic()
        list_response = await client_b.get(
            f"/api/v2/teams/{team_id}/devices/{device_id}/files",
            params={"path": ""},
            headers=headers,
        )
        list_latency = time.monotonic() - started
        assert list_response.status_code == 200, list_response.text
        body = list_response.json()
        assert body["path"] == "."
        names = {entry["path"] for entry in body["entries"]}
        assert names == {"notes.txt", "docs"}
        assert list_latency < RPC_LATENCY_BUDGET_SECONDS, f"list took {list_latency:.3f}s"

        # Also via replica A (the holder itself) for symmetry.
        list_a = await client_a.get(
            f"/api/v2/teams/{team_id}/devices/{device_id}/files", headers=headers
        )
        assert list_a.status_code == 200, list_a.text

        # -- 2) file.read from replica B ------------------------------------------
        started = time.monotonic()
        read_response = await client_b.get(
            f"/api/v2/teams/{team_id}/devices/{device_id}/files/content",
            params={"path": "notes.txt"},
            headers=headers,
        )
        read_latency = time.monotonic() - started
        assert read_response.status_code == 200, read_response.text
        content = read_response.json()
        assert content["content"] == "hello from replica A device\nline two"
        assert content["start_line"] == 1
        assert content["total_lines"] == 2
        assert read_latency < RPC_LATENCY_BUDGET_SECONDS, f"read took {read_latency:.3f}s"

        # -- 3) exec.run from replica B -------------------------------------------
        started = time.monotonic()
        exec_response = await client_b.post(
            f"/api/v2/teams/{team_id}/devices/{device_id}/exec",
            headers=headers,
            json={"command": "echo ovo-crossrep-ok"},
        )
        exec_latency = time.monotonic() - started
        assert exec_response.status_code == 200, exec_response.text
        exec_body = exec_response.json()
        assert "ovo-crossrep-ok" in exec_body["output"]
        assert exec_body["exit_code"] == 0
        assert exec_latency < RPC_LATENCY_BUDGET_SECONDS, f"exec took {exec_latency:.3f}s"

        # -- 4) capability OFF through replica B -> 403 + audit -------------------
        disable = await client_b.patch(
            f"/api/v2/teams/{team_id}/devices/{device_id}",
            headers=headers,
            json={"allow_exec": False},
        )
        assert disable.status_code == 200, disable.text
        assert disable.json()["allow_exec"] is False

        denied = await client_b.post(
            f"/api/v2/teams/{team_id}/devices/{device_id}/exec",
            headers=headers,
            json={"command": "echo should-not-run"},
        )
        assert denied.status_code == 403, denied.text
        detail = denied.json()["detail"]
        assert detail["error"] == "device_capability_disabled"
        assert detail["capability"] == "allow_exec"
        assert detail["op"] == "exec.run"

        async with database.session() as db:
            denials = (
                await db.execute(
                    select(AuditLog).where(
                        AuditLog.action == "devices.capability.denied",
                        AuditLog.team_id == uuid.UUID(team_id),
                    )
                )
            ).scalars().all()
            assert any(row.detail and row.detail.get("op") == "exec.run" for row in denials)
            await db.commit()

        # -- 5) device disconnects -> device_offline from replica B ---------------
        await device.close()
        await asyncio.sleep(0.5)

        offline = await client_b.get(
            f"/api/v2/teams/{team_id}/devices/{device_id}/files", headers=headers
        )
        assert offline.status_code == 503, offline.text
        assert offline.json()["detail"]["error"] == "device_offline"

        print(
            f"\n[CROSS-REPLICA] device on A, RPCs from B | "
            f"list={list_latency * 1000:.1f}ms read={read_latency * 1000:.1f}ms "
            f"exec={exec_latency * 1000:.1f}ms | capability gate + audit OK | "
            f"offline 503 OK"
        )
    finally:
        await device.close()
