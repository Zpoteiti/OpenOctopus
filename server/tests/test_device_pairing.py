"""10-minute one-time Device pairing code and hosted installer tests."""

from __future__ import annotations

import hashlib
import subprocess
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.db.models import Device, DevicePairingCode
from openctopus_server.devices.dependencies import get_device_registry
from openctopus_server.services import devices


class _RecordingDeviceRegistry:
    def __init__(self) -> None:
        self.online_ids: set[UUID] = set()
        self.revoked: list[UUID] = []

    async def is_online(self, device_id: UUID, *, user_id: UUID | None) -> bool:
        del user_id
        return device_id in self.online_ids

    async def revoke(self, device_id: UUID) -> bool:
        self.revoked.append(device_id)
        self.online_ids.discard(device_id)
        return True

    async def push_config(self, **kwargs: Any) -> bool:
        del kwargs
        return True

    async def remove_device(self, device_id: UUID) -> bool:
        self.online_ids.discard(device_id)
        return True


async def _register(client: Any, *, email: str) -> dict[str, Any]:
    response = await client.post(
        "/api/auth/register",
        json={"email": email, "password": "testpassword", "name": email.split("@")[0]},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _request_as(
    client: Any,
    identity: dict[str, Any],
    method: str,
    url: str,
    **kwargs: Any,
) -> Any:
    client.cookies.clear()
    headers = dict(kwargs.pop("headers", {}))
    headers["Authorization"] = f"Bearer {identity['jwt']}"
    return await client.request(method, url, headers=headers, **kwargs)


async def test_pairing_code_mint_redeem_single_use_and_token_isolation(
    async_client: Any,
    pg_engine: Any,
) -> None:
    registry = _RecordingDeviceRegistry()
    app = getattr(async_client, "_transport").app
    app.dependency_overrides[get_device_registry] = lambda: registry
    try:
        owner = await _register(async_client, email="pair-owner@example.com")
        other = await _register(async_client, email="pair-other@example.com")

        created = await _request_as(
            async_client,
            owner,
            "POST",
            "/api/devices",
            json={"name": "Office Workstation"},
        )
        assert created.status_code == 201, created.text
        device_id = UUID(created.json()["device"]["id"])
        original_token = created.json()["token"]
        original_hash = hashlib.sha256(original_token.encode("utf-8")).digest()
        registry.online_ids.add(device_id)

        unauth_mint = await async_client.post("/api/devices/office-workstation/pairing-codes")
        assert unauth_mint.status_code == 401

        other_mint = await _request_as(
            async_client,
            other,
            "POST",
            "/api/devices/office-workstation/pairing-codes",
        )
        assert other_mint.status_code in {403, 404}

        # Grant editor role to other and confirm editors still cannot mint pairing codes.
        grant_resp = await _request_as(
            async_client,
            owner,
            "PUT",
            f"/api/devices/{device_id}/grants",
            json={"subject_kind": "user", "subject_id": other["user"]["id"], "role": "editor"},
        )
        assert grant_resp.status_code in {200, 201}, grant_resp.text
        editor_mint = await _request_as(
            async_client,
            other,
            "POST",
            "/api/devices/office-workstation/pairing-codes",
        )
        assert editor_mint.status_code == 403

        # Owner mints a 10-minute one-time pairing code; persistent token & online status stay intact.
        mint = await _request_as(
            async_client,
            owner,
            "POST",
            "/api/devices/office-workstation/pairing-codes",
        )
        assert mint.status_code == 201, mint.text
        mint_body = mint.json()
        code = mint_body["code"]
        assert code.startswith("openoctopus_pair_")
        assert code != original_token
        assert mint_body["expires_in_seconds"] == 600
        assert mint_body["device_name"] == "office-workstation"
        assert "/install.sh" in mint_body["commands"]["unix"]
        assert code in mint_body["commands"]["unix"]
        assert "/install.ps1" in mint_body["commands"]["powershell"]
        assert code in mint_body["commands"]["powershell"]

        async with AsyncSession(pg_engine, expire_on_commit=False) as db:
            db_device = await db.scalar(select(Device).where(Device.id == device_id))
            assert db_device is not None
            assert db_device.token_hash == original_hash
            db_code = await db.scalar(
                select(DevicePairingCode).where(DevicePairingCode.device_id == device_id)
            )
            assert db_code is not None
            assert db_code.code_hash == hashlib.sha256(code.encode("utf-8")).digest()
            assert db_code.consumed_at is None
        assert registry.revoked == []
        assert device_id in registry.online_ids

        # Unauthenticated client exchanges pairing code -> receives fresh persistent token.
        async_client.cookies.clear()
        redeem = await async_client.post("/api/devices/pair", json={"code": code})
        assert redeem.status_code == 200, redeem.text
        redeem_body = redeem.json()
        assert redeem_body["device_id"] == str(device_id)
        assert redeem_body["device_name"] == "office-workstation"
        new_token = redeem_body["token"]
        assert new_token.startswith("openoctopus_dev_")
        assert new_token != original_token
        assert redeem_body["token_hint"] == devices.token_hint(new_token)
        assert registry.revoked == [device_id]

        async with AsyncSession(pg_engine, expire_on_commit=False) as db:
            assert await devices.find_by_token(db, original_token) is None
            found = await devices.find_by_token(db, new_token)
            assert found is not None
            assert found.id == device_id

        # Second attempt with same code fails with 410 device_pairing_code_expired.
        reuse = await async_client.post("/api/devices/pair", json={"code": code})
        assert reuse.status_code == 410
        assert reuse.json()["code"] == "device_pairing_code_expired"
    finally:
        app.dependency_overrides.pop(get_device_registry, None)


async def test_pairing_code_invalid_expired_and_token_regeneration_invalidation(
    async_client: Any,
    pg_engine: Any,
) -> None:
    owner = await _register(async_client, email="pair-expire@example.com")
    created = await _request_as(
        async_client,
        owner,
        "POST",
        "/api/devices",
        json={"name": "Edge Node"},
    )
    assert created.status_code == 201
    device_id = UUID(created.json()["device"]["id"])

    async_client.cookies.clear()
    bad_blank = await async_client.post("/api/devices/pair", json={"code": "   "})
    assert bad_blank.status_code == 400
    assert bad_blank.json()["code"] == "device_pairing_code_invalid"

    bad_unknown = await async_client.post("/api/devices/pair", json={"code": "openoctopus_pair_nope"})
    assert bad_unknown.status_code == 400
    assert bad_unknown.json()["code"] == "device_pairing_code_invalid"

    # Expired pairing code returns 410.
    mint1 = await _request_as(async_client, owner, "POST", "/api/devices/edge-node/pairing-codes")
    assert mint1.status_code == 201
    expired_code = mint1.json()["code"]
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        await db.execute(
            update(DevicePairingCode)
            .where(DevicePairingCode.device_id == device_id)
            .values(expires_at=datetime.now(UTC) - timedelta(seconds=5))
        )
        await db.commit()

    expired_resp = await async_client.post("/api/devices/pair", json={"code": expired_code})
    assert expired_resp.status_code == 410
    assert expired_resp.json()["code"] == "device_pairing_code_expired"

    # Regenerating device token invalidates unconsumed pairing codes.
    mint2 = await _request_as(async_client, owner, "POST", "/api/devices/edge-node/pairing-codes")
    assert mint2.status_code == 201
    pending_code = mint2.json()["code"]
    regen = await _request_as(async_client, owner, "POST", "/api/devices/edge-node/regenerate-token")
    assert regen.status_code == 200

    invalidated_resp = await async_client.post("/api/devices/pair", json={"code": pending_code})
    assert invalidated_resp.status_code == 400
    assert invalidated_resp.json()["code"] == "device_pairing_code_invalid"


async def test_hosted_install_scripts_render_and_validate(
    async_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENOCTOPUS_PUBLIC_BASE_URL", "https://oo.example.com")
    from openctopus_server.config import get_settings

    get_settings.cache_clear()
    try:
        unix_resp = await async_client.get("/install.sh")
        assert unix_resp.status_code == 200
        assert unix_resp.headers["content-type"].startswith("text/x-shellscript")
        assert unix_resp.headers["cache-control"] == "no-store"
        assert "https://oo.example.com" in unix_resp.text
        assert "__OPENOCTOPUS_DEFAULT_SERVER__" not in unix_resp.text
        assert "__OPENOCTOPUS_DEFAULT_VERSION__" not in unix_resp.text
        assert "__OPENOCTOPUS_DEFAULT_REPO__" not in unix_resp.text
        syntax = subprocess.run(
            ["bash", "-n"],
            input=unix_resp.text,
            text=True,
            capture_output=True,
            check=False,
        )
        assert syntax.returncode == 0, syntax.stderr

        ps_resp = await async_client.get("/install.ps1")
        assert ps_resp.status_code == 200
        assert ps_resp.headers["content-type"].startswith("text/plain")
        assert ps_resp.headers["cache-control"] == "no-store"
        assert "https://oo.example.com" in ps_resp.text
        assert "openoctopus-core.exe" in ps_resp.text
        assert "__OPENOCTOPUS_DEFAULT_SERVER__" not in ps_resp.text
        assert "__OPENOCTOPUS_DEFAULT_VERSION__" not in ps_resp.text
        assert "__OPENOCTOPUS_DEFAULT_REPO__" not in ps_resp.text
    finally:
        get_settings.cache_clear()


async def test_install_sh_ignores_legacy_v_prefixed_assets_and_aborts_on_download_failure(
    async_client: Any,
    tmp_path: Any,
) -> None:
    unix_resp = await async_client.get("/install.sh")
    assert unix_resp.status_code == 200
    script_path = tmp_path / "install.sh"
    script_path.write_text(unix_resp.text, encoding="utf-8")

    # Test 1: resolve_release_tag ignores legacy openoctopus-client-v0.0.1-linux-x64.tar.gz.
    releases_json = tmp_path / "releases.json"
    releases_json.write_text(
        '[{"tag_name": "v0.0.1", "draft": false, "assets": [{"name": "openoctopus-client-v0.0.1-linux-x64.tar.gz"}]}]',
        encoding="utf-8",
    )
    prefix = unix_resp.text.split('if [ "$OS" = "macos" ]; then')[0]
    probe = tmp_path / "probe.sh"
    probe.write_text(
        prefix
        + f'\nfetch_releases_json() {{ cat "{releases_json}"; }}\n'
        + 'resolve_release_tag "openoctopus-client-[0-9]+\\.[0-9]+\\.[0-9]+-linux-x64\\.tar\\.gz$"\n',
        encoding="utf-8",
    )
    probe_result = subprocess.run(
        ["bash", str(probe), "--server", "https://oo.example.com", "--pair-code", "openoctopus_pair_test"],
        text=True,
        capture_output=True,
        check=False,
    )
    assert probe_result.returncode != 0

    # Test 2: tray download failure exits cleanly without invoking tar on empty filename.
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    tar_marker = tmp_path / "tar_called"
    fake_curl = fake_bin / "curl"
    fake_curl.write_text("#!/usr/bin/env bash\nexit 22\n", encoding="utf-8")
    fake_curl.chmod(0o755)
    fake_tar = fake_bin / "tar"
    fake_tar.write_text(f'#!/usr/bin/env bash\ntouch "{tar_marker}"\nexit 1\n', encoding="utf-8")
    fake_tar.chmod(0o755)

    run_result = subprocess.run(
        [
            "bash",
            str(script_path),
            "--server",
            "https://oo.example.com",
            "--pair-code",
            "openoctopus_pair_test",
            "--mode",
            "tray",
        ],
        env={
            "PATH": f"{fake_bin}:/usr/bin:/bin",
            "HOME": str(tmp_path),
            "OPENOCTOPUS_DOWNLOAD_BASE_URL": "http://127.0.0.1:9/nowhere",
        },
        text=True,
        capture_output=True,
        check=False,
    )
    assert run_result.returncode != 0
    assert "failed to download" in run_result.stderr
    assert not tar_marker.exists()
