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

Progressive disclosure via LangChain's ``ToolSearchMiddleware(loading="dispatch")``
keeps the context small and Prompt Cache intact:

- Remote MCP tools (``server`` and ``personal_remote``) are tagged with
  ``extras={"defer_loading": True}`` so their full schemas are hidden from the
  initial model request and discovered/invoked on demand through the fixed
  ``tool_search`` + ``call_tool`` dispatch pair.
- Device MCP bridge tools (``device_mcp_list``, ``device_mcp_call``, etc.) stay
  directly bound because they are already a compact, fixed-schema surface.

Per-server resilience: each remote server is connected through its OWN client,
so one dead server never takes down the others (failures are logged, not raised).
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from langchain.agents.middleware import ToolSearchMiddleware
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


DEFER_LOADING_EXTRA_KEY = "defer_loading"


def mark_deferred_tool(tool_obj: Any) -> Any:
    """Return a copy of ``tool_obj`` flagged for ``ToolSearchMiddleware`` deferral."""
    extras = dict(getattr(tool_obj, "extras", None) or {})
    extras[DEFER_LOADING_EXTRA_KEY] = True
    model_copy = getattr(tool_obj, "model_copy", None)
    if callable(model_copy):
        return model_copy(update={"extras": extras})
    tool_obj.extras = extras
    return tool_obj


def has_deferred_tools(tools: Sequence[Any]) -> bool:
    """Return True if any tool in ``tools`` is marked ``defer_loading=True``."""
    for tool_obj in tools:
        extras = getattr(tool_obj, "extras", None)
        if isinstance(extras, dict) and extras.get(DEFER_LOADING_EXTRA_KEY) is True:
            return True
    return False


def build_mcp_tool_search_middleware() -> ToolSearchMiddleware:
    """Build LangChain's ``ToolSearchMiddleware`` in Prompt-Cache-safe dispatch mode."""
    return ToolSearchMiddleware(loading="dispatch")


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
            personal_team_ids = {t.id for t in user_teams if t.is_personal} | {team_id}
            result = await db.execute(
                select(McpServer).where(
                    McpServer.enabled.is_(True),
                    or_(
                        and_(
                            McpServer.tier == McpTier.SERVER.value,
                            McpServer.team_id == team_id,
                        ),
                        and_(
                            McpServer.tier == McpTier.PERSONAL_REMOTE.value,
                            McpServer.team_id.in_(personal_team_ids),
                            McpServer.user_id == speaker_user_id,
                        ),
                        and_(
                            McpServer.tier == McpTier.DEVICE.value,
                            McpServer.team_id == team_id,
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
            toolset.tools.append(mark_deferred_tool(tool_obj))
            toolset.index[tool_obj.name] = tier

    # P3-PR0/P4.2: a paired online device also exposes the device MCP surface
    # even when the team has no explicit tier="device" DB row, so local
    # ~/.openoctopus/mcp.json servers on that device are immediately reachable
    # through device_mcp_list / device_mcp_call. Fast-path skips the extra DB
    # session/roster joins when no device anywhere is currently online.
    roster: list[Any] | None = None
    if device_server_count == 0 and any_device_online:
        from ovo_server.agent.multidevice import build_device_roster

        roster = await build_device_roster(database, team_id, speaker_user_id)
        if any(device.online for device in roster):
            device_server_count = 1

    if device_server_count > 0:
        from ovo_server.agent.device_routing import build_routable_device_tools
        from ovo_server.agent.multidevice import build_device_roster

        if roster is None:
            roster = await build_device_roster(database, team_id, speaker_user_id)

        for tool_obj in build_routable_device_tools(
            database=database,
            bus=bus,
            settings=settings,
            team_id=team_id,
            user_id=speaker_user_id,
            online_devices=roster,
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
    """MCP tools for one agent turn (remote tools marked ``defer_loading=True``)."""
    toolset = await build_mcp_toolset(
        database, bus, settings, team_id=team_id, speaker_user_id=speaker_user_id
    )
    return list(toolset.tools)
