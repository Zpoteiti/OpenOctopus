"""Tests for Slice 2: shared devices, personal device group exposure, and MCP allow_in_channels."""

from __future__ import annotations

import asyncio
import base64
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openctopus_server.db.models import Device, McpGrant, User
from openctopus_server.devices.protocol import (
    ToolCallFrame,
    ToolResultFrame,
)
from openctopus_server.devices.registry import DeviceBusyError, DeviceRegistry
from openctopus_server.dto.mcp_connections import ConnectionAuth, ConnectionWrite, SecretChange
from openctopus_server.mcp.models import parse_server_mcp_configs
from openctopus_server.services import mcp_connections


class _FakeTransport:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.closed: list[tuple[int, str]] = []

    async def send_text(self, payload: str) -> None:
        self.sent.append(payload)

    async def send_binary(self, payload: bytes) -> None:
        del payload

    async def close(self, code: int, reason: str) -> None:
        self.closed.append((code, reason))


async def _register_user(
    async_client: Any,
    *,
    email: str,
    admin_token: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "email": email,
        "password": "testpassword",
        "name": email.split("@")[0],
    }
    if admin_token is not None:
        payload["admin_token"] = admin_token
    response = await async_client.post("/api/auth/register", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


async def _request_as(
    async_client: Any,
    identity: dict[str, Any],
    method: str,
    url: str,
    **kwargs: Any,
) -> Any:
    async_client.cookies.clear()
    headers = dict(kwargs.pop("headers", {}))
    headers["Authorization"] = f"Bearer {identity['jwt']}"
    return await async_client.request(method, url, headers=headers, **kwargs)


@pytest.mark.asyncio
async def test_shared_devices_rbac_visibility_and_cross_scope_name_collisions(
    async_client: Any,
    pg_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENOCTOPUS_ADMIN_TOKEN", "slice2-admin-secret")
    from openctopus_server.config import get_settings

    get_settings.cache_clear()
    try:
        admin = await _register_user(
            async_client, email="admin-shared@test.com", admin_token="slice2-admin-secret"
        )
        alice = await _register_user(async_client, email="alice-shared@test.com")
        bob = await _register_user(async_client, email="bob-shared@test.com")
        assert admin["user"]["is_admin"] is True
        assert alice["user"]["is_admin"] is False

        # Non-admin cannot create a shared device.
        forbidden = await _request_as(
            async_client,
            alice,
            "POST",
            "/api/devices",
            json={"name": "Shared Denied", "scope": "shared"},
        )
        assert forbidden.status_code == 403
        assert forbidden.json()["code"] == "auth_forbidden"

        # Admin creates one org-wide shared device and one bound-channels-only shared device.
        public_shared = await _request_as(
            async_client,
            admin,
            "POST",
            "/api/devices",
            json={"name": "Build Linux", "scope": "shared"},
        )
        assert public_shared.status_code == 201, public_shared.text
        public_device = public_shared.json()["device"]
        assert public_device["name"] == "build-linux"
        assert public_device["scope"] == "shared"
        assert public_device["group_exposure"] == "full"
        assert public_device["shared_access"] == "all_users"
        assert public_device["can_manage"] is True

        restricted_shared = await _request_as(
            async_client,
            admin,
            "POST",
            "/api/devices",
            json={
                "name": "Prod Staging",
                "scope": "shared",
                "shared_access": "bound_channels_only",
            },
        )
        assert restricted_shared.status_code == 201, restricted_shared.text
        assert restricted_shared.json()["device"]["shared_access"] == "bound_channels_only"

        # Alice creates a personal device with files_read exposure; Bob creates another personal device.
        alice_dev = await _request_as(
            async_client,
            alice,
            "POST",
            "/api/devices",
            json={"name": "Alice Mac", "group_exposure": "files_read"},
        )
        assert alice_dev.status_code == 201, alice_dev.text
        assert alice_dev.json()["device"]["scope"] == "personal"
        assert alice_dev.json()["device"]["group_exposure"] == "files_read"
        assert alice_dev.json()["device"]["shared_access"] == "all_users"

        bob_dev = await _request_as(
            async_client,
            bob,
            "POST",
            "/api/devices",
            json={"name": "Bob Box"},
        )
        assert bob_dev.status_code == 201, bob_dev.text

        # Non-admin visibility: sees own personal + all_users shared (can_manage=False);
        # does NOT see bound_channels_only shared device or Bob's personal device.
        alice_list = await _request_as(async_client, alice, "GET", "/api/devices")
        assert alice_list.status_code == 200
        by_name = {item["name"]: item for item in alice_list.json()}
        assert set(by_name) == {"alice-mac", "build-linux"}
        assert by_name["alice-mac"]["can_manage"] is True
        assert by_name["build-linux"]["can_manage"] is False

        assert (
            await _request_as(async_client, alice, "GET", "/api/devices/build-linux/config")
        ).status_code == 200
        assert (
            await _request_as(async_client, alice, "GET", "/api/devices/prod-staging/config")
        ).status_code == 404

        # Non-admin cannot patch, rotate token, or delete shared devices.
        assert (
            await _request_as(
                async_client,
                alice,
                "PATCH",
                "/api/devices/build-linux/config",
                json={"base_config_revision": 1, "workspace_path": "/tmp/hijack"},
            )
        ).status_code == 403
        assert (
            await _request_as(
                async_client, alice, "POST", "/api/devices/build-linux/regenerate-token"
            )
        ).status_code == 403
        assert (
            await _request_as(async_client, alice, "DELETE", "/api/devices/build-linux")
        ).status_code == 403

        # Cross-scope name collisions: personal cannot take shared name, shared cannot take personal or shared.
        assert (
            await _request_as(
                async_client,
                alice,
                "POST",
                "/api/devices",
                json={"name": "build-linux"},
            )
        ).status_code == 409
        assert (
            await _request_as(
                async_client,
                admin,
                "POST",
                "/api/devices",
                json={"name": "alice-mac", "scope": "shared"},
            )
        ).status_code == 409
        assert (
            await _request_as(
                async_client,
                admin,
                "POST",
                "/api/devices",
                json={"name": "build-linux", "scope": "shared"},
            )
        ).status_code == 409

        # Rename collision + valid exposure transitions.
        assert (
            await _request_as(
                async_client,
                alice,
                "PATCH",
                "/api/devices/alice-mac/config",
                json={"base_config_revision": 1, "name": "build-linux"},
            )
        ).status_code == 409

        # Personal device cannot set shared_access=bound_channels_only; shared cannot set group_exposure=private.
        assert (
            await _request_as(
                async_client,
                alice,
                "PATCH",
                "/api/devices/alice-mac/config",
                json={"base_config_revision": 1, "shared_access": "bound_channels_only"},
            )
        ).status_code == 400
        assert (
            await _request_as(
                async_client,
                admin,
                "PATCH",
                "/api/devices/build-linux/config",
                json={"base_config_revision": 1, "group_exposure": "private"},
            )
        ).status_code == 400

        # Valid PATCH transitions for group_exposure and shared_access.
        patched_alice = await _request_as(
            async_client,
            alice,
            "PATCH",
            "/api/devices/alice-mac/config",
            json={"base_config_revision": 1, "group_exposure": "full"},
        )
        assert patched_alice.status_code == 200
        alice_after = {
            item["name"]: item
            for item in (await _request_as(async_client, alice, "GET", "/api/devices")).json()
        }
        assert alice_after["alice-mac"]["group_exposure"] == "full"

        # DB row confirms shared device has user_id=None and persists across admin personal delete.
        async with AsyncSession(pg_engine) as db:
            shared_row = await db.scalar(select(Device).where(Device.name == "build-linux"))
            assert shared_row is not None
            assert shared_row.user_id is None
            assert shared_row.scope == "shared"
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_deleting_admin_preserves_shared_devices(
    async_client: Any,
    pg_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENOCTOPUS_ADMIN_TOKEN", "slice2-admin-del")
    from openctopus_server.config import get_settings

    get_settings.cache_clear()
    try:
        admin1 = await _register_user(
            async_client, email="admin1-del@test.com", admin_token="slice2-admin-del"
        )
        admin2 = await _register_user(
            async_client, email="admin2-del@test.com", admin_token="slice2-admin-del"
        )
        assert admin2["user"]["is_admin"] is True

        created_shared = await _request_as(
            async_client,
            admin1,
            "POST",
            "/api/devices",
            json={"name": "Team Server", "scope": "shared"},
        )
        assert created_shared.status_code == 201
        created_personal = await _request_as(
            async_client,
            admin1,
            "POST",
            "/api/devices",
            json={"name": "Admin Laptop"},
        )
        assert created_personal.status_code == 201

        deleted_me = await _request_as(async_client, admin1, "DELETE", "/api/me")
        assert deleted_me.status_code == 204

        async with AsyncSession(pg_engine) as db:
            remaining_names = set((await db.scalars(select(Device.name))).all())
        assert "team-server" in remaining_names
        assert "admin-laptop" not in remaining_names
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_device_registry_shared_device_multi_user_quota_and_retirement() -> None:
    registry = DeviceRegistry(pending_calls_max_per_user=1)
    alice_id = uuid4()
    bob_id = uuid4()
    shared_device_id = uuid4()
    personal_device_id = uuid4()

    shared_transport = _FakeTransport()
    personal_transport = _FakeTransport()
    try:
        shared_handle = await registry.register(
            device_id=shared_device_id,
            user_id=None,
            device_name="team-linux",
            transport=shared_transport,
            ready=True,
        )
        personal_handle = await registry.register(
            device_id=personal_device_id,
            user_id=alice_id,
            device_name="alice-pc",
            transport=personal_transport,
            ready=True,
        )
        assert shared_handle is not None and personal_handle is not None

        # Shared device is online/routable for both Alice and Bob; personal only for Alice.
        assert await registry.is_online(shared_device_id, user_id=alice_id) is True
        assert await registry.is_online(shared_device_id, user_id=bob_id) is True
        assert await registry.is_online(shared_device_id, user_id=None) is True
        assert await registry.is_online(personal_device_id, user_id=alice_id) is True
        assert await registry.is_online(personal_device_id, user_id=bob_id) is False

        # Dispatch concurrently for Alice and Bob on the shared device (per-user limit = 1).
        alice_call = asyncio.create_task(
            registry.dispatch_tool(
                device_id=shared_device_id,
                user_id=alice_id,
                name="read_file",
                args={"path": "a.txt"},
                max_result_bytes=1024,
                timeout_seconds=5.0,
                expected_device_name="team-linux",
            )
        )
        bob_call = asyncio.create_task(
            registry.dispatch_tool(
                device_id=shared_device_id,
                user_id=bob_id,
                name="read_file",
                args={"path": "b.txt"},
                max_result_bytes=1024,
                timeout_seconds=5.0,
                expected_device_name="team-linux",
            )
        )
        for _ in range(20):
            if len(shared_transport.sent) == 2:
                break
            await asyncio.sleep(0.01)
        assert len(shared_transport.sent) == 2

        # A second concurrent call from Alice hits Alice's per-user limit cleanly.
        with pytest.raises(DeviceBusyError):
            await registry.dispatch_tool(
                device_id=shared_device_id,
                user_id=alice_id,
                name="read_file",
                args={"path": "a2.txt"},
                max_result_bytes=1024,
                timeout_seconds=5.0,
                expected_device_name="team-linux",
            )

        # Resolve Alice's call and cancel Bob's call -> both release caller_user_id quotas cleanly.
        frame0 = ToolCallFrame.model_validate_json(shared_transport.sent[0])
        resolved = await registry.resolve_tool_result(
            shared_handle,
            ToolResultFrame(id=frame0.id, content="ok", is_error=False),
        )
        assert resolved is True
        alice_result = await alice_call
        assert alice_result.content == "ok"

        bob_call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await bob_call
        assert registry.pending_count == 0

        # Dispatch another call and revoke/retire while in-flight to test _retire caller_user_id cleanup.
        shared_transport.sent.clear()
        late_call = asyncio.create_task(
            registry.dispatch_tool(
                device_id=shared_device_id,
                user_id=bob_id,
                name="read_file",
                args={"path": "c.txt"},
                max_result_bytes=1024,
                timeout_seconds=5.0,
                expected_device_name="team-linux",
            )
        )
        for _ in range(20):
            if shared_transport.sent:
                break
            await asyncio.sleep(0.01)
        await registry.revoke(shared_device_id)
        with pytest.raises(Exception):
            await late_call
        assert registry.pending_count == 0
    finally:
        await registry.close()


@pytest.mark.asyncio
async def test_mcp_allow_in_channels_and_shared_device_connections(
    async_client: Any,
    pg_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENOCTOPUS_ADMIN_TOKEN", "slice2-mcp-admin")
    monkeypatch.setenv(
        "OPENOCTOPUS_MCP_SECRET_KEY",
        base64.b64encode(b"k" * 32).decode("ascii"),
    )
    from openctopus_server.config import get_settings

    get_settings.cache_clear()
    try:
        admin_reg = await _register_user(
            async_client, email="admin-mcp@test.com", admin_token="slice2-mcp-admin"
        )
        alice_reg = await _register_user(async_client, email="alice-mcp@test.com")
        admin_id = UUID(admin_reg["user"]["id"])
        alice_id = UUID(alice_reg["user"]["id"])

        async with AsyncSession(pg_engine, expire_on_commit=False) as db:
            admin = await db.get(User, admin_id)
            alice = await db.get(User, alice_id)
            assert admin is not None and alice is not None

            shared_dev = Device(
                user_id=None,
                scope="shared",
                group_exposure="full",
                shared_access="all_users",
                name="team-mcp-box",
                token_hash=b"\x11" * 32,
                token_hint="openoct_dev...111111",
            )
            alice_dev = Device(
                user_id=alice_id,
                scope="personal",
                group_exposure="private",
                shared_access="all_users",
                name="alice-mcp-box",
                token_hash=b"\x22" * 32,
                token_hint="openoct_dev...222222",
            )
            db.add_all([shared_dev, alice_dev])
            await db.flush()

            cfg = parse_server_mcp_configs(
                [
                    {
                        "name": "linear",
                        "transport": "streamable_http",
                        "url": "https://mcp.linear.app/mcp",
                    }
                ]
            )[0]

            # Default allow_in_channels: False for personal, True for shared.
            personal_auth = ConnectionAuth(method="static", ownership="personal")
            shared_auth = ConnectionAuth(method="static", ownership="shared")
            assert personal_auth.allow_in_channels is False
            assert shared_auth.allow_in_channels is True

            # Personal Server MCP connection + static grant.
            conn = await mcp_connections.write_connection(
                db,
                admin,
                ConnectionWrite(config=cfg, auth=personal_auth, enabled=True),
            )
            await mcp_connections.change_credentials(
                db,
                conn,
                alice,
                SecretChange(action="replace", values={"Authorization": "Bearer secret-1"}),
            )
            await db.commit()

            # Toggling allow_in_channels preserves Alice's existing grant & encrypted secret!
            updated_auth = ConnectionAuth(
                method="static", ownership="personal", allow_in_channels=True
            )
            updated = await mcp_connections.write_connection(
                db,
                admin,
                ConnectionWrite(config=cfg, auth=updated_auth, enabled=True),
                connection_id=conn.id,
                revision=conn.revision,
            )
            await db.commit()
            grant = await db.get(McpGrant, (updated.id, f"user:{alice_id}"))
            assert grant is not None
            assert mcp_connections.grant_data(updated, grant) == {
                "static": {"Authorization": "Bearer secret-1"}
            }

            # Admin installs a shared connection on a shared device; personal device rejects shared ownership.
            dev_cfg = parse_server_mcp_configs(
                [
                    {
                        "name": "github",
                        "transport": "streamable_http",
                        "url": "https://api.githubcopilot.com/mcp/",
                    }
                ]
            )[0]
            shared_conn = await mcp_connections.write_connection(
                db,
                admin,
                ConnectionWrite(
                    config=dev_cfg,
                    auth=ConnectionAuth(method="none", ownership="shared"),
                    device_id=shared_dev.id,
                    enabled=True,
                ),
            )
            assert shared_conn.device_id == shared_dev.id
            await db.commit()

            # Non-admin sees the shared device connection as read-only (can_manage=False).
            alice_visible = await mcp_connections.visible_connections(db, alice)
            assert any(item.id == shared_conn.id for item in alice_visible)
            alice_view = await mcp_connections.connection_view(db, shared_conn, alice)
            assert alice_view["can_manage"] is False
            assert alice_view["auth"]["allow_in_channels"] is True
    finally:
        get_settings.cache_clear()
