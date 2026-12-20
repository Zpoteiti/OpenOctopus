"""QA P1-5 regression: the team-scoped headless pairing closed loop.

Covers the persistent device credential lifecycle against the REAL server:

- **Code-only pairing**: the one-time 10-minute code alone (no ``--token``)
  registers the device under the code's team and mints a persistent
  ``ovo_dev_...`` credential bound to ``(device_id, team_id)``.
- **Reconnect with the credential**: the SAME device record resumes — no
  Personal-Space drift, no duplicate ``devices`` rows, ``devices.repair`` audit.
- **``GET /api/v2/devices/me``**: the CLI's credential-based status probe.
- **``--token`` compatibility**: JWT/PAT pairing keeps working and also mints
  the credential.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import uuid
from pathlib import Path

import httpx
import websockets
from sqlalchemy import func, select

from ovo_server.core.db import Database
from ovo_server.models import AuditLog, Device, DeviceCredential
from tests.conftest import auth_header, register_user, unique_name
from tests.device_sim import SimulatedDevice


def _ws_base(api_base_url: str) -> str:
    return api_base_url.replace("http://", "ws://").replace("https://", "wss://")


async def _create_team(
    api_client: httpx.AsyncClient, token: str, name: str
) -> str:
    response = await api_client.post(
        "/api/v2/teams", headers=auth_header(token), json={"name": name}
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def _create_pairing_code(
    api_client: httpx.AsyncClient, headers: dict[str, str], team_id: str
) -> str:
    response = await api_client.post(
        f"/api/v2/teams/{team_id}/devices/pairing-codes", headers=headers
    )
    assert response.status_code == 201, response.text
    return str(response.json()["code"])


async def test_code_only_pairing_mints_credential(
    api_client: httpx.AsyncClient, api_base_url: str, database: Database
) -> None:
    """NO token at all: the code alone pairs and mints the device credential."""
    token, _ = await register_user(api_client, display_name="CodeOnly")
    team_id = await _create_team(api_client, token, unique_name("CodeOnly Corp"))
    code = await _create_pairing_code(api_client, auth_header(token), team_id)

    # Connect WITHOUT any token parameter (pure code-only flow).
    url = _ws_base(api_base_url) + "/api/v2/devices/ws"
    async with websockets.connect(url) as ws:
        await ws.send(
            json.dumps(
                {
                    "type": "pair",
                    "pairing_code": code,
                    "device_name": "code-only-box",
                    "platform": "linux-headless",
                }
            )
        )
        frame = json.loads(await ws.recv())

    assert frame["type"] == "paired", frame
    assert frame["team_id"] == team_id
    credential = frame.get("device_credential")
    assert isinstance(credential, str) and credential.startswith("ovo_dev_")

    async with database.session() as db:
        device = await db.get(Device, uuid.UUID(frame["device_id"]))
        assert device is not None
        assert str(device.team_id) == team_id
        assert device.name == "code-only-box"

        creds = (
            await db.execute(
                select(DeviceCredential).where(
                    DeviceCredential.device_id == device.id
                )
            )
        ).scalars().all()
        assert len(creds) == 1
        # Hash-only storage (PAT discipline): the plaintext never persists.
        assert creds[0].token_hash == hashlib.sha256(credential.encode()).hexdigest()
        assert credential not in creds[0].token_hash
        await db.commit()


async def test_reconnect_with_credential_keeps_same_device(
    api_client: httpx.AsyncClient, api_base_url: str, database: Database
) -> None:
    """Restart/reconnect with the credential resumes the SAME (device, team)."""
    token, _ = await register_user(api_client, display_name="Reconnector")
    team_id = await _create_team(api_client, token, unique_name("Reconnect Corp"))
    code = await _create_pairing_code(api_client, auth_header(token), team_id)

    # First pairing with a user token (classic flow) — mints the credential.
    root = Path(tempfile.mkdtemp(prefix="ovo-devsim-"))
    device = SimulatedDevice(api_base_url, root, token)
    paired = await device.connect_and_pair(code, device_name="stable-box", platform="linux")
    try:
        assert paired.device_credential is not None
        assert paired.device_credential.startswith("ovo_dev_")
        first_device_id = str(paired.device_id)
        credential = paired.device_credential
        await device.close()

        # Reconnect with ONLY the credential + the (now stale) saved code and
        # the saved device_id — exactly what the engine does after a restart.
        stale_code = code  # single-use: already redeemed above
        url = _ws_base(api_base_url) + f"/api/v2/devices/ws?token={credential}"
        async with websockets.connect(url) as ws:
            await ws.send(
                json.dumps(
                    {
                        "type": "pair",
                        "pairing_code": stale_code,
                        "device_name": "stable-box",
                        "platform": "linux",
                        "device_id": first_device_id,
                    }
                )
            )
            frame = json.loads(await ws.recv())

        assert frame["type"] == "paired", frame
        assert frame["device_id"] == first_device_id  # SAME record
        assert frame["team_id"] == team_id  # SAME team — never drifts

        async with database.session() as db:
            count = await db.scalar(
                select(func.count(Device.id)).where(
                    Device.team_id == uuid.UUID(team_id),
                    Device.name == "stable-box",
                )
            )
            assert count == 1  # no duplicate device rows

            audits = (
                await db.execute(
                    select(AuditLog).where(
                        AuditLog.action == "devices.repair",
                        AuditLog.team_id == uuid.UUID(team_id),
                    )
                )
            ).scalars().all()
            assert len(audits) == 1
            await db.commit()
    finally:
        await device.close()


async def test_devices_me_probe_with_credential(
    api_client: httpx.AsyncClient, api_base_url: str
) -> None:
    """``GET /api/v2/devices/me`` answers the CLI's status probe."""
    token, _ = await register_user(api_client, display_name="ProbeUser")
    team_id = await _create_team(api_client, token, unique_name("Probe Corp"))
    code = await _create_pairing_code(api_client, auth_header(token), team_id)

    root = Path(tempfile.mkdtemp(prefix="ovo-devsim-"))
    device = SimulatedDevice(api_base_url, root, token)
    paired = await device.connect_and_pair(code, device_name="probe-box", platform="linux")
    try:
        credential = paired.device_credential
        assert credential is not None

        # With the credential -> own record + online state.
        response = await api_client.get(
            "/api/v2/devices/me",
            headers={"Authorization": f"Bearer {credential}"},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["device_id"] == str(paired.device_id)
        assert body["team_id"] == team_id
        assert body["name"] == "probe-box"
        assert body["online"] is True

        # Without a credential -> 401 (device credential required).
        bare = await api_client.get("/api/v2/devices/me")
        assert bare.status_code == 401
    finally:
        await device.close()


async def test_token_pairing_still_mints_credential(
    api_client: httpx.AsyncClient, api_base_url: str
) -> None:
    """Compatibility: the classic ``--token`` flow keeps working AND mints."""
    token, _ = await register_user(api_client, display_name="CompatUser")
    team_id = await _create_team(api_client, token, unique_name("Compat Corp"))
    code = await _create_pairing_code(api_client, auth_header(token), team_id)

    root = Path(tempfile.mkdtemp(prefix="ovo-devsim-"))
    device = SimulatedDevice(api_base_url, root, token)
    paired = await device.connect_and_pair(code, device_name="compat-box", platform="linux")
    try:
        assert paired.name == "compat-box"
        assert str(paired.team_id) == team_id
        assert paired.device_credential is not None
        assert paired.device_credential.startswith("ovo_dev_")
    finally:
        await device.close()
