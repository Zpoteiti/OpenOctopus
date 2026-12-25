"""Multi-device ``target_device`` routing core (Phase 3 P3-PR0).

This module is the PURE routing brain of the harness: roster building,
resolution semantics, JSON-schema injection and system-prompt rendering.
It deliberately depends on nothing from langchain — the langchain-facing
layer (routable Device MCP tools + ``DeviceRoutingMiddleware``) lives in
:mod:`ovo_server.agent.device_routing`.

Iron laws honoured here (Phase 3 roadmap, P3-PR0 row):

- **Online detection is stateless**: a device is online iff its
  ``devices.last_seen_at`` is fresher than :data:`DEVICE_ONLINE_WINDOW_SECONDS`.
  The WS gateway additionally clears ``last_seen_at`` on disconnect, so any
  replica sees the offline transition immediately — no in-process presence
  cache is ever consulted for routing decisions.
- **Resolution semantics**: 0 online -> ``device_offline``; exactly 1 online
  and no ``target_device`` -> auto-route; >=2 online and no target ->
  ``device_ambiguous`` listing every online device name; an explicit target
  is matched by device NAME (case-insensitive) or device UUID among the
  caller's ACL-reachable devices, and anything else is
  ``device_not_accessible`` (cross-tenant names are rejected, never leaked).
- **ACL**: the roster only ever contains devices reachable from the caller's
  team (home team or explicit ``device_grants`` row), so resolution can never
  route across an ungranted boundary. Hard capability switches stay enforced
  downstream by ``DeviceRpcService`` (audited) — routing never bypasses them.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select

from ovo_server.core.db import Database
from ovo_server.models import McpServer, McpTier
from ovo_server.services.device_service import (
    is_device_online,
)

#: Re-exported for convenience: a device is online iff ``last_seen_at`` is
#: fresher than this window (single source of truth lives in
#: :mod:`ovo_server.services.device_service`; the gateway clears
#: ``last_seen_at`` on disconnect so clean transitions are immediate).

#: Routing error codes returned to the harness when resolution fails.
ERROR_DEVICE_OFFLINE = "device_offline"
ERROR_DEVICE_AMBIGUOUS = "device_ambiguous"
ERROR_DEVICE_NOT_ACCESSIBLE = "device_not_accessible"

#: Reserved target names that always mean "execute on the cloud server" and
#: cannot be claimed by paired devices during pairing or rename.
RESERVED_CLOUD_DEVICE_NAMES: frozenset[str] = frozenset({"server", "cloud", "sandbox"})


def is_reserved_cloud_target(name: str | None) -> bool:
    """True when ``name`` refers to the reserved cloud/server execution target."""
    return isinstance(name, str) and name.strip().lower() in RESERVED_CLOUD_DEVICE_NAMES


@dataclass(frozen=True)
class OnlineDevice:
    """Snapshot of one ACL-reachable device for routing decisions."""

    device_id: uuid.UUID
    name: str
    platform: str
    allow_exec: bool
    allow_file_write: bool
    allow_web_fetch: bool
    allow_browser: bool
    online: bool
    allow_screen: bool = False
    allow_input: bool = False
    mcp_servers: list[str] = field(default_factory=list)
    display_name: str = ""
    effective_role: str = "editor"

    def __post_init__(self) -> None:
        if not self.display_name:
            object.__setattr__(self, "display_name", self.name)


@dataclass(frozen=True)
class RoutingError:
    """Structured routing failure surfaced to the model as a tool result."""

    code: str
    message: str
    online_devices: list[str] = field(default_factory=list)
    accessible_devices: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Resolution:
    """Outcome of :func:`resolve_target_device`: a device or an error."""

    device: OnlineDevice | None = None
    error: RoutingError | None = None


async def build_device_roster(
    database: Database, team_id: uuid.UUID, user_id: uuid.UUID | None = None
) -> list[OnlineDevice]:
    """Build the online device roster for one ``(team_id, user_id)`` context.

    Contains EVERY device the team can reach (home team or explicit grant),
    each annotated with its live online state, hard capability switches and
    the enabled Device MCP server names mounted on it. ``user_id`` is carried
    for audit attribution; device ACL itself is team-level.

    Zero in-process state: every call re-reads PostgreSQL, so any replica
    produces the identical roster.
    """
    from ovo_server.services.device_service import (
        list_accessible_devices,
        list_devices_for_invoker,
    )

    async with database.session() as session:
        if user_id is not None:
            pairs = await list_devices_for_invoker(session, user_id=user_id, team_id=team_id)
        else:
            raw_rows = await list_accessible_devices(session, team_id)
            pairs = [(row, "editor") for row in raw_rows]

        device_ids = [row.id for row, _role in pairs]
        mcp_by_device: dict[uuid.UUID, list[str]] = {}
        if device_ids:
            mcp_result = await session.execute(
                select(McpServer.name, McpServer.device_id).where(
                    McpServer.device_id.in_(device_ids),
                    McpServer.tier == McpTier.DEVICE.value,
                    McpServer.enabled.is_(True),
                )
            )
            for server_name, server_device_id in mcp_result.all():
                if server_device_id is not None:
                    mcp_by_device.setdefault(server_device_id, []).append(str(server_name))

        # Disambiguate colliding owned names and always suffix shared devices.
        owned_name_counts: dict[str, int] = {}
        if user_id is not None:
            for row, _role in pairs:
                if row.user_id == user_id:
                    key = row.name.lower()
                    owned_name_counts[key] = owned_name_counts.get(key, 0) + 1
        else:
            for row, _role in pairs:
                key = row.name.lower()
                owned_name_counts[key] = owned_name_counts.get(key, 0) + 1

        roster: list[OnlineDevice] = []
        for row, role in pairs:
            is_shared = user_id is not None and row.user_id != user_id
            if is_shared or owned_name_counts.get(row.name.lower(), 0) > 1:
                display_name = f"{row.name}@{str(row.id)[:6]}"
            else:
                display_name = row.name
            roster.append(
                OnlineDevice(
                    device_id=row.id,
                    name=row.name,
                    display_name=display_name,
                    effective_role=role,
                    platform=row.platform,
                    allow_exec=bool(row.allow_exec),
                    allow_file_write=bool(row.allow_file_write),
                    allow_web_fetch=bool(row.allow_web_fetch),
                    allow_browser=bool(row.allow_browser),
                    allow_screen=bool(row.allow_screen),
                    allow_input=bool(row.allow_input),
                    online=is_device_online(row),
                    mcp_servers=sorted(mcp_by_device.get(row.id, [])),
                )
            )

    roster.sort(key=lambda device: (not device.online, device.display_name))
    return roster


def _capability_summary(device: OnlineDevice) -> str:
    """Compact capability rendering for the system prompt roster."""

    def flag(enabled: bool) -> str:
        return "on" if enabled else "off"

    return (
        f"exec:{flag(device.allow_exec)} file-write:{flag(device.allow_file_write)} "
        f"web-fetch:{flag(device.allow_web_fetch)} browser:{flag(device.allow_browser)} "
        f"screen:{flag(device.allow_screen)} input:{flag(device.allow_input)}"
    )


def render_roster_prompt(roster: list[OnlineDevice]) -> str:
    """Render the per-turn online device roster injected into the system prompt.

    Returns an empty string when the team has no devices at all (nothing to
    inject). Offline devices are listed compactly so the model knows they
    exist but cannot be reached right now.
    """
    if not roster:
        return ""

    online = [device for device in roster if device.online]
    offline = [device for device in roster if not device.online]

    lines = [
        "## Online devices (live roster)",
        "Devices currently reachable for this team. Every device-capable tool "
        "accepts an optional `target_device` argument (device NAME, case-insensitive, "
        "or device UUID) that routes the call to exactly that device over the NATS "
        "Device RPC v4 bridge. With exactly one online device you may omit it "
        "(auto-route); with several online devices you MUST set it.",
    ]
    for device in online:
        suffix = f" — Device MCP: {', '.join(device.mcp_servers)}" if device.mcp_servers else ""
        lines.append(
            f"- {device.display_name} [{device.platform}] [role: {device.effective_role}] "
            f"({device.device_id}) — {_capability_summary(device)}{suffix} — ONLINE"
        )
    if offline:
        names = ", ".join(device.display_name for device in offline)
        lines.append(f"Offline devices (not reachable right now): {names}.")
    if any(device.allow_browser for device in online):
        lines.append(_COBROWSER_HINT)
    if any(device.allow_screen or device.allow_input for device in online):
        lines.append(_DESKTOP_CONTROL_HINT)
    return "\n".join(lines)


#: One-line pointer to the built-in browser skill; appended to the roster only
#: while at least one ONLINE device has ``allow_browser`` turned on.
_COBROWSER_HINT = (
    "Co-Browser: the Desktop app's built-in browser is available — read "
    "/ovo-skills/browser/SKILL.md before driving it, then use "
    "`device_browser_action` (action='tabs.list' to see open tabs, 'evaluate' to "
    "run JS in the page, 'screenshot' to look at it)."
)

#: Compact pointer to the native desktop-control tools, appended while at least
#: one ONLINE device allows screen capture or input injection.
_DESKTOP_CONTROL_HINT = (
    "Desktop control: screen/input tools are available — read "
    "/ovo-skills/desktop/SKILL.md first, then use `device_screen_capture` + "
    "`device_input_elements` / `device_input_click` / `device_input_scroll` / "
    "`device_input_type` / `device_input_hotkey` / `device_fast_action`. "
    "Stop immediately if a result reports paused_for_fullscreen_game or "
    "paused_by_human."
)


def target_device_property(online_devices: list[OnlineDevice]) -> dict[str, object]:
    """Static JSON-schema property injected as ``target_device`` into tool schemas.

    Intentionally omits a dynamic ``enum`` of currently online devices so tool
    schemas stay byte-identical across device online/offline transitions
    (preserving provider Prompt Cache). Live roster updates travel via Lazy
    Diff ``<system-reminder>`` blocks in ``DeviceRoutingMiddleware``.
    """
    _ = online_devices  # kept in signature for backwards compatibility
    return {
        "type": "string",
        "description": (
            "Execution target: pass 'server' (or omit it on built-in tools) to "
            "run on the cloud server; pass a paired device name (case-insensitive) "
            "or device UUID to route to that paired device. When several devices "
            "are online, specify the exact device name/UUID for device calls. "
            "It is stripped before the call reaches the device or any upstream MCP server."
        ),
    }


def inject_target_device(
    schema: dict[str, Any], online_devices: list[OnlineDevice]
) -> dict[str, Any]:
    """Return a COPY of a JSON-schema dict with ``target_device`` injected.

    The original schema is never mutated (callers may share tool instances).
    Existing ``properties`` are preserved; ``target_device`` is optional
    (never added to ``required``).
    """
    properties = dict(schema.get("properties") or {})
    properties["target_device"] = target_device_property(online_devices)
    injected: dict[str, object] = {**schema, "properties": properties}
    return injected


def strip_target_device(args: dict[str, object]) -> tuple[str | None, dict[str, object]]:
    """Pop ``target_device`` from tool args; returns ``(target, remaining_args)``.

    ``None``/empty-string targets are normalised to ``None`` (unspecified).
    The returned dict NEVER contains ``target_device``, so nothing downstream
    (device handler payload, upstream MCP ``additionalProperties: false``
    validation) can ever observe it.
    """
    remaining = dict(args)
    raw = remaining.pop("target_device", None)
    if isinstance(raw, str):
        stripped = raw.strip()
        return (stripped or None), remaining
    return None, remaining


def resolve_target_device(roster: list[OnlineDevice], target: str | None) -> Resolution:
    """Resolve ``target`` (name or UUID, may be None) against the roster.

    Semantics (Phase 3 roadmap P3-PR0):
    - ``None`` + 0 online        -> ``device_offline``.
    - ``None`` + exactly 1 online -> that device (auto-route).
    - ``None`` + >=2 online      -> ``device_ambiguous`` listing all names.
    - explicit target            -> NAME (case-insensitive) or UUID match among
      ACL-reachable devices; unknown / cross-tenant -> ``device_not_accessible``;
      matched but offline -> ``device_offline`` for that device.
    """
    accessible_names = [device.name for device in roster]
    online = [device for device in roster if device.online]

    if is_reserved_cloud_target(target):
        return Resolution(
            error=RoutingError(
                code=ERROR_DEVICE_NOT_ACCESSIBLE,
                message=(
                    f"'{target}' is reserved for the cloud server and cannot be "
                    "targeted by device-only tools."
                ),
                online_devices=[d.name for d in online],
                accessible_devices=accessible_names,
            )
        )

    if target is None:
        if not online:
            return Resolution(
                error=RoutingError(
                    code=ERROR_DEVICE_OFFLINE,
                    message="no online devices are available for this team",
                    accessible_devices=accessible_names,
                )
            )
        if len(online) == 1:
            return Resolution(device=online[0])
        names = ", ".join(device.name for device in online)
        return Resolution(
            error=RoutingError(
                code=ERROR_DEVICE_AMBIGUOUS,
                message=(
                    f"{len(online)} devices are online ({names}); "
                    "set `target_device` to pick one"
                ),
                online_devices=[device.name for device in online],
                accessible_devices=accessible_names,
            )
        )

    needle = target.strip()
    lowered = needle.lower()

    # 1) exact UUID match on any ACL-reachable device.
    try:
        wanted_uuid = uuid.UUID(needle)
    except ValueError:
        wanted_uuid = None
    if wanted_uuid is not None:
        for device in roster:
            if device.device_id == wanted_uuid:
                if not device.online:
                    return Resolution(
                        error=RoutingError(
                            code=ERROR_DEVICE_OFFLINE,
                            message=f"device '{device.name}' is not online",
                            online_devices=[d.name for d in online],
                            accessible_devices=accessible_names,
                        )
                    )
                return Resolution(device=device)

    # 2) Exact case-insensitive display_name match (handles disambiguated names).
    for device in roster:
        if device.display_name.lower() == lowered:
            if not device.online:
                return Resolution(
                    error=RoutingError(
                        code=ERROR_DEVICE_OFFLINE,
                        message=f"device '{device.display_name}' is not online",
                        online_devices=[d.display_name for d in online],
                        accessible_devices=[d.display_name for d in roster],
                    )
                )
            return Resolution(device=device)

    # 3) Case-insensitive raw name match (ambiguous if multiple share the name).
    raw_matches = [d for d in roster if d.name.lower() == lowered]
    if len(raw_matches) > 1:
        names = ", ".join(d.display_name for d in raw_matches)
        return Resolution(
            error=RoutingError(
                code=ERROR_DEVICE_AMBIGUOUS,
                message=(
                    f"multiple devices match '{needle}' ({names}); "
                    "set `target_device` to the exact disambiguated name or UUID"
                ),
                online_devices=[d.display_name for d in online],
                accessible_devices=[d.display_name for d in roster],
            )
        )
    if len(raw_matches) == 1:
        device = raw_matches[0]
        if not device.online:
            return Resolution(
                error=RoutingError(
                    code=ERROR_DEVICE_OFFLINE,
                    message=f"device '{device.display_name}' is not online",
                    online_devices=[d.display_name for d in online],
                    accessible_devices=[d.display_name for d in roster],
                )
            )
        return Resolution(device=device)

    # 3) unknown or cross-tenant: rejected without leaking other teams' names.
    return Resolution(
        error=RoutingError(
            code=ERROR_DEVICE_NOT_ACCESSIBLE,
            message=f"device '{needle}' is not paired with this team (or not authorized)",
            online_devices=[d.name for d in online],
        )
    )


def routing_error_payload(error: RoutingError) -> dict[str, object]:
    """Model-facing JSON payload for a routing error (tool result body)."""
    payload: dict[str, object] = {"error": error.code, "message": error.message}
    if error.online_devices:
        payload["online_devices"] = error.online_devices
    if error.accessible_devices:
        payload["accessible_devices"] = error.accessible_devices
    return payload
