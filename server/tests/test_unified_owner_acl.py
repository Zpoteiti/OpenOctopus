"""Integration & unit tests for Unified Single-Owner + User/Channel ACL model."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openctopus_server.chat.device_snapshot import load_owner_device_snapshot
from openctopus_server.db.models import (
    Device,
    McpConnection,
    User,
    Workspace,
    WorkspaceGrant,
)
from openctopus_server.devices.mcp_catalog import build_persisted_catalog
from openctopus_server.devices.mcp_models import SourceMcpCatalog, StdioMcpServerConfig
from openctopus_server.devices.mcp_routes import (
    build_owner_mcp_snapshot,
    build_with_conflicting_devices_dropped,
)
from openctopus_server.devices.protocol import ToolResultFrame, new_uuid7
from openctopus_server.devices.registry import DeviceRegistry
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import WorkspaceError
from openctopus_server.services import acl, devices, users
from openctopus_server.services.devices import (
    DEFAULT_ENV_ALLOWLIST,
    DEFAULT_SSRF_DENYLIST,
    is_path_within_device_workspace,
)
from openctopus_server.tools.base import Tool, ToolContext, ToolResult, ToolRoutingMode
from openctopus_server.tools.file_transfer import FileTransferTool
from openctopus_server.tools.registry import ResolvedDeviceTarget, ToolRegistry
from openctopus_server.workspace.fs import WorkspaceTarget
from openctopus_server.workspace.service import WorkspaceService


class _StubWorkspaceFS:
    def __init__(self) -> None:
        self.purged: list[str] = []

    async def purge_workspace(self, target: WorkspaceTarget) -> None:
        prefix = "users" if target.kind == "personal" else "workspaces"
        self.purged.append(f"{prefix}/{target.id}/")

    async def retire_workspace(self, target: WorkspaceTarget) -> None:
        pass

    async def reactivate_workspace(self, target: WorkspaceTarget) -> None:
        pass

    async def forget_workspace(self, target: WorkspaceTarget) -> None:
        pass


class _DummyTool(Tool):
    def __init__(
        self,
        tool_name: str,
        *,
        routing_mode: ToolRoutingMode = ToolRoutingMode.ROUTING_ONLY,
    ) -> None:
        self._name = tool_name
        self.routing_mode = routing_mode

    def name(self) -> str:
        return self._name

    def schema(self) -> dict[str, Any]:
        return {
            "name": self._name,
            "description": self._name,
            "input_schema": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
            },
        }

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        del args, ctx
        return ToolResult(content="ok")


@dataclass
class _DeviceDispatchCall:
    device_id: UUID
    user_id: UUID
    name: str
    expected_device_name: str | None
    args: dict[str, object]


class _RecordingDeviceDispatcher:
    def __init__(self) -> None:
        self.calls: list[_DeviceDispatchCall] = []

    async def dispatch_tool(
        self,
        *,
        device_id: UUID,
        user_id: UUID,
        name: str,
        args: dict[str, object],
        max_result_bytes: int,
        timeout_seconds: float,
        expected_device_name: str | None = None,
        chat_session_id: UUID | None = None,
        on_issued: Any = None,
    ) -> ToolResultFrame:
        del max_result_bytes, timeout_seconds, chat_session_id
        if on_issued is not None:
            on_issued()
        self.calls.append(
            _DeviceDispatchCall(
                device_id=device_id,
                user_id=user_id,
                name=name,
                expected_device_name=expected_device_name,
                args=dict(args),
            )
        )
        content = (
            json.dumps(
                {
                    "ok": True,
                    "operation": name,
                    "device": expected_device_name,
                    "requested_path": str(args.get("path", "")),
                    "canonical_path": str(args.get("path", "")),
                }
            )
            if name == "write_file"
            else f"device-ok:{expected_device_name}"
        )
        return ToolResultFrame(
            id=new_uuid7(),
            content=content,
            is_error=False,
        )

    async def dispatch_mcp_tool(self, **kwargs: Any) -> ToolResultFrame:
        del kwargs
        raise AssertionError("not expected in this test")


async def _register_user(
    client: AsyncClient,
    *,
    email: str,
    name: str,
    is_admin: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "email": email,
        "password": "testpassword",
        "name": name,
    }
    if is_admin:
        payload["admin_token"] = "dev-admin-token"
    resp = await client.post("/api/auth/register", json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _login(client: AsyncClient, email: str) -> None:
    resp = await client.post(
        "/api/auth/login",
        json={"email": email, "password": "testpassword"},
    )
    assert resp.status_code == 200, resp.text


async def test_user_and_channel_grants_combine_as_max_role_in_dm_and_channel(
    async_client: AsyncClient,
    pg_engine: AsyncEngine,
) -> None:
    await _register_user(async_client, email="owner@example.com", name="Owner", is_admin=True)
    alice = await _register_user(async_client, email="alice@example.com", name="Alice")
    bob = await _register_user(async_client, email="bob@example.com", name="Bob")
    outsider = await _register_user(async_client, email="outsider@example.com", name="Outsider")

    await _login(async_client, "owner@example.com")
    dev_resp = await async_client.post(
        "/api/devices",
        json={"name": "build-box", "workspace_path": "~/openoctopus/workspace"},
    )
    assert dev_resp.status_code == 201, dev_resp.text
    device_id = UUID(dev_resp.json()["device"]["id"])

    ws_resp = await async_client.post(
        "/api/workspaces",
        json={"name": "Shared Docs", "quota_bytes": 10_000_000},
    )
    assert ws_resp.status_code == 201, ws_resp.text
    workspace_id = UUID(ws_resp.json()["id"])
    workspace_ref = ws_resp.json()["ref"]

    bind_resp = await async_client.post(
        "/api/channel-bindings",
        json={"platform": "discord", "chat_id": "chan-acl", "display_name": "#acl"},
    )
    assert bind_resp.status_code == 201, bind_resp.text
    binding_id = UUID(bind_resp.json()["id"])

    # Add Alice & Bob as channel members
    for member_id in (alice["user"]["id"], bob["user"]["id"]):
        resp = await async_client.put(f"/api/channel-bindings/{binding_id}/members/{member_id}")
        assert resp.status_code == 200

    # Grant Alice direct viewer and channel editor on both Device and Workspace
    assert (
        await async_client.put(
            f"/api/devices/{device_id}/grants",
            json={"subject_kind": "user", "subject_id": alice["user"]["id"], "role": "viewer"},
        )
    ).status_code == 200
    assert (
        await async_client.put(
            f"/api/devices/{device_id}/grants",
            json={"subject_kind": "channel", "subject_id": str(binding_id), "role": "editor"},
        )
    ).status_code == 200
    assert (
        await async_client.put(
            f"/api/workspaces/{workspace_ref}/grants",
            json={"subject_kind": "user", "subject_id": alice["user"]["id"], "role": "viewer"},
        )
    ).status_code == 200
    assert (
        await async_client.put(
            f"/api/workspaces/{workspace_ref}/grants",
            json={"subject_kind": "channel", "subject_id": str(binding_id), "role": "editor"},
        )
    ).status_code == 200

    alice_id = UUID(alice["user"]["id"])
    bob_id = UUID(bob["user"]["id"])
    outsider_id = UUID(outsider["user"]["id"])

    async with AsyncSession(pg_engine) as db:
        device_row = await db.get(Device, device_id)
        ws_row = await db.get(Workspace, workspace_id)
        assert device_row is not None and ws_row is not None
        # Both DM/Web (current_channel_binding_id=None) and channel take max(direct, channel)
        assert await acl.resolve_device_role(db, device=device_row, user_id=alice_id) == "editor"
        assert (
            await acl.resolve_device_role(
                db, device=device_row, user_id=alice_id, current_channel_binding_id=binding_id
            )
            == "editor"
        )
        assert await acl.resolve_device_role(db, device=device_row, user_id=bob_id) == "editor"
        assert await acl.resolve_device_role(db, device=device_row, user_id=outsider_id) == "none"

        assert await acl.resolve_workspace_role(db, workspace=ws_row, user_id=alice_id) == "editor"
        assert await acl.resolve_workspace_role(db, workspace=ws_row, user_id=bob_id) == "editor"
        assert await acl.resolve_workspace_role(db, workspace=ws_row, user_id=outsider_id) == "none"

    # Revoke channel grants -> Alice falls back to viewer, Bob loses access
    assert (
        await async_client.delete(f"/api/devices/{device_id}/grants/channel/{binding_id}")
    ).status_code == 204
    assert (
        await async_client.delete(f"/api/workspaces/{workspace_ref}/grants/channel/{binding_id}")
    ).status_code == 204

    async with AsyncSession(pg_engine) as db:
        device_row = await db.get(Device, device_id)
        ws_row = await db.get(Workspace, workspace_id)
        assert device_row is not None and ws_row is not None
        assert await acl.resolve_device_role(db, device=device_row, user_id=alice_id) == "viewer"
        assert await acl.resolve_device_role(db, device=device_row, user_id=bob_id) == "none"
        assert await acl.resolve_workspace_role(db, workspace=ws_row, user_id=alice_id) == "viewer"
        assert await acl.resolve_workspace_role(db, workspace=ws_row, user_id=bob_id) == "none"


async def test_device_viewer_and_editor_boundaries_rest_and_tool_registry(
    async_client: AsyncClient,
    pg_engine: AsyncEngine,
) -> None:
    owner = await _register_user(async_client, email="devowner@example.com", name="Owner")
    viewer = await _register_user(async_client, email="devviewer@example.com", name="Viewer")
    editor = await _register_user(async_client, email="deveditor@example.com", name="Editor")

    await _login(async_client, "devowner@example.com")
    created = (
        await async_client.post(
            "/api/devices",
            json={
                "name": "lab-host",
                "workspace_path": "~/openoctopus/workspace",
                "restrict_to_workspace": False,
            },
        )
    ).json()
    device_id = UUID(created["device"]["id"])

    await async_client.put(
        f"/api/devices/{device_id}/grants",
        json={"subject_kind": "user", "subject_id": viewer["user"]["id"], "role": "viewer"},
    )
    await async_client.put(
        f"/api/devices/{device_id}/grants",
        json={"subject_kind": "user", "subject_id": editor["user"]["id"], "role": "editor"},
    )

    # Tool schemas: viewer gets read-only routing and is excluded from CLIENT_ONLY & dst
    file_transfer = FileTransferTool(
        pg_engine, WorkspaceService(_StubWorkspaceFS()), DeviceRegistry(), _StubWorkspaceFS()  # type: ignore[arg-type]
    )
    dispatcher = _RecordingDeviceDispatcher()
    owner_id = UUID(owner["user"]["id"])
    viewer_id = UUID(viewer["user"]["id"])
    editor_id = UUID(editor["user"]["id"])

    async def _resolve_target(user_id: UUID, site: str) -> ResolvedDeviceTarget | None:
        del user_id, site
        role = "viewer" if current_actor == viewer_id else "editor"
        return ResolvedDeviceTarget(
            device_id=device_id,
            owner_id=owner_id,
            canonical_name="lab-host",
            role=role,
            workspace_path="~/openoctopus/workspace",
        )

    current_actor = viewer_id
    registry = ToolRegistry(
        (
            _DummyTool("read_file", routing_mode=ToolRoutingMode.ROUTING_ONLY),
            _DummyTool("write_file", routing_mode=ToolRoutingMode.ROUTING_ONLY),
            _DummyTool("exec", routing_mode=ToolRoutingMode.CLIENT_ONLY),
            file_transfer,
        ),
        device_resolver=_resolve_target,
    )

    # Dummy MCP catalog on owner
    mcp_catalog = build_persisted_catalog(
        [StdioMcpServerConfig(name="srv", transport="stdio", command="echo")],
        SourceMcpCatalog.model_validate(
            {
                "version": 1,
                "servers": [
                    {
                        "name": "srv",
                        "tools": [
                            {
                                "raw_name": "ping",
                                "description": "ping",
                                "input_schema": {"type": "object", "properties": {}},
                            }
                        ],
                    }
                ],
            }
        ),
        entry_id_factory=new_uuid7,
    )
    del mcp_catalog

    viewer_schemas = registry.get_tool_schemas(
        tool_profile="owner_full",
        device_names=(),
        read_only_device_names=("lab-host",),
    )
    by_name = {schema["name"]: schema for schema in viewer_schemas}
    assert "exec" not in by_name
    assert by_name["read_file"]["input_schema"]["properties"]["openoctopus_device"]["enum"] == [
        "server",
        "lab-host",
    ]
    assert by_name["write_file"]["input_schema"]["properties"]["openoctopus_device"]["enum"] == [
        "server"
    ]
    ft_props = by_name["file_transfer"]["input_schema"]["properties"]
    assert "lab-host" in ft_props["openoctopus_src_device"]["enum"]
    assert "lab-host" not in ft_props["openoctopus_dst_device"]["enum"]

    # Viewer lexical path confinement even when restrict_to_workspace=False
    assert is_path_within_device_workspace("~/openoctopus/workspace", "sub/notes.md")
    assert not is_path_within_device_workspace(
        "~/openoctopus/workspace", "~/openoctopus/workspace/../etc/passwd"
    )
    assert not is_path_within_device_workspace("~/openoctopus/workspace", "/etc/passwd")

    viewer_ctx = ToolContext(
        user_id=viewer_id,
        session_id=uuid4(),
        device_targets={"lab-host": device_id},
    )
    blocked_exec = await registry.execute(
        name="exec",
        args={"openoctopus_device": "lab-host", "command": "echo hi"},
        ctx=viewer_ctx,
        device_targets={"lab-host": device_id},
        device_registry=dispatcher,  # type: ignore[arg-type]
    )
    assert blocked_exec.is_error and blocked_exec.code is ErrorCode.TOOL_NOT_ALLOWED

    blocked_write = await registry.execute(
        name="write_file",
        args={"openoctopus_device": "lab-host", "path": "a.txt"},
        ctx=viewer_ctx,
        device_targets={"lab-host": device_id},
        device_registry=dispatcher,  # type: ignore[arg-type]
    )
    assert blocked_write.is_error and blocked_write.code is ErrorCode.TOOL_NOT_ALLOWED

    blocked_escape = await registry.execute(
        name="read_file",
        args={"openoctopus_device": "lab-host", "path": "~/openoctopus/workspace/../etc/passwd"},
        ctx=viewer_ctx,
        device_targets={"lab-host": device_id},
        device_registry=dispatcher,  # type: ignore[arg-type]
    )
    assert blocked_escape.is_error and blocked_escape.code is ErrorCode.TOOL_PATH_OUTSIDE_WORKSPACE

    allowed_read = await registry.execute(
        name="read_file",
        args={"openoctopus_device": "lab-host", "path": "sub/notes.md"},
        ctx=viewer_ctx,
        device_targets={"lab-host": device_id},
        device_registry=dispatcher,  # type: ignore[arg-type]
    )
    assert not allowed_read.is_error
    assert dispatcher.calls[-1].user_id == owner_id
    assert dispatcher.calls[-1].expected_device_name == "lab-host"

    # Editor can run exec/write_file, configure Device MCP, but cannot edit security config / grants / transfer / delete
    current_actor = editor_id
    editor_ctx = ToolContext(
        user_id=editor_id,
        session_id=uuid4(),
        device_targets={"lab-host": device_id},
    )
    editor_write = await registry.execute(
        name="write_file",
        args={"openoctopus_device": "lab-host", "path": "/etc/allowed-for-editor.txt"},
        ctx=editor_ctx,
        device_targets={"lab-host": device_id},
        device_registry=dispatcher,  # type: ignore[arg-type]
    )
    assert not editor_write.is_error

    await _login(async_client, "devviewer@example.com")
    assert (
        await async_client.put(
            "/api/workspace/files/test.txt?openoctopus_device=lab-host",
            headers={"Content-Type": "application/octet-stream"},
            content=b"hi",
        )
    ).status_code == 403
    assert (await async_client.get("/api/devices/lab-host/config")).status_code == 403

    await _login(async_client, "deveditor@example.com")
    assert (await async_client.get("/api/devices/lab-host/config")).status_code == 200
    assert (
        await async_client.patch(
            "/api/devices/lab-host/config",
            json={"base_config_revision": 1, "name": "hijacked"},
        )
    ).status_code == 403
    assert (await async_client.post("/api/devices/lab-host/regenerate-token")).status_code == 403
    assert (await async_client.get(f"/api/devices/{device_id}/grants")).status_code == 403
    assert (
        await async_client.post(
            f"/api/devices/{device_id}/transfer",
            json={"new_owner_id": editor["user"]["id"]},
        )
    ).status_code == 403
    assert (await async_client.delete("/api/devices/lab-host")).status_code == 403

    # Editor can create Device MCP connection; Viewer gets 403
    mcp_payload = {
        "device_id": str(device_id),
        "enabled": False,
        "config": {
            "name": "local_http",
            "transport": "streamable_http",
            "url": "https://tool.example/mcp",
            "headers": {},
            "enabled_capabilities": [],
            "max_concurrent_calls": 4,
        },
        "auth": {"method": "none"},
    }
    created_mcp = await async_client.post("/api/mcp/connections", json=mcp_payload)
    assert created_mcp.status_code == 201, created_mcp.text
    await _login(async_client, "devviewer@example.com")
    assert (await async_client.post("/api/mcp/connections", json=mcp_payload)).status_code == 403


async def test_workspace_viewer_cannot_mutate_files_but_can_read(
    pg_engine: AsyncEngine,
) -> None:
    workspace_fs = _StubWorkspaceFS()
    service = WorkspaceService(workspace_fs)  # type: ignore[arg-type]
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        owner = User(email="wsvowner@test.com", password_hash="x", name="Owner")
        viewer = User(email="wsvviewer@test.com", password_hash="x", name="Viewer")
        db.add_all((owner, viewer))
        await db.flush()
        ws = Workspace(
            name="Handbook",
            suffix="1234abcd",
            quota_bytes=10_000,
            owner_id=owner.id,
        )
        db.add(ws)
        await db.flush()
        db.add(
            WorkspaceGrant(
                workspace_id=ws.id,
                subject_kind="user",
                subject_id=viewer.id,
                role="viewer",
            )
        )
        await db.commit()

        with pytest.raises(WorkspaceError) as exc_info:
            await service.write(
                db,
                user_id=viewer.id,
                path="/Handbook@1234abcd/new.txt",
                data=b"denied",
            )
        assert exc_info.value.code is ErrorCode.WORKSPACE_PERMISSION_DENIED

        with pytest.raises(WorkspaceError) as del_exc:
            await service.delete_file(
                db,
                user_id=viewer.id,
                path="/Handbook@1234abcd/existing.txt",
            )
        assert del_exc.value.code is ErrorCode.WORKSPACE_PERMISSION_DENIED


async def test_ownership_transfer_and_owner_deletion_for_devices_and_workspaces(
    async_client: AsyncClient,
    pg_engine: AsyncEngine,
) -> None:
    owner = await _register_user(async_client, email="txowner@test.com", name="Owner")
    viewer = await _register_user(async_client, email="txviewer@test.com", name="Viewer")
    editor = await _register_user(async_client, email="txeditor@test.com", name="Editor")

    await _login(async_client, "txowner@test.com")
    dev_id = UUID(
        (await async_client.post("/api/devices", json={"name": "box"})).json()["device"]["id"]
    )
    ws = (
        await async_client.post("/api/workspaces", json={"name": "Repo", "quota_bytes": 1_000_000})
    ).json()
    ws_ref = ws["ref"]

    # Viewer cannot be transfer target; direct editor can
    await async_client.put(
        f"/api/devices/{dev_id}/grants",
        json={"subject_kind": "user", "subject_id": viewer["user"]["id"], "role": "viewer"},
    )
    await async_client.put(
        f"/api/devices/{dev_id}/grants",
        json={"subject_kind": "user", "subject_id": editor["user"]["id"], "role": "editor"},
    )
    assert (
        await async_client.post(
            f"/api/devices/{dev_id}/transfer",
            json={"new_owner_id": viewer["user"]["id"]},
        )
    ).status_code == 400

    dev_tx = await async_client.post(
        f"/api/devices/{dev_id}/transfer",
        json={"new_owner_id": editor["user"]["id"]},
    )
    assert dev_tx.status_code == 200, dev_tx.text
    assert dev_tx.json()["owner_id"] == editor["user"]["id"]
    assert dev_tx.json()["role"] == "editor"

    await async_client.put(
        f"/api/workspaces/{ws_ref}/grants",
        json={"subject_kind": "user", "subject_id": viewer["user"]["id"], "role": "viewer"},
    )
    await async_client.put(
        f"/api/workspaces/{ws_ref}/grants",
        json={"subject_kind": "user", "subject_id": editor["user"]["id"], "role": "editor"},
    )
    assert (
        await async_client.post(
            f"/api/workspaces/{ws_ref}/transfer",
            json={"new_owner_id": viewer["user"]["id"]},
        )
    ).status_code == 400
    ws_tx = await async_client.post(
        f"/api/workspaces/{ws_ref}/transfer",
        json={"new_owner_id": editor["user"]["id"]},
    )
    assert ws_tx.status_code == 200, ws_tx.text
    assert ws_tx.json()["owner_id"] == editor["user"]["id"]
    assert ws_tx.json()["role"] == "editor"

    # Now delete editor -> ownership returns automatically to old owner (now direct editor)
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        editor_row = await db.get(User, UUID(editor["user"]["id"]))
        assert editor_row is not None
        await users.delete_user(
            db,
            editor_row,
            workspace_fs=_StubWorkspaceFS(),  # type: ignore[arg-type]
            device_registry=DeviceRegistry(),
        )
        reloaded_dev = await db.get(Device, dev_id)
        reloaded_ws = await db.get(Workspace, UUID(ws["id"]))
        assert reloaded_dev is not None and reloaded_dev.user_id == UUID(owner["user"]["id"])
        assert reloaded_ws is not None and reloaded_ws.owner_id == UUID(owner["user"]["id"])


async def test_shared_server_mcp_grants_gate_non_admins(
    async_client: AsyncClient,
    pg_engine: AsyncEngine,
) -> None:
    admin = await _register_user(async_client, email="mcpadmin@test.com", name="Admin", is_admin=True)
    member = await _register_user(async_client, email="mcpmember@test.com", name="Member")
    admin_id = UUID(admin["user"]["id"])
    member_id = UUID(member["user"]["id"])

    conn_id = uuid4()
    async with AsyncSession(pg_engine) as db:
        db.add(
            McpConnection(
                id=conn_id,
                name="shared-crm",
                device_id=None,
                revision=1,
                enabled=True,
                definition={
                    "config": {
                        "name": "shared-crm",
                        "transport": "streamable_http",
                        "url": "https://crm.example/mcp",
                        "headers": {},
                        "enabled_capabilities": [],
                        "max_concurrent_calls": 4,
                    },
                    "auth": {"method": "none", "ownership": "shared"},
                },
            )
        )
        await db.commit()

        assert await acl.can_use_shared_mcp_connection(
            db, connection_id=conn_id, user_id=admin_id, is_admin=True
        )
        assert not await acl.can_use_shared_mcp_connection(
            db, connection_id=conn_id, user_id=member_id, is_admin=False
        )

    await _login(async_client, "mcpmember@test.com")
    assert (
        await async_client.put(
            f"/api/mcp/connections/{conn_id}/grants",
            json={"subject_kind": "user", "subject_id": str(member_id)},
        )
    ).status_code == 403

    await _login(async_client, "mcpadmin@test.com")
    assert (
        await async_client.put(
            f"/api/mcp/connections/{conn_id}/grants",
            json={"subject_kind": "user", "subject_id": str(member_id)},
        )
    ).status_code == 200

    async with AsyncSession(pg_engine) as db:
        assert await acl.can_use_shared_mcp_connection(
            db, connection_id=conn_id, user_id=member_id, is_admin=False
        )

    assert (
        await async_client.delete(
            f"/api/mcp/connections/{conn_id}/grants/user/{member_id}"
        )
    ).status_code == 204
    async with AsyncSession(pg_engine) as db:
        assert not await acl.can_use_shared_mcp_connection(
            db, connection_id=conn_id, user_id=member_id, is_admin=False
        )


async def test_same_name_device_disambiguation_and_mcp_collision_tolerance(
    pg_engine: AsyncEngine,
) -> None:
    from openctopus_server.devices.mcp_routes import OwnerMcpDevice

    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        u1 = User(email="u1@disambig.test", password_hash="x", name="User One")
        u2 = User(email="u2@disambig.test", password_hash="x", name="User Two")
        db.add_all((u1, u2))
        await db.flush()

        d1 = Device(
            user_id=u1.id,
            name="laptop",
            token_hash=b"1" * 32,
            token_hint="111",
            ssrf_denylist=list(DEFAULT_SSRF_DENYLIST),
            env_allowlist=list(DEFAULT_ENV_ALLOWLIST),
        )
        d2 = Device(
            user_id=u2.id,
            name="laptop",
            token_hash=b"2" * 32,
            token_hint="222",
            ssrf_denylist=list(DEFAULT_SSRF_DENYLIST),
            env_allowlist=list(DEFAULT_ENV_ALLOWLIST),
        )
        db.add_all((d1, d2))
        await db.commit()

        await devices.upsert_device_grant(
            db,
            owner_id=u2.id,
            device_id=d2.id,
            subject_kind="user",
            subject_id=u1.id,
            role="editor",
        )
        accessible = await devices.list_accessible(db, user_id=u1.id)
        by_id = {item.id: item for item in accessible}
        assert by_id[d1.id].routing_name == "laptop"
        expected_alias = f"laptop-{d2.id.hex[:8]}"
        assert by_id[d2.id].routing_name == expected_alias

        snapshots = await load_owner_device_snapshot(db, user_id=u1.id)
        snap_by_id = {snap.id: snap for snap in snapshots}
        assert snap_by_id[d2.id].owner_id == u2.id
        assert snap_by_id[d2.id].name == expected_alias
        assert snap_by_id[d2.id].canonical_name == "laptop"

    # Cross-owner MCP catalog: identical schemas merge across disambiguated devices,
    # while conflicting schemas drop the later device cleanly without failing the turn.
    compat1 = build_persisted_catalog(
        [StdioMcpServerConfig(name="github", transport="stdio", command="echo", enabled_capabilities=[])],
        SourceMcpCatalog.model_validate(
            {
                "version": 1,
                "servers": [
                    {
                        "name": "github",
                        "tools": [
                            {
                                "raw_name": "search",
                                "description": "search",
                                "input_schema": {"type": "object", "properties": {}},
                            }
                        ],
                    }
                ],
            }
        ),
        entry_id_factory=new_uuid7,
    )
    compat2 = build_persisted_catalog(
        [StdioMcpServerConfig(name="github", transport="stdio", command="echo", enabled_capabilities=[])],
        SourceMcpCatalog.model_validate(
            {
                "version": 1,
                "servers": [
                    {
                        "name": "github",
                        "tools": [
                            {
                                "raw_name": "search",
                                "description": "search",
                                "input_schema": {"type": "object", "properties": {}},
                            }
                        ],
                    }
                ],
            }
        ),
        entry_id_factory=new_uuid7,
    )
    merged_snapshot, merged_dropped = build_with_conflicting_devices_dropped(
        (
            OwnerMcpDevice(device_id=d1.id, name="laptop", config_revision=1, catalog=compat1),
            OwnerMcpDevice(
                device_id=d2.id,
                name=expected_alias,
                canonical_name="laptop",
                config_revision=1,
                catalog=compat2,
            ),
        ),
        lambda devs: build_owner_mcp_snapshot(devices=devs),
    )
    assert merged_dropped == ()
    assert len(merged_snapshot.routes) == 2

    conflict1 = build_persisted_catalog(
        [StdioMcpServerConfig(name="github", transport="stdio", command="echo", enabled_capabilities=[])],
        SourceMcpCatalog.model_validate(
            {
                "version": 1,
                "servers": [
                    {
                        "name": "github",
                        "tools": [
                            {
                                "raw_name": "search",
                                "description": "search1",
                                "input_schema": {
                                    "type": "object",
                                    "properties": {"q": {"type": "string"}},
                                },
                            }
                        ],
                    }
                ],
            }
        ),
        entry_id_factory=new_uuid7,
    )
    conflict2 = build_persisted_catalog(
        [StdioMcpServerConfig(name="github", transport="stdio", command="echo", enabled_capabilities=[])],
        SourceMcpCatalog.model_validate(
            {
                "version": 1,
                "servers": [
                    {
                        "name": "github",
                        "tools": [
                            {
                                "raw_name": "search",
                                "description": "search2",
                                "input_schema": {
                                    "type": "object",
                                    "properties": {"count": {"type": "integer"}},
                                },
                            }
                        ],
                    }
                ],
            }
        ),
        entry_id_factory=new_uuid7,
    )
    snapshot, dropped = build_with_conflicting_devices_dropped(
        (
            OwnerMcpDevice(device_id=d1.id, name="laptop", config_revision=1, catalog=conflict1),
            OwnerMcpDevice(
                device_id=d2.id,
                name=expected_alias,
                canonical_name="laptop",
                config_revision=1,
                catalog=conflict2,
            ),
        ),
        lambda devs: build_owner_mcp_snapshot(devices=devs),
    )
    assert dropped == (d2.id,)
    assert len(snapshot.schemas) == 1
    assert snapshot.routes[0].device_id == d1.id
