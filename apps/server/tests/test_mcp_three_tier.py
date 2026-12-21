"""Three-tier MCP integration tests (Phase 2 P2-PR3).

Real MCP servers (``mcp`` FastMCP over streamable HTTP, hosted by uvicorn in
this process) + real NATS + real PG:

- **server tier** — team-shared, mounted for every member.
- **personal_remote tier** — SPEAKER ISOLATION: in a group chat, speaker A's
  turn mounts only A's personal servers; B's tools and credentials never
  appear in A's toolset (and vice versa).
- **device tier** — MCP tools bridged through the NATS Device RPC: a tool
  invoked from THIS process reaches a device whose WebSocket lives on the
  session replica (cross-node, capability-gated).
- REST: SSRF-guarded creation (422 on internal IPs), AES-GCM credentials at
  rest, masked-only GET.
"""

from __future__ import annotations

import asyncio
import json
import socket
import tempfile
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from mcp.server.fastmcp import FastMCP
from sqlalchemy import select

from ovo_server.agent.mcp_tools import (
    build_agent_mcp_package,
    build_mcp_toolset,
)
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus
from ovo_server.core.security import encrypt_secret, hash_password
from ovo_server.models import (
    Device,
    McpServer,
    McpTier,
    McpTransport,
    ModelConnection,
    Team,
    TeamMember,
    TeamRole,
    User,
)
from tests.conftest import auth_header, register_user
from tests.device_sim import SimulatedDevice

# ---------------------------------------------------------------------------
# Three real MCP servers (alpha / beta / gamma) over streamable HTTP.
# ---------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _make_mcp_app(name: str, tool_name: str) -> FastAPI:
    server = FastMCP(name)

    @server.tool(name=tool_name)
    def echo(text: str) -> str:  # noqa: ANN202 — registered by decorator
        return f"{tool_name}:{text}"

    return server.streamable_http_app()


@pytest.fixture(scope="module")
async def mcp_servers_url() -> Any:
    """Host alpha/beta/gamma MCP servers; yields {alpha, beta, gamma} URLs."""
    ports = {"alpha": _free_port(), "beta": _free_port(), "gamma": _free_port()}
    apps = {
        "alpha": _make_mcp_app("alpha-server", "alpha_echo"),
        "beta": _make_mcp_app("beta-server", "beta_echo"),
        "gamma": _make_mcp_app("gamma-server", "gamma_echo"),
    }
    uvicorns = [
        uvicorn.Config(apps[name], host="127.0.0.1", port=port, log_level="warning")
        for name, port in ports.items()
    ]
    servers = [uvicorn.Server(config) for config in uvicorns]
    tasks = [asyncio.create_task(server.serve()) for server in servers]
    try:
        for server in servers:
            deadline = asyncio.get_running_loop().time() + 20.0
            while not server.started:
                if asyncio.get_running_loop().time() > deadline:
                    raise RuntimeError("MCP server did not start")
                await asyncio.sleep(0.05)
        yield {name: f"http://127.0.0.1:{port}/mcp" for name, port in ports.items()}
    finally:
        for server in servers:
            server.should_exit = True
        await asyncio.gather(*tasks, return_exceptions=True)


async def _team_with_members(
    db: Database, settings: Settings
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Team + owner + two members (A and B)."""
    async with db.session() as session:
        owner = User(
            email=f"mcp-{uuid.uuid4().hex[:8]}@test.local",
            password_hash=hash_password("x"),
            display_name="MCP Owner",
        )
        user_a = User(
            email=f"mA-{uuid.uuid4().hex[:8]}@test.local",
            password_hash=hash_password("x"),
            display_name="Speaker A",
        )
        user_b = User(
            email=f"mB-{uuid.uuid4().hex[:8]}@test.local",
            password_hash=hash_password("x"),
            display_name="Speaker B",
        )
        for user in (owner, user_a, user_b):
            session.add(user)
        await session.flush()
        team = Team(name=f"mcp {uuid.uuid4().hex[:6]}", slug=f"mcp-{uuid.uuid4().hex[:6]}")
        session.add(team)
        await session.flush()
        session.add(TeamMember(team_id=team.id, user_id=owner.id, role=TeamRole.OWNER))
        session.add(TeamMember(team_id=team.id, user_id=user_a.id, role=TeamRole.MEMBER))
        session.add(TeamMember(team_id=team.id, user_id=user_b.id, role=TeamRole.MEMBER))
        session.add(
            ModelConnection(
                owner_type="org",
                owner_id=team.id,
                name="test-openai",
                provider="openai",
                default_model="gpt-4o",
                api_key=encrypt_secret("sk-test-dummy", settings),
                is_default=True,
                created_by=user_a.id,
            )
        )
        await session.commit()
        return team.id, user_a.id, user_b.id


async def _register_mcp_server(
    db: Database,
    settings: Settings,
    *,
    team_id: uuid.UUID,
    user_id: uuid.UUID,
    tier: str,
    name: str,
    url: str | None = None,
    device_id: uuid.UUID | None = None,
    credentials: dict[str, Any] | None = None,
) -> McpServer:
    async with db.session() as session:
        server = McpServer(
            team_id=team_id,
            user_id=user_id if tier == McpTier.PERSONAL_REMOTE.value else None,
            tier=tier,
            name=name,
            transport=McpTransport.DEVICE.value
            if tier == McpTier.DEVICE.value
            else McpTransport.HTTP.value,
            url=url,
            device_id=device_id,
            credentials=encrypt_secret(json.dumps(credentials), settings)
            if credentials
            else None,
            created_by=user_id,
        )
        session.add(server)
        await session.commit()
        return McpServer(
            id=server.id,
            team_id=server.team_id,
            user_id=server.user_id,
            tier=server.tier,
            name=server.name,
            transport=server.transport,
            url=server.url,
            device_id=server.device_id,
            credentials=server.credentials,
            enabled=server.enabled,
            created_by=server.created_by,
        )


# ---------------------------------------------------------------------------
# Tier isolation
# ---------------------------------------------------------------------------


async def test_personal_remote_speaker_isolation(
    database: Database, bus: NatsBus, mcp_servers_url: dict[str, str]
) -> None:
    """Speaker A's toolset never contains B's tools (and vice versa)."""
    # The test MCP servers live on loopback — the documented self-hosted opt-in.
    settings = Settings(mcp_allow_private_urls=True)
    team_id, user_a, user_b = await _team_with_members(database, settings)

    await _register_mcp_server(
        database, settings, team_id=team_id, user_id=user_a,
        tier="server", name="team-shared", url=mcp_servers_url["gamma"],
    )
    await _register_mcp_server(
        database, settings, team_id=team_id, user_id=user_a,
        tier="personal_remote", name="alpha-personal", url=mcp_servers_url["alpha"],
        credentials={"headers": {"Authorization": "Bearer alpha-secret"}},
    )
    await _register_mcp_server(
        database, settings, team_id=team_id, user_id=user_b,
        tier="personal_remote", name="beta-personal", url=mcp_servers_url["beta"],
        credentials={"headers": {"Authorization": "Bearer beta-secret"}},
    )

    # Speaker A: team-shared (gamma) + own alpha personal. NEVER beta.
    toolset_a = await build_mcp_toolset(
        database, bus, settings, team_id=team_id, speaker_user_id=user_a
    )
    names_a = set(toolset_a.names())
    assert "alpha_echo" in names_a, names_a
    assert "gamma_echo" in names_a, names_a
    assert "beta_echo" not in names_a, f"B's tool leaked into A: {names_a}"
    assert toolset_a.index.get("alpha_echo") == "personal_remote"
    assert toolset_a.index.get("gamma_echo") == "server"

    # Speaker B: team-shared + own beta personal. NEVER alpha.
    toolset_b = await build_mcp_toolset(
        database, bus, settings, team_id=team_id, speaker_user_id=user_b
    )
    names_b = set(toolset_b.names())
    assert "beta_echo" in names_b, names_b
    assert "gamma_echo" in names_b, names_b
    assert "alpha_echo" not in names_b, f"A's tool leaked into B: {names_b}"

    # Unlinked speaker (no ovo user): only the shared team tier.
    toolset_none = await build_mcp_toolset(
        database, bus, settings, team_id=team_id, speaker_user_id=None
    )
    assert set(toolset_none.names()) == {"gamma_echo"}

    # Credentials never appear in the toolset payload (DB-level check).
    async with database.session() as db:
        servers = (
            await db.execute(select(McpServer).where(McpServer.team_id == team_id))
        ).scalars().all()
        for server in servers:
            if server.credentials:
                assert server.credentials.startswith("v1:")
                assert "alpha-secret" not in server.credentials
                assert "beta-secret" not in server.credentials
        await db.commit()


async def test_progressive_discovery_tools(
    database: Database, bus: NatsBus, mcp_servers_url: dict[str, str]
) -> None:
    """search_mcp_tools + load_mcp_tools expose the index and schemas."""
    settings = Settings(mcp_allow_private_urls=True)
    team_id, user_a, _user_b = await _team_with_members(database, settings)
    await _register_mcp_server(
        database, settings, team_id=team_id, user_id=user_a,
        tier="personal_remote", name="alpha-personal", url=mcp_servers_url["alpha"],
    )

    package = await build_agent_mcp_package(
        database, bus, settings, team_id=team_id, speaker_user_id=user_a
    )
    tool_names = {tool.name for tool in package}
    assert "search_mcp_tools" in tool_names
    assert "load_mcp_tools" in tool_names
    assert "alpha_echo" in tool_names

    search_tool = next(t for t in package if t.name == "search_mcp_tools")
    result = await search_tool.ainvoke({"query": "alpha"})
    entries = json.loads(result)
    assert any(entry["name"] == "alpha_echo" for entry in entries)
    alpha_entries = [e for e in entries if e["name"] == "alpha_echo"]
    assert all(entry["tier"] == "personal_remote" for entry in alpha_entries)

    load_tool = next(t for t in package if t.name == "load_mcp_tools")
    schemas = json.loads(await load_tool.ainvoke({"names": "alpha_echo"}))
    assert "alpha_echo" in schemas
    assert schemas["alpha_echo"]["parameters"]  # full schema present


# ---------------------------------------------------------------------------
# Device tier — cross-node through NATS
# ---------------------------------------------------------------------------


async def test_device_mcp_cross_node(
    database: Database,
    bus: NatsBus,
    settings: Settings,
    api_client: httpx.AsyncClient,
    api_base_url: str,
) -> None:
    """A device MCP tool invoked HERE reaches a device WS on the session replica."""
    token, _ = await register_user(api_client, display_name="Device MCP")
    team_response = await api_client.get(
        "/api/v2/teams/me/space", headers=auth_header(token)
    )
    team_id = uuid.UUID(str(team_response.json()["id"]))

    # Pair a device on the session replica.
    code_response = await api_client.post(
        f"/api/v2/teams/{str(team_id)}/devices/pairing-codes", headers=auth_header(token)
    )
    assert code_response.status_code == 201, code_response.text
    root = Path(tempfile.mkdtemp(prefix="ovo-mcpdev-"))
    (root / "device-note.txt").write_text("mcp-device-note", encoding="utf-8")

    device = SimulatedDevice(api_base_url, root, token)
    paired = await device.connect_and_pair(
        str(code_response.json()["code"]), device_name="mcp-device", platform="linux"
    )
    device_id = paired.device_id
    try:
        # Enable exec + file write through the API.
        patch = await api_client.patch(
            f"/api/v2/teams/{str(team_id)}/devices/{str(device_id)}",
            headers=auth_header(token),
            json={"allow_exec": True, "allow_file_write": True},
        )
        assert patch.status_code == 200, patch.text

        # Register the device-tier MCP server (owner = the device's user).
        async with database.session() as db:
            device_row = await db.get(Device, device_id)
            assert device_row is not None
            device_owner_id = device_row.user_id

        await _register_mcp_server(
            database,
            settings,
            team_id=team_id,
            user_id=device_owner_id,
            tier="device",
            name="mcp-device-server",
            device_id=device_id,
        )

        toolset = await build_mcp_toolset(
            database, bus, settings, team_id=team_id, speaker_user_id=None
        )
        tool_names = set(toolset.names())
        # Phase 3 P3-PR0: the device tier is one multi-device routable family
        # (same names on every device); a single online device auto-routes.
        exec_tool = next((t for t in toolset.tools if t.name == "device_exec"), None)
        list_tool = next((t for t in toolset.tools if t.name == "device_file_list"), None)
        assert exec_tool is not None and list_tool is not None, tool_names
        assert toolset.index[exec_tool.name] == "device"

        # Invoke from THIS process -> NATS -> session replica WS -> device.
        listing = json.loads(await list_tool.ainvoke({"path": ""}))
        assert any(entry["path"] == "device-note.txt" for entry in listing["entries"])

        exec_result = json.loads(await exec_tool.ainvoke({"command": "echo mcp-cross-node"}))
        assert "mcp-cross-node" in exec_result["output"]
        assert exec_result["exit_code"] == 0

        # Iron law: ``target_device`` never reaches the device handler payload.
        assert all("target_device" not in rec["payload"] for rec in device.received_payloads)
    finally:
        await device.close()


# ---------------------------------------------------------------------------
# REST: SSRF-guarded CRUD + credential masking
# ---------------------------------------------------------------------------


async def test_mcp_rest_ssrf_and_masking(api_client: httpx.AsyncClient) -> None:
    """Creation is SSRF-guarded; credentials are encrypted and masked on GET."""
    token, _ = await register_user(api_client, display_name="MCP Admin")
    team_response = await api_client.get(
        "/api/v2/teams/me/space", headers=auth_header(token)
    )
    team_id = str(team_response.json()["id"])
    headers = auth_header(token)

    # Public literal IP -> 201.
    created = await api_client.post(
        f"/api/v2/teams/{team_id}/mcp/servers",
        headers=headers,
        json={
            "tier": "server",
            "name": "public-mcp",
            "transport": "http",
            "url": "http://8.8.8.8/mcp",
            "credentials": {"headers": {"Authorization": "Bearer super-secret-token"}},
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["credentials_set"] is True
    assert "super-secret-token" not in json.dumps(body)

    # SSRF refusals -> 422.
    for bad_url in (
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1:8080/mcp",
        "http://192.168.0.9/mcp",
    ):
        response = await api_client.post(
            f"/api/v2/teams/{team_id}/mcp/servers",
            headers=headers,
            json={
                "tier": "server",
                "name": f"bad-{bad_url[:8]}",
                "transport": "http",
                "url": bad_url,
            },
        )
        assert response.status_code == 422, f"{bad_url} -> {response.status_code}"
        assert response.json()["detail"]["error"] == "ssrf_refused"

    # GET list: masked only.
    listing = await api_client.get(f"/api/v2/teams/{team_id}/mcp/servers", headers=headers)
    assert listing.status_code == 200, listing.text
    assert "super-secret-token" not in listing.text

    # Device tier validation.
    response = await api_client.post(
        f"/api/v2/teams/{team_id}/mcp/servers",
        headers=headers,
        json={"tier": "device", "name": "no-device-id", "transport": "device"},
    )
    assert response.status_code == 422, response.text
