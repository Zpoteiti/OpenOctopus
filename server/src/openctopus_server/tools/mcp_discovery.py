"""Progressive disclosure discovery and crash-recovery-safe loading for MCP capabilities."""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openctopus_server.db.models import SessionLoadedMcpTool
from openctopus_server.devices.mcp_routes import OwnerMcpSnapshot
from openctopus_server.mcp.routes import CompositeMcpSnapshot

MCP_PROGRESSIVE_DISCLOSURE_THRESHOLD = 10
MCP_COMPACT_GROUP_THRESHOLD = 12
SEARCH_MCP_TOOLS_NAME = "search_mcp_tools"
LOAD_MCP_TOOLS_NAME = "load_mcp_tools"
MAX_LOAD_MCP_TOOLS_PER_CALL = 20
_CAPABILITY_MENTION_RE = re.compile(r"(?<![\w.])@([a-zA-Z0-9][a-zA-Z0-9_-]{0,63})")
_IGNORED_MENTIONS = frozenset({"ovo", "openoctopus"})

SEARCH_MCP_TOOLS_SCHEMA: dict[str, Any] = {
    "name": SEARCH_MCP_TOOLS_NAME,
    "description": (
        "Search deferred MCP tools, resources, and prompts by keyword or server name when "
        "progressive disclosure is active."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Search keywords matching tool name, description, server, or site.",
            },
            "server": {
                "type": "string",
                "description": "Optional exact MCP server name filter.",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 25,
                "default": 10,
                "description": "Maximum number of matches to return (1-25).",
            },
        },
        "required": ["query"],
        "additionalProperties": False,
    },
}

LOAD_MCP_TOOLS_SCHEMA: dict[str, Any] = {
    "name": LOAD_MCP_TOOLS_NAME,
    "description": (
        "Load deferred MCP capabilities by exact tool name (`names`) or by server/plugin name "
        "(`server`) so their full input schemas become available in this conversation."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "names": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
                "minItems": 1,
                "maxItems": MAX_LOAD_MCP_TOOLS_PER_CALL,
                "description": "Exact MCP capability names to load.",
            },
            "server": {
                "type": "string",
                "minLength": 1,
                "description": (
                    "Exact MCP server/plugin name to load up to "
                    f"{MAX_LOAD_MCP_TOOLS_PER_CALL} deferred capabilities from."
                ),
            },
        },
        "required": [],
        "additionalProperties": False,
    },
}


def _collect_route_metadata(
    snapshot: OwnerMcpSnapshot | CompositeMcpSnapshot,
) -> dict[str, tuple[set[str], set[str], set[str]]]:
    visible_names = {schema.name for schema in snapshot.schemas}
    metadata: dict[str, tuple[set[str], set[str], set[str]]] = {}
    if isinstance(snapshot, CompositeMcpSnapshot):
        for s_route in snapshot.server_routes:
            if s_route.final_name not in visible_names:
                continue
            sites, servers, surfaces = metadata.setdefault(
                s_route.final_name, (set(), set(), set())
            )
            sites.add("server")
            servers.add(s_route.server)
            surfaces.add(s_route.surface)
        for d_route in snapshot.device_routes:
            if d_route.final_name not in visible_names:
                continue
            sites, servers, surfaces = metadata.setdefault(
                d_route.final_name, (set(), set(), set())
            )
            sites.add(d_route.device_name)
            servers.add(d_route.server)
            surfaces.add(d_route.surface)
        return metadata

    for d_route in snapshot.routes:
        if d_route.final_name not in visible_names:
            continue
        sites, servers, surfaces = metadata.setdefault(d_route.final_name, (set(), set(), set()))
        sites.add(d_route.device_name)
        servers.add(d_route.server)
        surfaces.add(d_route.surface)
    return metadata


def build_mcp_catalog_summary(
    snapshot: OwnerMcpSnapshot | CompositeMcpSnapshot,
    *,
    loaded_names: Collection[str],
) -> str:
    """Build a compact prompt index of deferred MCP tools grouped by install site and server."""

    loaded_set = frozenset(loaded_names)
    grouped: dict[tuple[str, str], set[str]] = {}
    visible_names = {schema.name for schema in snapshot.schemas}
    if isinstance(snapshot, CompositeMcpSnapshot):
        for s_route in snapshot.server_routes:
            if s_route.final_name in visible_names:
                grouped.setdefault(("server", s_route.server), set()).add(s_route.final_name)
        for d_route in snapshot.device_routes:
            if d_route.final_name in visible_names:
                grouped.setdefault((d_route.device_name, d_route.server), set()).add(
                    d_route.final_name
                )
    else:
        for d_route in snapshot.routes:
            if d_route.final_name in visible_names:
                grouped.setdefault((d_route.device_name, d_route.server), set()).add(
                    d_route.final_name
                )

    loaded_sorted = sorted(name for name in visible_names if name in loaded_set)
    loaded_text = ", ".join(loaded_sorted) if loaded_sorted else "none"
    lines = [
        (
            f"Deferred MCP catalog: {len(visible_names)} tools across {len(grouped)} "
            "server target(s)."
        ),
        (
            f"Call `{SEARCH_MCP_TOOLS_NAME}` to find tools and `{LOAD_MCP_TOOLS_NAME}` to "
            "expose their schemas before calling them."
        ),
        f"Currently loaded: {loaded_text}.",
    ]
    if grouped:
        lines.append("Catalog (* = loaded):")
        for (site, server), names in sorted(grouped.items()):
            sorted_names = sorted(names)
            if len(sorted_names) <= MCP_COMPACT_GROUP_THRESHOLD:
                formatted = ", ".join(
                    f"{name}*" if name in loaded_set else name for name in sorted_names
                )
                lines.append(f"- [{site}] {server}: {formatted}")
            else:
                loaded_in_group = [name for name in sorted_names if name in loaded_set]
                extra = ""
                if loaded_in_group:
                    preview = ", ".join(loaded_in_group[:8])
                    if len(loaded_in_group) > 8:
                        preview += ", ..."
                    extra = f"; loaded: {preview}"
                lines.append(
                    f"- [{site}] {server} ({len(sorted_names)} tools, "
                    f'{len(loaded_in_group)} loaded — call `{SEARCH_MCP_TOOLS_NAME}` '
                    f'or `{LOAD_MCP_TOOLS_NAME}(server="{server}")`{extra})'
                )
    return "\n".join(lines)


def server_tool_names(
    snapshot: OwnerMcpSnapshot | CompositeMcpSnapshot,
    server: str,
) -> list[str]:
    """Return sorted visible MCP capability names belonging to `server` (case-insensitive)."""
    target = server.strip().casefold()
    if not target:
        return []
    metadata = _collect_route_metadata(snapshot)
    return [
        schema.name
        for schema in sorted(snapshot.schemas, key=lambda item: item.name)
        if any(srv.casefold() == target for srv in metadata.get(schema.name, (set(), set(), set()))[1])
    ]


def extract_capability_mentions(texts: Sequence[str]) -> tuple[str, ...]:
    """Extract deduplicated `@capability` handles from inbound user messages."""
    found: list[str] = []
    seen: set[str] = set()
    for text in texts:
        if not text:
            continue
        for match in _CAPABILITY_MENTION_RE.finditer(text):
            handle = match.group(1)
            key = handle.casefold()
            if key in _IGNORED_MENTIONS or key in seen:
                continue
            seen.add(key)
            found.append(key)
    return tuple(found)


def search_mcp_snapshot(
    snapshot: OwnerMcpSnapshot | CompositeMcpSnapshot,
    *,
    query: str,
    server: str | None = None,
    limit: int = 10,
    loaded_names: Collection[str] = (),
) -> list[dict[str, Any]]:
    """Search visible MCP schemas in the frozen turn snapshot."""

    clamped_limit = max(1, min(limit, 25))
    loaded_set = frozenset(loaded_names)
    metadata = _collect_route_metadata(snapshot)
    tokens = [token for token in query.strip().casefold().split() if token]
    server_filter = server.strip().casefold() if server and server.strip() else None

    matches: list[dict[str, Any]] = []
    for schema in sorted(snapshot.schemas, key=lambda item: item.name):
        sites, servers, surfaces = metadata.get(schema.name, (set(), set(), set()))
        if server_filter is not None and not any(s.casefold() == server_filter for s in servers):
            continue
        haystack = " ".join(
            (
                schema.name,
                schema.description or "",
                " ".join(sorted(servers)),
                " ".join(sorted(sites)),
                " ".join(sorted(surfaces)),
            )
        ).casefold()
        if tokens and not all(token in haystack for token in tokens):
            continue
        matches.append(
            {
                "name": schema.name,
                "server": ", ".join(sorted(servers)) if servers else "",
                "site": ", ".join(sorted(sites)) if sites else "",
                "surface": ", ".join(sorted(surfaces)) if surfaces else "",
                "description": schema.description or "",
                "loaded": schema.name in loaded_set,
            }
        )
        if len(matches) >= clamped_limit:
            break
    return matches


async def load_session_mcp_tool_names(
    db: AsyncSession,
    *,
    session_id: UUID,
    invoker_user_id: UUID,
) -> frozenset[str]:
    rows = (
        await db.execute(
            select(SessionLoadedMcpTool.tool_name).where(
                SessionLoadedMcpTool.session_id == session_id,
                SessionLoadedMcpTool.invoker_user_id == invoker_user_id,
            )
        )
    ).scalars()
    return frozenset(rows)


async def persist_session_mcp_tool_names(
    engine: AsyncEngine,
    *,
    session_id: UUID,
    invoker_user_id: UUID,
    names: Sequence[str],
) -> None:
    unique_names = list(dict.fromkeys(names))
    if not unique_names:
        return
    values = [
        {
            "session_id": session_id,
            "invoker_user_id": invoker_user_id,
            "tool_name": name,
        }
        for name in unique_names
    ]
    stmt = pg_insert(SessionLoadedMcpTool).values(values).on_conflict_do_nothing()
    async with AsyncSession(engine, expire_on_commit=False) as db:
        await db.execute(stmt)
        await db.commit()
