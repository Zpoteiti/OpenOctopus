"""Three-tier MCP assembly for DeepAgents runs (Phase 2).

Tiers (blueprint moat #6), assembled per run from PostgreSQL — zero
in-process state:

- **server**          — team-shared MCP servers (Admin-managed), mounted for
  every member of the team. Connected through the official MIT
  ``langchain-mcp-adapters`` ``MultiServerMCPClient`` (no hand-rolled MCP
  transport).
- **personal_remote** — per-user remote MCP servers, **speaker-isolated**: in
  a group chat only the SPEAKING user's personal servers are mounted, so
  speaker A can never see speaker B's tools or credentials.
- **device**          — MCP surface backed by a paired device, reached through
  the NATS Device RPC v4 bridge (cross-node, capability-gated, audited).

Every remote URL passes :func:`ovo_server.services.ssrf.validate_mcp_url`
BEFORE any connection is made (private/loopback/link-local/metadata refused).

Progressive discovery tools keep the context small:

- ``search_mcp_tools(query)`` — compact index of {name, tier, description}.
- ``load_mcp_tools(names)``   — full parameter schemas for the named tools.

Per-server resilience: each remote server is connected through its OWN client,
so one dead server never takes down the others (failures are logged, not raised).
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, cast

from langchain_core.tools import tool
from sqlalchemy import select

from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus
from ovo_server.core.security import decrypt_secret
from ovo_server.models import McpServer, McpTier, McpTransport
from ovo_server.services.device_rpc import DeviceRpcService
from ovo_server.services.ssrf import SsrfRefusedError, validate_mcp_url

logger = logging.getLogger(__name__)


@dataclass
class McpToolset:
    """Tools materialised for one agent turn, plus their tier provenance."""

    tools: list[Any] = field(default_factory=list)
    index: dict[str, str] = field(default_factory=dict)  # tool name -> tier
    failures: list[dict[str, str]] = field(default_factory=list)  # {name, error}

    def names(self) -> list[str]:
        return sorted(self.index.keys())


def _decrypt_credentials(stored: str | None, settings: Settings) -> dict[str, Any]:
    if not stored:
        return {}
    try:
        parsed = json.loads(decrypt_secret(stored, settings))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:  # noqa: BLE001 — legacy/unparseable: treat as empty
        return {}


async def _remote_tools_for_server(
    server: McpServer, settings: Settings
) -> list[Any]:
    """Connect ONE remote MCP server and return its tools (raises on failure)."""
    if not server.url:
        raise ValueError("remote MCP server without url")

    # SSRF guard: validate BEFORE connecting. Self-hosted deployments may opt
    # in to private/LAN MCP servers via OVO_MCP_ALLOW_PRIVATE_URLS.
    validate_mcp_url(server.url, allow_private=settings.mcp_allow_private_urls)

    from langchain_mcp_adapters.client import MultiServerMCPClient

    headers = dict(_decrypt_credentials(server.credentials, settings).get("headers") or {})
    transport = (
        "sse" if server.transport == McpTransport.SSE.value else "streamable_http"
    )
    connection: dict[str, Any] = {"transport": transport, "url": server.url}
    if headers:
        connection["headers"] = headers

    connections = cast(dict[str, Any], {server.name: connection})
    client = MultiServerMCPClient(connections, handle_tool_errors=True)
    return await client.get_tools()


def _rpc_json(result: Any) -> str:
    """JSON-serialize an RPC outcome (result payload or error code)."""
    if result.ok:
        return json.dumps(result.result)
    code = result.error.code if result.error is not None else "device_error"
    return json.dumps({"error": code})


def _device_tools(server: McpServer, rpc: DeviceRpcService, team_id: uuid.UUID) -> list[Any]:
    """Build the device-tier MCP surface over the NATS Device RPC bridge."""
    device_id = server.device_id
    if device_id is None:
        return []

    @tool(f"device_file_list_{device_id.hex[:8]}", description=(
        f"List a directory on the paired device '{server.name}' via the NATS "
        "Device RPC bridge. Empty path lists the device root."
    ))
    async def device_file_list(path: str = "") -> str:
        result = await rpc.call(
            team_id=team_id, device_id=device_id, op="file.list",
            payload={"path": path or "."}, user_id=None,
        )
        return _rpc_json(result)

    @tool(f"device_file_read_{device_id.hex[:8]}", description=(
        f"Read a file from the paired device '{server.name}'."
    ))
    async def device_file_read(path: str, offset: int = 0, limit: int = 2000) -> str:
        result = await rpc.call(
            team_id=team_id, device_id=device_id, op="file.read",
            payload={"path": path, "offset": offset, "limit": limit}, user_id=None,
        )
        return _rpc_json(result)

    @tool(f"device_exec_{device_id.hex[:8]}", description=(
        f"Run a shell command on the paired device '{server.name}' "
        "(gated by the device's allow_exec capability; denials are audited)."
    ))
    async def device_exec(command: str, timeout: int | None = None) -> str:
        payload: dict[str, Any] = {"command": command}
        if timeout is not None:
            payload["timeout"] = timeout
        result = await rpc.call(
            team_id=team_id, device_id=device_id, op="exec.run",
            payload=payload, user_id=None,
        )
        return _rpc_json(result)

    return [device_file_list, device_file_read, device_exec]


def build_discovery_tools(toolset: McpToolset) -> list[Any]:
    """Progressive discovery: a compact index tool + a schema loader tool."""

    index_snapshot = dict(toolset.index)
    tools_by_name = {t.name: t for t in toolset.tools}

    @tool("search_mcp_tools", description=(
        "Search the MCP tool index mounted for this conversation. Returns a "
        "compact JSON list of {name, tier, description} matches; use "
        "load_mcp_tools to fetch full parameter schemas before calling."
    ))
    async def search_mcp_tools(query: str = "") -> str:
        needle = (query or "").strip().lower()
        matches = []
        for name, tier in index_snapshot.items():
            descriptor = getattr(tools_by_name.get(name), "description", "") or ""
            if needle and needle not in name.lower() and needle not in descriptor.lower():
                continue
            matches.append({"name": name, "tier": tier, "description": descriptor[:160]})
        return json.dumps(matches)

    @tool("load_mcp_tools", description=(
        "Load the full JSON parameter schemas for the named MCP tools "
        "(comma-separated names), so their exact arguments are known before "
        "invocation."
    ))
    async def load_mcp_tools(names: str) -> str:
        wanted = {part.strip() for part in (names or "").split(",") if part.strip()}
        schemas: dict[str, Any] = {}
        for name in sorted(wanted):
            tool_obj = tools_by_name.get(name)
            if tool_obj is None:
                schemas[name] = {"error": "unknown tool"}
                continue
            schemas[name] = {
                "description": getattr(tool_obj, "description", ""),
                "parameters": getattr(tool_obj, "args", {}),
            }
        return json.dumps(schemas)

    return [search_mcp_tools, load_mcp_tools]


async def build_mcp_toolset(
    database: Database,
    bus: NatsBus,
    settings: Settings,
    *,
    team_id: uuid.UUID,
    speaker_user_id: uuid.UUID | None = None,
) -> McpToolset:
    """Assemble the MCP toolset for one agent turn.

    - ``server`` tier: every enabled team server (shared by all members).
    - ``personal_remote`` tier: ONLY ``speaker_user_id``'s servers — in a
      group chat this is the speaking user, never another member's.
    - ``device`` tier: enabled device servers whose device is reachable from
      this team (home or grant), bridged through NATS.

    Remote failures are collected (never raised); SSRF refusals skip the server.
    """
    toolset = McpToolset()
    rpc = DeviceRpcService(database, bus, settings)

    async with database.session() as db:
        result = await db.execute(
            select(McpServer).where(
                McpServer.team_id == team_id, McpServer.enabled.is_(True)
            )
        )
        servers = list(result.scalars().all())

    for server in servers:
        try:
            if server.tier == McpTier.DEVICE.value:
                tools = _device_tools(server, rpc, team_id)
                tier = McpTier.DEVICE.value
            elif server.tier == McpTier.PERSONAL_REMOTE.value:
                # Speaker isolation: only the speaking user's own servers.
                if speaker_user_id is None or server.user_id != speaker_user_id:
                    continue
                tools = await _remote_tools_for_server(server, settings)
                tier = McpTier.PERSONAL_REMOTE.value
            elif server.tier == McpTier.SERVER.value:
                tools = await _remote_tools_for_server(server, settings)
                tier = McpTier.SERVER.value
            else:
                logger.warning("unknown MCP tier %r on server %s", server.tier, server.id)
                continue
        except SsrfRefusedError as exc:
            toolset.failures.append({"name": server.name, "error": f"ssrf: {exc.reason}"})
            logger.warning("MCP server %s refused by SSRF guard: %s", server.name, exc.reason)
            continue
        except Exception as exc:  # noqa: BLE001 — one dead server must not sink the run
            toolset.failures.append({"name": server.name, "error": str(exc)[:200]})
            logger.warning("MCP server %s unavailable: %s", server.name, exc)
            continue

        for tool_obj in tools:
            toolset.tools.append(tool_obj)
            toolset.index[tool_obj.name] = tier

    return toolset


async def build_agent_mcp_package(
    database: Database,
    bus: NatsBus,
    settings: Settings,
    *,
    team_id: uuid.UUID,
    speaker_user_id: uuid.UUID | None = None,
) -> list[Any]:
    """MCP tools + progressive discovery tools for one agent turn."""
    toolset = await build_mcp_toolset(
        database, bus, settings, team_id=team_id, speaker_user_id=speaker_user_id
    )
    return [*toolset.tools, *build_discovery_tools(toolset)]
