from __future__ import annotations

import asyncio
import base64
import socket
from contextlib import AsyncExitStack
from typing import Any
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import Response
from native_provider_fixture import NativeProviderFixture
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openctopus_server.auth.cookies import COOKIE_NAME
from openctopus_server.auth.jwt import create_jwt
from openctopus_server.chat.runner import ChatRuntime
from openctopus_server.db.models import (
    ChannelBinding,
    ChannelMembership,
    Session,
    SystemConfig,
    User,
)
from openctopus_server.devices.mcp_models import ProviderMcpTool
from openctopus_server.mcp.catalog import discover_server_catalog
from openctopus_server.mcp.connections import ConnectionManager
from openctopus_server.mcp.models import empty_server_mcp_envelope
from openctopus_server.mcp.routes import CompositeMcpSnapshot, FrozenServerMcpEntryRoute
from openctopus_server.mcp.supervisor import ServerMcpSupervisor
from openctopus_server.provider.config import ProviderConfig
from openctopus_server.provider.limiter import ProviderLimiter
from openctopus_server.provider.runtime import DeltaCallback, ProviderResult, provider_fingerprint
from openctopus_server.provider.wire_types import Effort
from openctopus_server.services.server_mcp import load_envelope as load_server_mcp_envelope
from openctopus_server.tools.base import ToolContext
from openctopus_server.tools.mcp_discovery import (
    MAX_LOAD_MCP_TOOLS_PER_CALL,
    MCP_COMPACT_GROUP_THRESHOLD,
    MCP_PROGRESSIVE_DISCLOSURE_THRESHOLD,
    build_mcp_catalog_summary,
    extract_capability_mentions,
    load_session_mcp_tool_names,
)
from openctopus_server.tools.registry import build_py3_registry


class _RemoteToolEndpoint:
    """Lightweight unauthenticated Streamable HTTP MCP endpoint for testing."""

    def __init__(self, *, tool_count: int = 3, label: str = "personal") -> None:
        self.tool_count = tool_count
        self.label = label
        self.app = FastAPI()
        self.base = ""
        self.calls: list[tuple[str, dict[str, Any]]] = []

        @self.app.post("/mcp")
        async def mcp(request: Request) -> Any:
            message = await request.json()
            method = message["method"]
            if "id" not in message:
                return Response(status_code=202)
            if method == "initialize":
                return {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "result": {
                        "protocolVersion": "2025-11-25",
                        "serverInfo": {"name": self.label, "version": "1"},
                        "capabilities": {"tools": {}},
                    },
                }
            if method == "tools/list":
                tools = [
                    {
                        "name": f"tool_{i}",
                        "description": f"{self.label} tool {i}",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"q": {"type": "string"}},
                        },
                    }
                    for i in range(self.tool_count)
                ]
                return {"jsonrpc": "2.0", "id": message["id"], "result": {"tools": tools}}
            if method == "tools/call":
                params = message.get("params", {})
                name = str(params.get("name", ""))
                args = dict(params.get("arguments") or {})
                self.calls.append((name, args))
                return {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "result": {
                        "content": [{"type": "text", "text": f"{self.label}:{name}"}]
                    },
                }
            return {"jsonrpc": "2.0", "id": message["id"], "result": {}}


async def _start_endpoint(endpoint: _RemoteToolEndpoint) -> tuple[uvicorn.Server, asyncio.Task[None], socket.socket]:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    endpoint.base = f"http://127.0.0.1:{listener.getsockname()[1]}"
    server = uvicorn.Server(
        uvicorn.Config(endpoint.app, log_level="error", access_log=False, lifespan="off")
    )
    task = asyncio.create_task(server.serve(sockets=[listener]))
    async with asyncio.timeout(5):
        while not server.started:
            await asyncio.sleep(0.01)
    return server, task, listener


@pytest_asyncio.fixture
async def remote_endpoint() -> Any:
    endpoint = _RemoteToolEndpoint(tool_count=22, label="bigmcp")
    server, task, listener = await _start_endpoint(endpoint)
    try:
        yield endpoint
    finally:
        server.should_exit = True
        await task
        listener.close()


@pytest_asyncio.fixture
async def org_endpoint() -> Any:
    endpoint = _RemoteToolEndpoint(tool_count=2, label="org")
    server, task, listener = await _start_endpoint(endpoint)
    try:
        yield endpoint
    finally:
        server.should_exit = True
        await task
        listener.close()


@pytest_asyncio.fixture
async def personal_mcp_app(test_app: FastAPI, pg_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("OPENOCTOPUS_MCP_SECRET_KEY", base64.b64encode(b"s" * 32).decode())
    monkeypatch.setenv("OPENOCTOPUS_MCP_OAUTH_CALLBACK_ORIGIN", "http://localhost")
    supervisor = ServerMcpSupervisor(discoverer=discover_server_catalog)
    supervisor.connections = ConnectionManager(pg_engine, supervisor)
    await supervisor.start(empty_server_mcp_envelope())
    test_app.state.server_mcp_supervisor = supervisor

    users: list[User] = []
    clients: list[httpx.AsyncClient] = []
    async with AsyncExitStack() as stack:
        async with AsyncSession(pg_engine, expire_on_commit=False) as db:
            for label, admin in [("admin", True), ("alice", False), ("bob", False)]:
                user = User(
                    id=uuid4(),
                    email=f"{label}-{uuid4().hex[:6]}@test.com",
                    name=label,
                    password_hash="unused",
                    is_admin=admin,
                )
                db.add(user)
                users.append(user)
                client = await stack.enter_async_context(
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=test_app),
                        base_url="http://localhost",
                    )
                )
                client.cookies.set(COOKIE_NAME, create_jwt(user.id))
                clients.append(client)
            await db.commit()
        yield test_app, supervisor, users, clients
        await supervisor.shutdown()


@pytest.mark.asyncio
async def test_personal_remote_mcp_crud_isolation_and_constraints(
    personal_mcp_app: Any, remote_endpoint: _RemoteToolEndpoint
) -> None:
    _, _, users, clients = personal_mcp_app
    admin, alice, bob = clients
    admin_user, alice_user, bob_user = users

    # 1. Non-admin cannot create a stdio or shared personal server MCP.
    stdio_resp = await alice.post(
        "/api/mcp/connections",
        json={
            "personal_server": True,
            "config": {"name": "bad_stdio", "transport": "stdio", "command": "echo"},
            "auth": {"method": "none", "ownership": "personal"},
        },
    )
    assert stdio_resp.status_code == 400

    shared_resp = await alice.post(
        "/api/mcp/connections",
        json={
            "personal_server": True,
            "config": {
                "name": "bad_shared",
                "transport": "streamable_http",
                "url": remote_endpoint.base + "/mcp",
            },
            "auth": {"method": "oauth", "ownership": "shared"},
        },
    )
    assert shared_resp.status_code == 403

    # 2. Non-admin creates a personal remote server MCP (even without any paired devices).
    create_alice = await alice.post(
        "/api/mcp/connections",
        json={
            "personal_server": True,
            "enabled": True,
            "config": {
                "name": "composio",
                "transport": "streamable_http",
                "url": remote_endpoint.base + "/mcp",
                "enabled_capabilities": [],
            },
            "auth": {"method": "none", "ownership": "personal"},
        },
    )
    assert create_alice.status_code == 201, create_alice.text
    alice_conn = create_alice.json()
    assert alice_conn["scope"] == "personal_server"
    assert alice_conn["owner_user_id"] == str(alice_user.id)
    assert alice_conn["device_id"] is None
    assert alice_conn["can_manage"] is True

    # 3. Another user can reuse the exact same name in their own personal scope.
    create_bob = await bob.post(
        "/api/mcp/connections",
        json={
            "personal_server": True,
            "enabled": True,
            "config": {
                "name": "composio",
                "transport": "sse",
                "url": remote_endpoint.base + "/mcp",
                "enabled_capabilities": [],
            },
            "auth": {"method": "none", "ownership": "personal"},
        },
    )
    assert create_bob.status_code == 201, create_bob.text
    bob_conn = create_bob.json()
    assert bob_conn["scope"] == "personal_server"
    assert bob_conn["owner_user_id"] == str(bob_user.id)

    # Admin can also create a personal_server MCP alongside org connections.
    create_admin_personal = await admin.post(
        "/api/mcp/connections",
        json={
            "personal_server": True,
            "enabled": False,
            "config": {
                "name": "admin_personal",
                "transport": "streamable_http",
                "url": remote_endpoint.base + "/mcp",
                "enabled_capabilities": [],
            },
            "auth": {"method": "none", "ownership": "personal"},
        },
    )
    assert create_admin_personal.status_code == 201
    assert create_admin_personal.json()["owner_user_id"] == str(admin_user.id)

    # 4. Strict listing & access isolation: neither bob nor admin sees or touches alice's personal MCP.
    alice_list = await alice.get("/api/mcp/connections")
    bob_list = await bob.get("/api/mcp/connections")
    admin_list = await admin.get("/api/mcp/connections")
    assert [c["id"] for c in alice_list.json()] == [alice_conn["id"]]
    assert [c["id"] for c in bob_list.json()] == [bob_conn["id"]]
    assert all(c["id"] != alice_conn["id"] for c in admin_list.json())

    for outsider in (bob, admin):
        assert (await outsider.get(f"/api/mcp/connections/{alice_conn['id']}")).status_code == 404
        assert (
            await outsider.post(
                f"/api/mcp/connections/{alice_conn['id']}/check",
                json={"revision": alice_conn["revision"]},
            )
        ).status_code == 404
        assert (
            await outsider.put(
                f"/api/mcp/connections/{alice_conn['id']}",
                json={
                    "revision": alice_conn["revision"],
                    "personal_server": True,
                    "enabled": False,
                    "config": alice_conn["config"],
                    "auth": alice_conn["auth"],
                },
            )
        ).status_code == 404
        assert (
            await outsider.request(
                "DELETE",
                f"/api/mcp/connections/{alice_conn['id']}",
                json={"revision": alice_conn["revision"]},
            )
        ).status_code == 404

    # 5. Owner can update and delete their own personal connection.
    updated = await alice.put(
        f"/api/mcp/connections/{alice_conn['id']}",
        json={
            "revision": alice_conn["revision"],
            "personal_server": True,
            "enabled": False,
            "config": alice_conn["config"],
            "auth": alice_conn["auth"],
        },
    )
    assert updated.status_code == 200
    assert updated.json()["enabled"] is False
    assert updated.json()["revision"] == alice_conn["revision"] + 1

    deleted = await alice.request(
        "DELETE",
        f"/api/mcp/connections/{alice_conn['id']}",
        json={"revision": updated.json()["revision"]},
    )
    assert deleted.status_code == 204


@pytest.mark.asyncio
async def test_personal_remote_mcp_runtime_isolation_collision_and_channel_gate(
    personal_mcp_app: Any,
    pg_engine: AsyncEngine,
    remote_endpoint: _RemoteToolEndpoint,
    org_endpoint: _RemoteToolEndpoint,
) -> None:
    _, supervisor, users, clients = personal_mcp_app
    admin, alice, _ = clients
    _, alice_user, bob_user = users

    # Alice installs personal remote MCP `composio`.
    resp = await alice.post(
        "/api/mcp/connections",
        json={
            "personal_server": True,
            "enabled": True,
            "config": {
                "name": "composio",
                "transport": "streamable_http",
                "url": remote_endpoint.base + "/mcp",
                "enabled_capabilities": [],
            },
            "auth": {"method": "none", "ownership": "personal"},
        },
    )
    assert resp.status_code == 201

    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        alice_session_id = uuid4()
        bob_session_id = uuid4()
        binding_id = uuid4()
        channel_session_id = uuid4()
        db.add(
            ChannelBinding(
                id=binding_id,
                platform="discord",
                chat_id="chan-personal-gate",
                display_name="Group",
            )
        )
        await db.flush()
        db.add_all(
            [
                Session(
                    id=alice_session_id,
                    user_id=alice_user.id,
                    session_key=str(alice_session_id),
                    channel="web",
                    chat_id=str(alice_session_id),
                ),
                Session(
                    id=bob_session_id,
                    user_id=bob_user.id,
                    session_key=str(bob_session_id),
                    channel="web",
                    chat_id=str(bob_session_id),
                ),
                Session(
                    id=channel_session_id,
                    user_id=None,
                    scope="channel",
                    channel_binding_id=binding_id,
                    session_key="discord:guild:chan-personal-gate",
                    channel="discord",
                    chat_id="chan-personal-gate",
                ),
            ]
        )
        await db.commit()

    async with AsyncSession(pg_engine) as db:
        envelope = await load_server_mcp_envelope(db)

    # Alice sees all 22 tools from her personal remote MCP; Bob sees none.
    async with supervisor.run(user_id=alice_user.id, session_id=alice_session_id):
        alice_env, _ = await supervisor.prepare(
            user_id=alice_user.id, session_id=alice_session_id, envelope=envelope
        )
    assert [s.name for s in alice_env.mcp_servers] == ["composio"]
    assert len(alice_env.mcp_catalog.servers[0].entries) == 22

    async with supervisor.run(user_id=bob_user.id, session_id=bob_session_id):
        bob_env, _ = await supervisor.prepare(
            user_id=bob_user.id, session_id=bob_session_id, envelope=envelope
        )
    assert bob_env.mcp_servers == []

    # Channel session with default allow_personal_resources=False excludes Alice's personal server MCP.
    async with supervisor.run(user_id=alice_user.id, session_id=channel_session_id):
        ch_env, _ = await supervisor.prepare(
            user_id=alice_user.id, session_id=channel_session_id, envelope=envelope
        )
    assert ch_env.mcp_servers == []

    # Admin installs org_server MCP with the same name -> org_server wins precedence.
    org_resp = await admin.post(
        "/api/mcp/connections",
        json={
            "enabled": True,
            "config": {
                "name": "composio",
                "transport": "streamable_http",
                "url": org_endpoint.base + "/mcp",
                "enabled_capabilities": [],
            },
            "auth": {"method": "none", "ownership": "personal"},
        },
    )
    assert org_resp.status_code == 201
    async with AsyncSession(pg_engine) as db:
        envelope = await load_server_mcp_envelope(db)
    async with supervisor.run(user_id=alice_user.id, session_id=alice_session_id):
        merged_env, _ = await supervisor.prepare(
            user_id=alice_user.id, session_id=alice_session_id, envelope=envelope
        )
    assert [s.name for s in merged_env.mcp_servers] == ["composio"]
    assert len(merged_env.mcp_catalog.servers[0].entries) == 2


@pytest.mark.asyncio
async def test_load_mcp_tools_by_server_and_compact_catalog_summary(
    pg_engine: AsyncEngine,
) -> None:
    alice_id = uuid4()
    session_id = uuid4()
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        db.add(
            User(
                id=alice_id,
                email=f"alice-{alice_id.hex[:8]}@test.com",
                password_hash="h",
                name="Alice",
            )
        )
        await db.flush()
        db.add(
            Session(
                id=session_id,
                user_id=alice_id,
                session_key=f"web:{session_id.hex}",
                channel="web",
                chat_id="web",
            )
        )
        await db.commit()

    def _route_and_schema(server: str, raw: str) -> tuple[FrozenServerMcpEntryRoute, ProviderMcpTool]:
        final_name = f"mcp_{server}_{raw}"
        route = FrozenServerMcpEntryRoute(
            entry_id=uuid4(),
            config_revision=1,
            catalog_digest="d",
            runtime_generation=None,
            server=server,
            surface="tool",
            raw_name=raw,
            invocation_identity=raw,
            final_name=final_name,
        )
        schema = ProviderMcpTool(
            name=final_name,
            description=f"{server} {raw}",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        )
        return route, schema

    small_count = 4
    big_count = MAX_LOAD_MCP_TOOLS_PER_CALL + 5
    pairs = (
        [_route_and_schema("small", f"op_{i}") for i in range(small_count)]
        + [_route_and_schema("github", f"op_{i}") for i in range(big_count)]
    )
    snapshot = CompositeMcpSnapshot(
        schemas=tuple(schema for _, schema in pairs),
        server_routes=tuple(route for route, _ in pairs),
        device_routes=(),
        suppression_by_entry={},
        config_revision=1,
        catalog_digest="d",
        shape_key="test",
    )

    summary = build_mcp_catalog_summary(snapshot, loaded_names=frozenset())
    assert summary is not None
    assert "[server] small: mcp_small_op_0" in summary
    # > 12-tool group is compact and does NOT enumerate individual unloaded tool names.
    assert f"- [server] github ({big_count} tools, 0 loaded" in summary
    assert "mcp_github_op_0" not in summary

    assert MCP_COMPACT_GROUP_THRESHOLD == 12
    registry = build_py3_registry(engine=pg_engine)
    ctx = ToolContext(user_id=alice_id, session_id=session_id)
    loaded = await registry.execute(
        name="load_mcp_tools",
        args={"server": "github"},
        ctx=ctx,
        mcp_snapshot=snapshot,
    )
    assert loaded.is_error is False
    async with AsyncSession(pg_engine) as db:
        persisted = await load_session_mcp_tool_names(
            db,
            session_id=session_id,
            invoker_user_id=alice_id,
        )
    assert len(persisted) == MAX_LOAD_MCP_TOOLS_PER_CALL
    assert all(name.startswith("mcp_github_") for name in persisted)


class _RecordingProvider(NativeProviderFixture):
    def __init__(self) -> None:
        self.stream_calls: list[dict[str, Any]] = []

    def estimate_tokens(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> int:
        del system, messages, tools
        return 100

    async def stream_turn(
        self,
        *,
        config: ProviderConfig,
        system: str,
        messages: list[dict[str, Any]],
        effort: Effort | None,
        limiter: ProviderLimiter,
        on_delta: DeltaCallback,
        tools: list[dict[str, Any]] | None = None,
    ) -> ProviderResult:
        del limiter, on_delta
        self.stream_calls.append(
            {
                "config": config,
                "system": system,
                "messages": messages,
                "effort": effort,
                "tools": tools or [],
            }
        )
        return ProviderResult(
            content=[{"type": "text", "text": "Done"}],
            fingerprint=provider_fingerprint(config),
        )


def test_extract_capability_mentions_parses_handles_and_ignores_emails() -> None:
    handles = extract_capability_mentions(
        [
            "Hey @OvO please use @Composio, @deep_research and mail a@example.com then @composio again.",
            "@openoctopus help @linear-api",
        ]
    )
    # `@ovo` is a real on-demand capability (M4-PR2); `@openoctopus` stays ignored.
    assert handles == ("ovo", "composio", "deep_research", "linear-api")


@pytest.mark.asyncio
async def test_capabilities_endpoint_and_turn_mention_preloading(
    personal_mcp_app: Any,
    pg_engine: AsyncEngine,
    remote_endpoint: _RemoteToolEndpoint,
) -> None:
    app, supervisor, users, clients = personal_mcp_app
    _, alice, bob = clients
    _, alice_user, _ = users

    # 1. Install and check Alice's 22-tool personal remote MCP (`bigmcp`).
    created = await alice.post(
        "/api/mcp/connections",
        json={
            "personal_server": True,
            "enabled": True,
            "config": {
                "name": "bigmcp",
                "transport": "streamable_http",
                "url": remote_endpoint.base + "/mcp",
                "enabled_capabilities": [],
            },
            "auth": {"method": "none", "ownership": "personal"},
        },
    )
    assert created.status_code == 201
    checked = await alice.post(
        f"/api/mcp/connections/{created.json()['id']}/check",
        json={"revision": created.json()["revision"]},
    )
    assert checked.status_code == 200
    assert checked.json()["availability"] == "ready"

    # Also create a disabled personal MCP that must not show in /api/capabilities.
    disabled = await alice.post(
        "/api/mcp/connections",
        json={
            "personal_server": True,
            "enabled": False,
            "config": {
                "name": "disabledmcp",
                "transport": "streamable_http",
                "url": remote_endpoint.base + "/mcp",
                "enabled_capabilities": [],
            },
            "auth": {"method": "none", "ownership": "personal"},
        },
    )
    assert disabled.status_code == 201

    # Seed LLM config + a channel session without allow_personal_resources + ChatRuntime.
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        db.add_all(
            [
                SystemConfig(key="llm_endpoint", value="http://fake.test"),
                SystemConfig(key="llm_api_key", value="fake-key"),
                SystemConfig(key="llm_model", value="fake-model"),
                SystemConfig(key="llm_max_output_tokens", value=1000),
                SystemConfig(key="llm_max_context_tokens", value=10_000),
                SystemConfig(key="llm_compaction_threshold_tokens", value=5000),
            ]
        )
        alice_session_id = uuid4()
        binding_id = uuid4()
        channel_session_id = uuid4()
        db.add(
            ChannelBinding(
                id=binding_id,
                platform="discord",
                chat_id="cap-gate",
                display_name="CapGate",
            )
        )
        await db.flush()
        db.add(
            ChannelMembership(
                channel_binding_id=binding_id,
                user_id=alice_user.id,
            )
        )
        db.add_all(
            [
                Session(
                    id=alice_session_id,
                    user_id=alice_user.id,
                    session_key=f"web:{alice_session_id}",
                    channel="web",
                    chat_id=str(alice_session_id),
                ),
                Session(
                    id=channel_session_id,
                    user_id=None,
                    scope="channel",
                    channel_binding_id=binding_id,
                    session_key="discord:guild:cap-gate",
                    channel="discord",
                    chat_id="cap-gate",
                ),
            ]
        )
        await db.commit()

    # 2. Verify GET /api/capabilities visibility, tool_count, session ACL, and channel gate.
    caps_alice = await alice.get("/api/capabilities")
    assert caps_alice.status_code == 200
    items = caps_alice.json()
    mcp_handles = {item["handle"]: item for item in items if item["kind"] == "mcp"}
    skill_handles = {item["handle"]: item for item in items if item["kind"] == "skill"}
    assert set(mcp_handles) == {"bigmcp"}
    assert "connect-mcp" in skill_handles
    assert mcp_handles["bigmcp"]["tool_count"] == 22
    assert "disabledmcp" not in mcp_handles

    caps_bob = await bob.get("/api/capabilities")
    assert caps_bob.status_code == 200
    assert [i for i in caps_bob.json() if i["kind"] == "mcp"] == []

    # Bob cannot inspect Alice's personal or channel session capabilities.
    assert (await bob.get(f"/api/capabilities?session_id={alice_session_id}")).status_code == 404
    assert (await bob.get(f"/api/capabilities?session_id={channel_session_id}")).status_code == 404

    # Channel session without allow_personal_resources hides Alice's personal remote MCP.
    caps_channel = await alice.get(f"/api/capabilities?session_id={channel_session_id}")
    assert caps_channel.status_code == 200
    assert [i for i in caps_channel.json() if i["kind"] == "mcp"] == []

    # 3. Verify ChatRuntime preloads @bigmcp BEFORE Turn 1 and hints matched skills.
    provider = _RecordingProvider()
    runtime = ChatRuntime(
        pg_engine,
        provider_factory=lambda _: provider,
        tool_registry=build_py3_registry(
            engine=pg_engine,
            server_mcp_dispatcher=supervisor,
        ),
        server_mcp_sessions=supervisor,
        request_token_estimator=provider.estimate_tokens,
    )
    app.state.chat_runtime = runtime

    async with alice.stream(
        "POST",
        f"/api/sessions/{alice_session_id}/messages",
        json={
            "content": [{"type": "text", "text": "Use @bigmcp and @connect-mcp"}],
            "attachments": [],
        },
    ) as stream:
        body = (await stream.aread()).decode()
        assert stream.status_code == 200, body

    assert len(provider.stream_calls) == 1
    first_call = provider.stream_calls[0]
    tool_names = [t["name"] for t in first_call["tools"]]
    loaded_bigmcp_tools = [n for n in tool_names if n.startswith("mcp_bigmcp_")]
    assert len(loaded_bigmcp_tools) == MAX_LOAD_MCP_TOOLS_PER_CALL
    assert len(tool_names) >= MCP_PROGRESSIVE_DISCLOSURE_THRESHOLD
    assert "## Explicit @Capability Request" in first_call["system"]
    assert "@bigmcp" in first_call["system"]
    assert "@connect-mcp (skill id: `builtin-connect-mcp`)" in first_call["system"]


def _personal_connection_body(
    name: str, url: str, *, issuer: str | None = None
) -> dict[str, Any]:
    auth: dict[str, Any] = {"method": "oauth" if issuer else "none", "ownership": "personal"}
    if issuer is not None:
        auth["issuer"] = issuer
    return {
        "personal_server": True,
        "enabled": False,
        "config": {"name": name, "transport": "streamable_http", "url": url},
        "auth": auth,
    }


@pytest.mark.asyncio
async def test_personal_remote_mcp_rejects_insecure_and_private_targets(
    personal_mcp_app: Any,
    remote_endpoint: _RemoteToolEndpoint,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openctopus_server.errors.codes import ErrorCode
    from openctopus_server.mcp import net_guard
    from openctopus_server.network_policy import compile_ssrf_policy

    monkeypatch.setattr(net_guard, "_POLICY", compile_ssrf_policy(None))

    async def fake_resolve(hostname: str, port: int) -> list[str]:
        del port
        return {
            "mcp.example.com": ["93.184.216.34"],
            "mcp.internal.example": ["10.1.2.3"],
            "auth.internal.example": ["192.168.1.5"],
        }[hostname]

    monkeypatch.setattr(net_guard, "_RESOLVER", fake_resolve)

    _, _, users, clients = personal_mcp_app
    admin, alice, _ = clients
    assert users  # fixture sanity

    cases = [
        ("ssrf_http_local", "http://localhost:8080/mcp", None),
        ("ssrf_loopback_v4", "https://127.0.0.1/mcp", None),
        ("ssrf_metadata", "https://169.254.169.254/latest/meta-data", None),
        ("ssrf_loopback_v6", "https://[::1]/mcp", None),
        ("ssrf_private_dns", "https://mcp.internal.example/mcp", None),
        ("ssrf_private_issuer", "https://mcp.example.com/mcp", "https://auth.internal.example"),
    ]
    for name, url, issuer in cases:
        response = await alice.post(
            "/api/mcp/connections", json=_personal_connection_body(name, url, issuer=issuer)
        )
        assert response.status_code == 422, (name, response.text)
        assert response.json()["code"] == ErrorCode.NETWORK_SSRF_BLOCKED.value, name

    # Admin-managed organization Server connections may still target loopback.
    org_response = await admin.post(
        "/api/mcp/connections",
        json={
            "enabled": False,
            "config": {
                "name": "org_loopback",
                "transport": "streamable_http",
                "url": remote_endpoint.base + "/mcp",
            },
            "auth": {"method": "none", "ownership": "personal"},
        },
    )
    assert org_response.status_code == 201, org_response.text


@pytest.mark.asyncio
async def test_personal_remote_runtime_guard_blocks_loopback_requests(
    personal_mcp_app: Any,
    remote_endpoint: _RemoteToolEndpoint,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openctopus_server.mcp import net_guard
    from openctopus_server.network_policy import compile_ssrf_policy

    _, _, _, clients = personal_mcp_app
    _, alice, _ = clients

    # Simulate a connection saved before the guard existed: loopback HTTP passes
    # the (disabled) write-time check, but every runtime request must still be
    # re-validated by the personal MCP client transport.
    created = await alice.post(
        "/api/mcp/connections",
        json={
            "personal_server": True,
            "enabled": True,
            "config": {
                "name": "legacy_loopback",
                "transport": "streamable_http",
                "url": remote_endpoint.base + "/mcp",
                "enabled_capabilities": [],
            },
            "auth": {"method": "none", "ownership": "personal"},
        },
    )
    assert created.status_code == 201, created.text

    monkeypatch.setattr(net_guard, "_POLICY", compile_ssrf_policy(None))
    checked = await alice.post(
        f"/api/mcp/connections/{created.json()['id']}/check",
        json={"revision": created.json()["revision"]},
    )
    assert checked.status_code == 200, checked.text
    view = checked.json()
    assert view["availability"] != "ready"
    assert view["error"]
