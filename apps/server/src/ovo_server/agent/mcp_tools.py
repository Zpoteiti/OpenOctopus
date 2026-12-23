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
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from langchain_core.tools import tool
from sqlalchemy import and_, or_, select

from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus
from ovo_server.core.security import decrypt_secret
from ovo_server.models import Device, McpServer, McpTier, McpTransport
from ovo_server.services.device_service import DEVICE_ONLINE_WINDOW_SECONDS
from ovo_server.services.ssrf import SsrfRefusedError, validate_mcp_url
from ovo_server.services.team_service import list_user_teams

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
    server: McpServer,
    settings: Settings,
    *,
    database: Database | None = None,
    speaker_user_id: uuid.UUID | None = None,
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

    if server.auth_mode == "oauth":
        if database is None or speaker_user_id is None:
            raise PermissionError("oauth_required")
        from ovo_server.services.mcp_oauth import (
            build_oauth_provider,
            ensure_fresh_tokens,
        )

        authorized = await ensure_fresh_tokens(
            database,
            settings,
            server_id=server.id,
            user_id=speaker_user_id,
            server_url=server.url,
        )
        if not authorized:
            raise PermissionError("oauth_required")
        redirect_uri = f"{settings.public_base_url.rstrip('/')}/api/v2/mcp/oauth/callback"
        connection["auth"] = build_oauth_provider(
            database,
            settings,
            server_id=server.id,
            user_id=speaker_user_id,
            server_url=server.url,
            redirect_uri=redirect_uri,
        )

    connections = cast(dict[str, Any], {server.name: connection})
    client = MultiServerMCPClient(connections, handle_tool_errors=True)
    return await client.get_tools()


# NOTE (Phase 3 P3-PR0): the device tier no longer builds per-device
# suffixed tools (``device_exec_<hex8>``). Device MCP tools are now ONE
# multi-device routable family (``device_web_fetch``, ``device_browser_action``, ...)
# whose ``target_device`` argument selects the answering device — same tool
# names on every device, precise NATS routing, harness-side stripping.
# The family lives in :mod:`ovo_server.agent.device_routing`.


def _has_oauth_flow_error(exc: BaseException) -> bool:
    if type(exc).__name__ == "OAuthFlowError":
        return True
    sub_excs = getattr(exc, "exceptions", None)
    if sub_excs:
        return any(_has_oauth_flow_error(sub) for sub in sub_excs)
    cause = getattr(exc, "__cause__", None)
    return _has_oauth_flow_error(cause) if cause is not None else False


def build_discovery_tools(toolset: McpToolset) -> list[Any]:
    """Progressive discovery: a compact index tool + a schema loader tool."""

    index_snapshot = dict(toolset.index)
    tools_by_name = {t.name: t for t in toolset.tools}
    failures_snapshot = list(toolset.failures)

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
        if failures_snapshot:
            return json.dumps(
                {"tools": matches, "unavailable_servers": failures_snapshot}
            )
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

    async with database.session() as db:
        if speaker_user_id is None:
            result = await db.execute(
                select(McpServer).where(
                    McpServer.team_id == team_id, McpServer.enabled.is_(True)
                )
            )
            servers = list(result.scalars().all())
        else:
            user_teams = await list_user_teams(db, user_id=speaker_user_id)
            member_team_ids = {t.id for t in user_teams} | {team_id}
            personal_team_ids = {t.id for t in user_teams if t.is_personal} | {team_id}
            result = await db.execute(
                select(McpServer).where(
                    McpServer.enabled.is_(True),
                    or_(
                        and_(
                            McpServer.tier == McpTier.SERVER.value,
                            McpServer.team_id.in_(member_team_ids),
                        ),
                        and_(
                            McpServer.tier == McpTier.PERSONAL_REMOTE.value,
                            McpServer.team_id.in_(personal_team_ids),
                            McpServer.user_id == speaker_user_id,
                        ),
                        and_(
                            McpServer.tier == McpTier.DEVICE.value,
                            McpServer.team_id.in_(member_team_ids),
                        ),
                    ),
                )
            )
            servers = list(result.scalars().all())

        any_device_online = False
        if not any(server.tier == McpTier.DEVICE.value for server in servers):
            cutoff = datetime.now(UTC) - timedelta(seconds=DEVICE_ONLINE_WINDOW_SECONDS)
            online_probe = await db.execute(
                select(Device.id).where(Device.last_seen_at >= cutoff).limit(1)
            )
            any_device_online = online_probe.first() is not None

    device_server_count = 0
    for server in servers:
        try:
            if server.tier == McpTier.DEVICE.value:
                # The device tier is mounted ONCE below as the multi-device
                # routable family; per-server rows only declare that the team
                # exposes a Device MCP surface (and annotate the roster).
                device_server_count += 1
                continue
            if server.tier == McpTier.PERSONAL_REMOTE.value:
                # Speaker isolation: only the speaking user's own servers.
                if speaker_user_id is None or server.user_id != speaker_user_id:
                    continue
                tools = await _remote_tools_for_server(
                    server, settings, database=database, speaker_user_id=speaker_user_id
                )
                tier = McpTier.PERSONAL_REMOTE.value
            elif server.tier == McpTier.SERVER.value:
                tools = await _remote_tools_for_server(
                    server, settings, database=database, speaker_user_id=speaker_user_id
                )
                tier = McpTier.SERVER.value
            else:
                logger.warning("unknown MCP tier %r on server %s", server.tier, server.id)
                continue
        except PermissionError as exc:
            err_code = str(exc)
            if err_code in ("oauth_required", "oauth_expired"):
                toolset.failures.append(
                    {
                        "name": server.name,
                        "error": err_code,
                        "auth_url": (
                            f"/api/v2/teams/{server.team_id}/mcp/servers/{server.id}/oauth/start"
                        ),
                    }
                )
            else:
                toolset.failures.append({"name": server.name, "error": err_code[:200]})
            continue
        except SsrfRefusedError as exc:
            toolset.failures.append({"name": server.name, "error": f"ssrf: {exc.reason}"})
            logger.warning("MCP server %s refused by SSRF guard: %s", server.name, exc.reason)
            continue
        except Exception as exc:  # noqa: BLE001 — one dead server must not sink the run
            if _has_oauth_flow_error(exc):
                toolset.failures.append(
                    {
                        "name": server.name,
                        "error": "oauth_expired",
                        "auth_url": (
                            f"/api/v2/teams/{server.team_id}/mcp/servers/{server.id}/oauth/start"
                        ),
                    }
                )
                logger.warning("MCP server %s OAuth session expired", server.name)
                continue
            toolset.failures.append({"name": server.name, "error": str(exc)[:200]})
            logger.warning("MCP server %s unavailable: %s", server.name, exc)
            continue

        for tool_obj in tools:
            toolset.tools.append(tool_obj)
            toolset.index[tool_obj.name] = tier

    # P3-PR0/P4.2: a paired online device also exposes the device MCP surface
    # even when the team has no explicit tier="device" DB row, so local
    # ~/.openoctopus/mcp.json servers on that device are immediately reachable
    # through device_mcp_list / device_mcp_call. Fast-path skips the extra DB
    # session/roster joins when no device anywhere is currently online.
    if device_server_count == 0 and any_device_online:
        from ovo_server.agent.multidevice import build_device_roster

        roster = await build_device_roster(database, team_id, speaker_user_id)
        if any(device.online for device in roster):
            device_server_count = 1

    if device_server_count > 0:
        from ovo_server.agent.device_routing import build_routable_device_tools

        for tool_obj in build_routable_device_tools(
            database=database,
            bus=bus,
            settings=settings,
            team_id=team_id,
            user_id=speaker_user_id,
        ):
            toolset.tools.append(tool_obj)
            toolset.index[tool_obj.name] = McpTier.DEVICE.value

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
