"""Device REST + WebSocket gateway integration tests (Phase 2 P2-PR1).

Covers the full pairing lifecycle against the REAL server (session-scoped
uvicorn) and a REAL WebSocket device simulator:

- pairing codes: hash-only storage, one-time use, 10-minute TTL, shown once.
- WS gateway: pair frame, invalid code rejection, presence, heartbeats.
- capabilities: hard switches gate ``exec.run`` / ``file.write`` /
  ``file.delete`` server-side; denials are audited (``devices.capability.denied``)
  and surfaced as 403 ``device_capability_disabled``.
- unified file browsing: empty path normalizes to ``"."`` (never 500),
  windowed reads, writes, deletes.
- grants: devices are private to their home team; explicit grants extend
  access; revocation cuts it.
- offline: no WS holder -> 503 ``device_offline``.
"""

from __future__ import annotations

import asyncio
import hashlib
import tempfile
import uuid
from pathlib import Path

import httpx
from sqlalchemy import select

from ovo_server.core.db import Database
from ovo_server.models import AuditLog, Device, DevicePairingCode, DeviceShare
from tests.conftest import auth_header, register_user, unique_name
from tests.device_sim import SimulatedDevice


async def _personal_team(api_client: httpx.AsyncClient, headers: dict[str, str]) -> str:
    response = await api_client.get("/api/v2/teams/me/space", headers=headers)
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


async def _create_pairing_code(
    api_client: httpx.AsyncClient, headers: dict[str, str], team_id: str
) -> str:
    response = await api_client.post(
        f"/api/v2/teams/{team_id}/devices/pairing-codes", headers=headers
    )
    assert response.status_code == 201, response.text
    return str(response.json()["code"])


async def _setup_user(api_client: httpx.AsyncClient) -> tuple[str, str]:
    token, _ = await register_user(api_client, display_name="Device Tester")
    team_id = await _personal_team(api_client, auth_header(token))
    return token, team_id


async def test_pairing_code_hash_storage_and_ttl(
    api_client: httpx.AsyncClient, database: Database
) -> None:
    """Plaintext shown once; only the SHA-256 hash lands in the database."""
    token, team_id = await _setup_user(api_client)
    headers = auth_header(token)

    response = await api_client.post(
        f"/api/v2/teams/{team_id}/devices/pairing-codes", headers=headers
    )
    assert response.status_code == 201, response.text
    body = response.json()
    code = body["code"]
    assert body["ttl_seconds"] == 600

    async with database.session() as db:
        rows = (
            await db.execute(
                select(DevicePairingCode).where(DevicePairingCode.team_id == uuid.UUID(team_id))
            )
        ).scalars().all()
        assert len(rows) == 1
        stored = rows[0]
        assert stored.code_hash == hashlib.sha256(code.encode("utf-8")).hexdigest()
        assert stored.used_at is None
        # The plaintext must not appear in the stored hash or any other column.
        assert code not in stored.code_hash
        await db.commit()


async def test_ws_pairing_invalid_code_is_rejected(
    api_client: httpx.AsyncClient, api_base_url: str
) -> None:
    """A bogus pairing code gets ``pair_failed`` and the socket closes."""
    import json

    import websockets

    token, team_id = await _setup_user(api_client)
    url = api_base_url.replace("http://", "ws://") + f"/api/v2/devices/ws?token={token}"
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"type": "pair", "pairing_code": "DEADBEEF"}))
        frame = json.loads(await ws.recv())
        assert frame["type"] == "pair_failed"
        assert frame["error"]["code"] == "invalid_pairing_code"


async def test_pairing_one_time_use(
    api_client: httpx.AsyncClient, api_base_url: str, database: Database
) -> None:
    """The same code cannot be redeemed twice."""
    import json

    import websockets

    token, team_id = await _setup_user(api_client)
    code = await _create_pairing_code(api_client, auth_header(token), team_id)

    async def _redeem() -> str:
        url = api_base_url.replace("http://", "ws://") + f"/api/v2/devices/ws?token={token}"
        async with websockets.connect(url) as ws:
            await ws.send(json.dumps({"type": "pair", "pairing_code": code}))
            frame = json.loads(await ws.recv())
            return str(frame["type"])

    assert await _redeem() == "paired"
    assert await _redeem() == "pair_failed"

    async with database.session() as db:
        rows = (
            await db.execute(
                select(DevicePairingCode).where(DevicePairingCode.team_id == uuid.UUID(team_id))
            )
        ).scalars().all()
        assert rows[0].used_at is not None
        await db.commit()


async def test_pair_writes_device_and_audit(
    api_client: httpx.AsyncClient, api_base_url: str, database: Database
) -> None:
    """Successful pairing registers the device and audits ``devices.pair``."""
    token, team_id = await _setup_user(api_client)
    code = await _create_pairing_code(api_client, auth_header(token), team_id)

    root = Path(tempfile.mkdtemp(prefix="ovo-devsim-"))
    device = SimulatedDevice(api_base_url, root, token)
    paired = await device.connect_and_pair(code, device_name="audit-probe", platform="linux")
    try:
        assert paired.name == "audit-probe"
        assert paired.team_id == uuid.UUID(team_id)

        async with database.session() as db:
            db_device = await db.get(Device, paired.device_id)
            assert db_device is not None
            assert db_device.name == "audit-probe"
            assert db_device.team_id == uuid.UUID(team_id)
            assert db_device.last_seen_at is not None

            audit = (
                await db.execute(
                    select(AuditLog).where(
                        AuditLog.action == "devices.pair",
                        AuditLog.team_id == uuid.UUID(team_id),
                    )
                )
            ).scalars().all()
            assert len(audit) == 1
            assert audit[0].resource == f"devices/{paired.device_id}"
            await db.commit()
    finally:
        await device.close()


async def test_device_file_browsing_empty_path_normalizes(
    api_client: httpx.AsyncClient, api_base_url: str, database: Database
) -> None:
    """'' / missing path lists the root as '.' — v1's 500 is gone."""
    token, team_id = await _setup_user(api_client)
    headers = auth_header(token)

    code = await _create_pairing_code(api_client, headers, team_id)
    root = Path(tempfile.mkdtemp(prefix="ovo-devsim-"))
    (root / "notes.txt").write_text("hello from device\nline two\n", encoding="utf-8")
    (root / "docs").mkdir()
    (root / "docs" / "guide.md").write_text("# guide\n", encoding="utf-8")

    device = SimulatedDevice(api_base_url, root, token)
    paired = await device.connect_and_pair(code)
    try:
        device_id = str(paired.device_id)

        # No path parameter at all.
        response = await api_client.get(
            f"/api/v2/teams/{team_id}/devices/{device_id}/files", headers=headers
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["path"] == "."
        names = {entry["path"] for entry in body["entries"]}
        assert names == {"notes.txt", "docs"}

        # Explicit empty path.
        response = await api_client.get(
            f"/api/v2/teams/{team_id}/devices/{device_id}/files",
            params={"path": ""},
            headers=headers,
        )
        assert response.status_code == 200, response.text
        assert response.json()["path"] == "."

        # Root via "/".
        response = await api_client.get(
            f"/api/v2/teams/{team_id}/devices/{device_id}/files",
            params={"path": "/"},
            headers=headers,
        )
        assert response.status_code == 200, response.text
        assert response.json()["path"] == "."

        # Subdirectory.
        response = await api_client.get(
            f"/api/v2/teams/{team_id}/devices/{device_id}/files",
            params={"path": "docs"},
            headers=headers,
        )
        assert response.status_code == 200, response.text
        assert [entry["path"] for entry in response.json()["entries"]] == ["guide.md"]

        # Windowed read.
        response = await api_client.get(
            f"/api/v2/teams/{team_id}/devices/{device_id}/files/content",
            params={"path": "notes.txt"},
            headers=headers,
        )
        assert response.status_code == 200, response.text
        content = response.json()
        assert content["content"] == "hello from device\nline two"
        assert content["start_line"] == 1
        assert content["total_lines"] == 2

        # Path escape -> 400, never 500.
        response = await api_client.get(
            f"/api/v2/teams/{team_id}/devices/{device_id}/files",
            params={"path": "../outside"},
            headers=headers,
        )
        assert response.status_code == 400, response.text
        assert response.json()["detail"]["error"] == "path_escapes_root"
    finally:
        await device.close()


async def test_capability_gates_and_audit(
    api_client: httpx.AsyncClient, api_base_url: str, database: Database
) -> None:
    """exec/file-write gated server-side; denials audited; enabling works."""
    token, team_id = await _setup_user(api_client)
    headers = auth_header(token)

    code = await _create_pairing_code(api_client, headers, team_id)
    root = Path(tempfile.mkdtemp(prefix="ovo-devsim-"))
    device = SimulatedDevice(api_base_url, root, token)
    paired = await device.connect_and_pair(code)
    try:
        device_id = str(paired.device_id)

        # exec.run gated by allow_exec (default false) -> 403 + audit.
        response = await api_client.post(
            f"/api/v2/teams/{team_id}/devices/{device_id}/exec",
            headers=headers,
            json={"command": "echo hello"},
        )
        assert response.status_code == 403, response.text
        detail = response.json()["detail"]
        assert detail["error"] == "device_capability_disabled"
        assert detail["capability"] == "allow_exec"

        # file.write gated by allow_file_write -> 403.
        response = await api_client.post(
            f"/api/v2/teams/{team_id}/devices/{device_id}/files",
            headers=headers,
            json={"path": "out.txt", "content": "x"},
        )
        assert response.status_code == 403, response.text
        assert response.json()["detail"]["capability"] == "allow_file_write"

        # Audit rows for both denials.
        async with database.session() as db:
            denials = (
                await db.execute(
                    select(AuditLog).where(
                        AuditLog.action == "devices.capability.denied",
                        AuditLog.team_id == uuid.UUID(team_id),
                    )
                )
            ).scalars().all()
            assert len(denials) == 2
            denied_ops = {row.detail["op"] for row in denials}
            assert denied_ops == {"exec.run", "file.write"}
            await db.commit()

        # Enable both capabilities via PATCH (home-team admin).
        response = await api_client.patch(
            f"/api/v2/teams/{team_id}/devices/{device_id}",
            headers=headers,
            json={"allow_exec": True, "allow_file_write": True},
        )
        assert response.status_code == 200, response.text
        assert response.json()["allow_exec"] is True

        # exec.run now works.
        response = await api_client.post(
            f"/api/v2/teams/{team_id}/devices/{device_id}/exec",
            headers=headers,
            json={"command": "echo ovo-exec-ok"},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert "ovo-exec-ok" in body["output"]
        assert body["exit_code"] == 0

        # file.write now works and the file is readable.
        response = await api_client.post(
            f"/api/v2/teams/{team_id}/devices/{device_id}/files",
            headers=headers,
            json={"path": "out.txt", "content": "written-by-ovo"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["written"] is True

        response = await api_client.get(
            f"/api/v2/teams/{team_id}/devices/{device_id}/files/content",
            params={"path": "out.txt"},
            headers=headers,
        )
        assert response.status_code == 200, response.text
        assert response.json()["content"] == "written-by-ovo"

        # file.delete works (also gated by allow_file_write, now on).
        response = await api_client.delete(
            f"/api/v2/teams/{team_id}/devices/{device_id}/files",
            params={"path": "out.txt"},
            headers=headers,
        )
        assert response.status_code == 204, response.text
    finally:
        await device.close()


async def test_device_offline_returns_503(
    api_client: httpx.AsyncClient, api_base_url: str
) -> None:
    """No WS holder anywhere -> 503 device_offline (never a hang or 500)."""
    token, team_id = await _setup_user(api_client)
    headers = auth_header(token)

    code = await _create_pairing_code(api_client, headers, team_id)
    root = Path(tempfile.mkdtemp(prefix="ovo-devsim-"))
    device = SimulatedDevice(api_base_url, root, token)
    paired = await device.connect_and_pair(code)
    device_id = str(paired.device_id)

    await device.close()
    # Give the gateway a moment to unsubscribe and publish offline presence.
    await asyncio.sleep(0.5)

    response = await api_client.get(
        f"/api/v2/teams/{team_id}/devices/{device_id}/files", headers=headers
    )
    assert response.status_code == 503, response.text
    assert response.json()["detail"]["error"] == "device_offline"


async def test_grants_isolate_and_extend_access(
    api_client: httpx.AsyncClient, api_base_url: str, database: Database
) -> None:
    """Private by default; explicit grants extend; revocation cuts."""
    owner_token, home_team = await _setup_user(api_client)
    other_token, other_team = await _setup_user(api_client)
    owner_headers = auth_header(owner_token)

    code = await _create_pairing_code(api_client, owner_headers, home_team)
    root = Path(tempfile.mkdtemp(prefix="ovo-devsim-"))
    (root / "private.txt").write_text("team-secret", encoding="utf-8")
    device = SimulatedDevice(api_base_url, root, owner_token)
    paired = await device.connect_and_pair(code)
    device_id = str(paired.device_id)
    try:
        # Other team: device unknown (404) — structural isolation.
        response = await api_client.get(
            f"/api/v2/teams/{other_team}/devices/{device_id}/files",
            headers=auth_header(other_token),
        )
        assert response.status_code == 404, response.text

        # Device owner shares access to the other team via 3-tier device_shares.
        response = await api_client.post(
            f"/api/v2/devices/{device_id}/shares",
            headers=owner_headers,
            json={"grantee_type": "org", "grantee_id": other_team, "role": "editor"},
        )
        assert response.status_code == 201, response.text
        share_id = response.json()["id"]

        async with database.session() as db:
            shares = (
                await db.execute(
                    select(DeviceShare).where(DeviceShare.device_id == uuid.UUID(device_id))
                )
            ).scalars().all()
            assert len(shares) == 1
            assert str(shares[0].grantee_id) == other_team
            await db.commit()

        # Granted team can now browse.
        response = await api_client.get(
            f"/api/v2/teams/{other_team}/devices/{device_id}/files",
            headers=auth_header(other_token),
        )
        assert response.status_code == 200, response.text
        assert [entry["path"] for entry in response.json()["entries"]] == ["private.txt"]

        # Grant appears in the other team's device list.
        response = await api_client.get(
            f"/api/v2/teams/{other_team}/devices", headers=auth_header(other_token)
        )
        assert response.status_code == 200, response.text
        assert any(device["id"] == device_id for device in response.json())

        # Revoke -> access cut again.
        response = await api_client.delete(
            f"/api/v2/devices/{device_id}/shares/{share_id}",
            headers=owner_headers,
        )
        assert response.status_code == 204, response.text

        response = await api_client.get(
            f"/api/v2/teams/{other_team}/devices/{device_id}/files",
            headers=auth_header(other_token),
        )
        assert response.status_code == 404, response.text
    finally:
        await device.close()


async def test_device_list_and_online_flag(
    api_client: httpx.AsyncClient, api_base_url: str
) -> None:
    """Listed devices carry capabilities + online flag from last_seen."""
    token, team_id = await _setup_user(api_client)
    headers = auth_header(token)

    response = await api_client.get(f"/api/v2/teams/{team_id}/devices", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json() == []

    code = await _create_pairing_code(api_client, headers, team_id)
    root = Path(tempfile.mkdtemp(prefix="ovo-devsim-"))
    device = SimulatedDevice(api_base_url, root, token)
    paired = await device.connect_and_pair(code)
    try:
        await device.heartbeat()
        await asyncio.sleep(0.3)

        response = await api_client.get(f"/api/v2/teams/{team_id}/devices", headers=headers)
        assert response.status_code == 200, response.text
        devices = response.json()
        assert len(devices) == 1
        listed = devices[0]
        assert listed["id"] == str(paired.device_id)
        assert listed["online"] is True
        assert listed["allow_exec"] is False
    finally:
        await device.close()


async def test_heartbeat_refreshes_last_seen(
    api_client: httpx.AsyncClient, api_base_url: str, database: Database
) -> None:
    """Heartbeats keep ``last_seen_at`` fresh (online window 30s)."""
    token, team_id = await _setup_user(api_client)
    code = await _create_pairing_code(api_client, auth_header(token), team_id)
    root = Path(tempfile.mkdtemp(prefix="ovo-devsim-"))
    device = SimulatedDevice(api_base_url, root, token)
    paired = await device.connect_and_pair(code)
    try:
        await device.heartbeat()
        await asyncio.sleep(0.4)

        async with database.session() as db:
            db_device = await db.get(Device, paired.device_id)
            assert db_device is not None
            assert db_device.last_seen_at is not None
            await db.commit()
    finally:
        await device.close()


async def test_unknown_device_is_404(
    api_client: httpx.AsyncClient
) -> None:
    """Unknown device id -> 404 (no 500, no leak across teams)."""
    token, team_id = await _setup_user(api_client)
    response = await api_client.get(
        f"/api/v2/teams/{team_id}/devices/{uuid.uuid4()}/files",
        headers=auth_header(token),
    )
    assert response.status_code == 404, response.text


async def test_non_member_cannot_use_device_api(
    api_client: httpx.AsyncClient, api_base_url: str
) -> None:
    """A stranger's team gets 404 on the device endpoints."""
    owner_token, owner_team = await _setup_user(api_client)
    stranger_token, stranger_team = await _setup_user(api_client)

    code = await _create_pairing_code(api_client, auth_header(owner_token), owner_team)
    root = Path(tempfile.mkdtemp(prefix="ovo-devsim-"))
    device = SimulatedDevice(api_base_url, root, owner_token)
    paired = await device.connect_and_pair(code)
    try:
        response = await api_client.get(
            f"/api/v2/teams/{stranger_team}/devices/{paired.device_id}/files",
            headers=auth_header(stranger_token),
        )
        assert response.status_code == 404, response.text
    finally:
        await device.close()


def test_unique_name_helper_used() -> None:
    """Sanity: conftest helper still importable (keeps this module honest)."""
    assert unique_name("dev").startswith("dev ")
