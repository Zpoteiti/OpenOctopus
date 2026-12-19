from __future__ import annotations

import json
import math
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Any, Literal, Protocol
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openctopus_server.admission import KeyedAdmission
from openctopus_server.channels.types import ToolProfile
from openctopus_server.config import get_settings
from openctopus_server.db.models import Device
from openctopus_server.devices.dependencies import get_device_registry
from openctopus_server.devices.mcp_routes import (
    FrozenMcpEntryRoute,
    McpRouteSelectionError,
    OwnerMcpSnapshot,
    SelectedMcpCall,
    select_mcp_call,
)
from openctopus_server.devices.protocol import MAX_TEXT_FRAME_BYTES, ToolResultFrame
from openctopus_server.devices.registry import (
    DeviceBusyError,
    DeviceIssueGuard,
    DeviceMcpUnavailableError,
    DeviceOutcomeUnknownError,
    DeviceProtocolError,
    DeviceRegistry,
    DeviceUnavailableError,
)
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import OpenOctopusError
from openctopus_server.mcp.authority import ServerMcpAuthorityFence
from openctopus_server.mcp.routes import (
    CompositeMcpSnapshot,
    FrozenServerMcpEntryRoute,
    SelectedCompositeMcpCall,
    ServerMcpRouteSelectionError,
    select_composite_mcp_call,
)
from openctopus_server.network_policy import SsrfPolicy
from openctopus_server.services import acl, devices
from openctopus_server.services.devices import (
    DeviceRole,
    is_path_within_device_workspace,
    parse_stored_mcp_catalog,
)
from openctopus_server.services.server_mcp import load_envelope as load_server_mcp_envelope
from openctopus_server.services.system_config import load_web_fetch_policy
from openctopus_server.tools.base import (
    RawToolResultContent,
    Tool,
    ToolContext,
    ToolResult,
    ToolRoutingMode,
)
from openctopus_server.tools.channel_attachments import (
    ChannelAdapterLookup,
    ReadChannelAttachmentTool,
)
from openctopus_server.tools.cloud_sandbox import CloudSandboxTool
from openctopus_server.tools.cron import CronTool
from openctopus_server.tools.device_field import (
    DEVICE_FIELD_MARKER,
    DEVICE_FIELD_NAME,
    openoctopus_device_field,
)
from openctopus_server.tools.file_results import (
    CLIENT_FILE_MUTATIONS,
    attach_device_to_client_file_result,
)
from openctopus_server.tools.file_transfer import FileTransferTool
from openctopus_server.tools.mcp_discovery import (
    LOAD_MCP_TOOLS_NAME,
    LOAD_MCP_TOOLS_SCHEMA,
    MAX_LOAD_MCP_TOOLS_PER_CALL,
    SEARCH_MCP_TOOLS_NAME,
    SEARCH_MCP_TOOLS_SCHEMA,
    persist_session_mcp_tool_names,
    search_mcp_snapshot,
    server_tool_names,
)
from openctopus_server.tools.message import (
    MessageDeliveryRouter,
    MessageTargetResolver,
    MessageTool,
)
from openctopus_server.tools.result import normalize_tool_result
from openctopus_server.tools.self_manage import (
    SELF_MANAGE_TOOL_NAMES,
    build_self_manage_tools,
)
from openctopus_server.tools.skill_discovery import (
    MAX_SEARCH_SKILLS_LIMIT,
    SEARCH_SKILLS_NAME,
    SEARCH_SKILLS_SCHEMA,
    persist_session_skill_ids,
    search_skill_catalog,
)
from openctopus_server.tools.truncate import truncate_head
from openctopus_server.tools.web_fetch import (
    HtmlContentConverter,
    PolicyLoader,
    Resolver,
    WebFetchTool,
)
from openctopus_server.tools.web_search import WebSearchTool
from openctopus_server.tools.workspace_backend import WorkspaceToolDispatcher
from openctopus_server.tools.workspace_files import build_workspace_file_tools
from openctopus_server.workspace.file_content import DocumentParser
from openctopus_server.workspace.fs import WorkspaceFS
from openctopus_server.workspace.resolver import (
    WorkspaceResolutionScope,
    current_workspace_resolution_scope,
    workspace_resolution_scope,
)
from openctopus_server.workspace.service import WorkspaceService
from openctopus_server.workspace.skills import SkillCatalogEntry

_DEVICE_TOOL_TIMEOUT_SECONDS = 60.0
_EXEC_REPORT_DEFAULT_MS = 30_000
_WRITE_REPORT_DEFAULT_MS = 1_000
_WRITE_WAIT_DEFAULT_MS = 10_000
_DEVICE_TRANSPORT_GRACE_SECONDS = 5.0
_DEVICE_LIST_TIMEOUT_SECONDS = 10.0
_LIST_MAX_OUTPUT_CHARS = 16_000
_EXEC_RESULT_METADATA_CHARS = 16_384
_MAX_JSON_BYTES_PER_CHAR = 6
# Besides the requested output, exec reports may include an absolute cwd built
# from a 4096-character workspace plus a 4096-character relative path.  Reserve
# its worst-case JSON escaping and the fixed status fields without making the
# Client trim authoritative diagnostics to fit transport credit.
_RESULT_ENVELOPE_BYTES = 64 * 1024


_DEVICE_MCP_MAX_RESULT_BYTES = 1024 * 1024
_PROVIDER_SCHEMA_CACHE_MAX = 64


class DeviceToolDispatcher(Protocol):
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
        on_issued: Callable[[], None] | None = None,
    ) -> ToolResultFrame: ...

    async def dispatch_mcp_tool(
        self,
        *,
        route: FrozenMcpEntryRoute,
        user_id: UUID,
        name: str,
        args: dict[str, object],
        max_result_bytes: int,
        timeout_seconds: float,
        chat_session_id: UUID | None = None,
        on_issued: Callable[[], None] | None = None,
        issue_guard: DeviceIssueGuard | None = None,
    ) -> ToolResultFrame: ...


READ_ONLY_DEVICE_TOOLS: frozenset[str] = frozenset(
    {"read_file", "list_dir", "find_files", "grep"}
)

# M5 hard capability switches: which per-device capability gates each tool.
_DEVICE_CAPABILITY_BY_TOOL: dict[str, str] = {
    "exec": "allow_exec",
    "write_stdin": "allow_exec",
    "web_fetch": "allow_web_fetch",
    **{name: "allow_file_write" for name in CLIENT_FILE_MUTATIONS},
}

_EXEC_AUDIT_COMMAND_MAX_CHARS = 512


@dataclass(frozen=True)
class DeviceExecAuditRecord:
    """One audited device ``exec`` adjudication (M5 L3 full execution audit)."""

    user_id: UUID
    session_id: UUID | None
    device_id: UUID
    device_name: str
    command: str
    cwd: str | None
    verdict: str
    exit_code: int | None
    elapsed_ms: int | None
    succeeded: bool


DeviceExecAuditSink = Callable[[DeviceExecAuditRecord], Awaitable[None]]


def _device_exec_audit_summary(record: DeviceExecAuditRecord) -> str:
    """Build a secret-free audit summary: device, verdict, exit code, timing, command."""

    command = record.command.replace("\n", " ").strip()
    if len(command) > _EXEC_AUDIT_COMMAND_MAX_CHARS:
        command = command[:_EXEC_AUDIT_COMMAND_MAX_CHARS] + "..."
    cwd = record.cwd if record.cwd else "-"
    exit_code = "null" if record.exit_code is None else str(record.exit_code)
    elapsed_ms = "null" if record.elapsed_ms is None else str(record.elapsed_ms)
    return (
        f"device={record.device_name} verdict={record.verdict} "
        f"exit_code={exit_code} elapsed_ms={elapsed_ms} cwd={cwd} command={command!r}"
    )


def _parse_exec_report_fields(content: str) -> tuple[int | None, str | None, int | None]:
    """Extract ``(exit_code, cwd, elapsed_ms)`` from a Client exec text report."""

    exit_code: int | None = None
    cwd: str | None = None
    elapsed_ms: int | None = None
    for line in content.splitlines():
        if line.startswith("exit_code="):
            raw = line[len("exit_code=") :]
            if raw.isdigit():
                exit_code = int(raw)
        elif line.startswith("cwd="):
            cwd = line[len("cwd=") :] or None
        elif line.startswith("elapsed_ms="):
            raw = line[len("elapsed_ms=") :]
            if raw.isdigit():
                elapsed_ms = int(raw)
    return exit_code, cwd, elapsed_ms


def _exec_command_preview(args: Mapping[str, Any]) -> str:
    command = args.get("command")
    return command if isinstance(command, str) else ""


def _exec_working_dir(args: Mapping[str, Any]) -> str | None:
    working_dir = args.get("working_dir")
    return working_dir if isinstance(working_dir, str) else None


def _exec_report_text(content: RawToolResultContent) -> str | None:
    """Recover the Client exec text report from a normalized tool result."""

    if isinstance(content, str):
        return content
    for block in content:
        text = block.get("text") if isinstance(block, dict) else None
        if isinstance(text, str) and "session_id=" in text:
            return text
    return None


@dataclass(frozen=True, slots=True)
class ResolvedDeviceTarget:
    device_id: UUID
    owner_id: UUID
    canonical_name: str
    role: DeviceRole
    workspace_path: str
    allow_exec: bool = True
    allow_file_write: bool = True
    allow_web_fetch: bool = True

    def capability_enabled(self, field_name: str) -> bool:
        return bool(getattr(self, field_name, True))


DeviceResolver = Callable[[UUID, str], Awaitable[ResolvedDeviceTarget | UUID | None]]
McpRouteResolver = Callable[[UUID, FrozenMcpEntryRoute], Awaitable[UUID | bool | None]]


class ServerMcpDispatcher(Protocol):
    async def dispatch_server_mcp(
        self,
        *,
        route: FrozenServerMcpEntryRoute,
        user_id: UUID,
        session_id: UUID,
        name: str,
        args: dict[str, object],
        on_issued: Callable[[], None] | None = None,
        issue_guard: Callable[[], bool] | None = None,
    ) -> ToolResult: ...


@lru_cache
def get_content_converter() -> DocumentParser:
    settings = get_settings()
    return DocumentParser(
        admission=KeyedAdmission(
            global_limit=settings.content_conversion_max_concurrency,
            per_key_limit=1,
            timeout_seconds=settings.content_conversion_queue_timeout_seconds,
        ),
        timeout_seconds=settings.content_conversion_timeout_seconds,
        converter_url=settings.converter_url,
    )


@lru_cache
def get_web_fetch_admission() -> KeyedAdmission:
    settings = get_settings()
    return KeyedAdmission(
        global_limit=settings.web_fetch_max_concurrency,
        per_key_limit=settings.web_fetch_max_concurrency_per_user,
        timeout_seconds=settings.web_fetch_queue_timeout_seconds,
    )


def get_web_search_admission() -> KeyedAdmission:
    settings = get_settings()
    return KeyedAdmission(
        global_limit=settings.web_search_max_concurrency,
        per_key_limit=settings.web_search_max_concurrency_per_user,
        timeout_seconds=settings.web_search_queue_timeout_seconds,
    )


def inject_device_routing(
    tool_schema: dict[str, Any],
    *,
    sites: list[str] | tuple[str, ...],
) -> dict[str, Any]:
    merged = deepcopy(tool_schema)
    input_schema = _input_schema(merged)
    properties = _properties(input_schema)
    if DEVICE_FIELD_NAME in properties:
        raise ValueError(f"source schema already defines {DEVICE_FIELD_NAME}")

    properties[DEVICE_FIELD_NAME] = openoctopus_device_field(
        "Which install site to execute on.",
        sites=sites,
    )
    required = input_schema.setdefault("required", [])
    if not isinstance(required, list):
        raise ValueError("tool input_schema.required must be a list")
    required.append(DEVICE_FIELD_NAME)
    return merged


def extend_openoctopus_device_enums(
    tool_schema: dict[str, Any],
    *,
    extra: list[str] | tuple[str, ...] = (),
    by_field: Mapping[str, list[str] | tuple[str, ...]] | None = None,
) -> dict[str, Any]:
    merged = deepcopy(tool_schema)
    input_schema = _input_schema(merged)
    properties = _properties(input_schema)
    for field_name, value in properties.items():
        if not isinstance(value, dict) or value.get(DEVICE_FIELD_MARKER) is not True:
            continue
        current = value.get("enum")
        if not isinstance(current, list):
            raise ValueError("marked device field must define an enum list")
        additions = by_field.get(field_name, extra) if by_field is not None else extra
        value["enum"] = [*current, *(site for site in additions if site not in current)]
    return merged


class ToolRegistry:
    def __init__(
        self,
        tools: Iterable[Tool],
        *,
        device_resolver: DeviceResolver | None = None,
        mcp_route_resolver: McpRouteResolver | None = None,
        server_mcp_dispatcher: ServerMcpDispatcher | None = None,
        server_mcp_authority: ServerMcpAuthorityFence | None = None,
        mcp_tool_loader: Callable[[UUID, UUID, Sequence[str]], Awaitable[None]] | None = None,
        skill_tool_loader: Callable[[UUID, UUID, Sequence[str]], Awaitable[None]] | None = None,
        device_exec_audit: DeviceExecAuditSink | None = None,
    ) -> None:
        self._device_resolver = device_resolver
        self._mcp_route_resolver = mcp_route_resolver
        self._server_mcp_dispatcher = server_mcp_dispatcher
        self._server_mcp_authority = server_mcp_authority
        self._mcp_tool_loader = mcp_tool_loader
        self._skill_tool_loader = skill_tool_loader
        self._device_exec_audit = device_exec_audit
        self._tools: dict[str, Tool] = {}
        self._provider_schema_cache: OrderedDict[
            tuple[
                ToolProfile,
                tuple[str, ...],
                tuple[str, ...],
                str | None,
                tuple[str, ...] | None,
                tuple[str, ...],
                bool,
            ],
            tuple[dict[str, Any], ...],
        ] = OrderedDict()
        for tool in tools:
            name = tool.name()
            if name.startswith("mcp_"):
                raise ValueError("the mcp_ prefix is reserved for dynamic MCP capabilities")
            if name in self._tools:
                raise ValueError(f"duplicate tool name: {name}")
            schema_name = tool.schema().get("name")
            if schema_name != name:
                raise ValueError(f"tool name/schema mismatch: {name!r} != {schema_name!r}")
            self._tools[name] = tool

    @property
    def tool_names(self) -> frozenset[str]:
        return frozenset(self._tools) | {
            SEARCH_MCP_TOOLS_NAME,
            LOAD_MCP_TOOLS_NAME,
            SEARCH_SKILLS_NAME,
        }

    def set_skill_tool_loader(
        self,
        loader: Callable[[UUID, UUID, Sequence[str]], Awaitable[None]],
    ) -> None:
        if self._skill_tool_loader is None:
            self._skill_tool_loader = loader

    def get_tool_schemas(
        self,
        *,
        tool_profile: ToolProfile = "owner_full",
        device_names: Iterable[str] = (),
        read_only_device_names: Iterable[str] = (),
        mcp_snapshot: OwnerMcpSnapshot | CompositeMcpSnapshot | None = None,
        loaded_mcp_names: Collection[str] | None = None,
        disabled_tools: Collection[str] = (),
        skill_search_enabled: bool = False,
    ) -> list[dict[str, Any]]:
        full_sites = tuple(device_names)
        full_set = frozenset(full_sites)
        ro_sites = tuple(name for name in read_only_device_names if name not in full_set)
        all_sites = (*full_sites, *ro_sites)
        loaded_key = tuple(sorted(set(loaded_mcp_names))) if loaded_mcp_names is not None else None
        disabled_key = tuple(sorted(set(disabled_tools)))
        disabled_set = frozenset(disabled_key)
        cache_key = (
            tool_profile,
            full_sites,
            ro_sites,
            mcp_snapshot.shape_key if mcp_snapshot is not None else None,
            loaded_key,
            disabled_key,
            skill_search_enabled,
        )
        cached = self._provider_schema_cache.get(cache_key)
        if cached is not None:
            self._provider_schema_cache.move_to_end(cache_key)
            return list(cached)
        schemas: list[dict[str, Any]] = []
        for tool in self._tools.values():
            tool_name = tool.name()
            if tool_name in disabled_set:
                continue
            source_schema = tool.schema_for_profile(tool_profile)
            if source_schema is None:
                continue
            if tool.routing_mode is ToolRoutingMode.CLIENT_ONLY:
                if not full_sites:
                    continue
                schema = inject_device_routing(source_schema, sites=full_sites)
            elif tool.routing_mode is ToolRoutingMode.ROUTING_ONLY:
                sites = (
                    ("server", *all_sites)
                    if tool_name in READ_ONLY_DEVICE_TOOLS
                    else ("server", *full_sites)
                )
                schema = inject_device_routing(source_schema, sites=sites)
            elif tool.routing_mode is ToolRoutingMode.INTRINSIC_DEVICE:
                if tool_name == "file_transfer":
                    schema = extend_openoctopus_device_enums(
                        source_schema,
                        by_field={
                            "openoctopus_src_device": all_sites,
                            "openoctopus_dst_device": full_sites,
                        },
                    )
                else:
                    schema = extend_openoctopus_device_enums(
                        source_schema,
                        extra=all_sites,
                    )
            else:
                schema = deepcopy(source_schema)
            schemas.append(schema)
        if tool_profile == "owner_full" and skill_search_enabled:
            schemas.append(deepcopy(SEARCH_SKILLS_SCHEMA))
        if tool_profile == "owner_full" and mcp_snapshot is not None:
            if loaded_mcp_names is None:
                schemas.extend(
                    schema.model_dump(mode="json", exclude_none=True)
                    for schema in mcp_snapshot.schemas
                )
            else:
                loaded_set = frozenset(loaded_mcp_names)
                schemas.append(deepcopy(SEARCH_MCP_TOOLS_SCHEMA))
                schemas.append(deepcopy(LOAD_MCP_TOOLS_SCHEMA))
                schemas.extend(
                    schema.model_dump(mode="json", exclude_none=True)
                    for schema in mcp_snapshot.schemas
                    if schema.name in loaded_set
                )
        frozen = tuple(schemas)
        self._provider_schema_cache[cache_key] = frozen
        self._provider_schema_cache.move_to_end(cache_key)
        while len(self._provider_schema_cache) > _PROVIDER_SCHEMA_CACHE_MAX:
            self._provider_schema_cache.popitem(last=False)
        return list(frozen)

    async def execute(
        self,
        *,
        name: str,
        args: dict[str, Any],
        ctx: ToolContext,
        device_targets: Mapping[str, UUID] | None = None,
        mcp_snapshot: OwnerMcpSnapshot | CompositeMcpSnapshot | None = None,
        device_registry: DeviceToolDispatcher | None = None,
        on_issued: Callable[[], None] | None = None,
        loaded_mcp_names: Collection[str] | None = None,
        disabled_tools: Collection[str] = (),
        skill_catalog: Sequence[SkillCatalogEntry] = (),
    ) -> ToolResult:
        scope = WorkspaceResolutionScope(
            allow_personal_resources=ctx.allow_personal_resources,
            channel_binding_id=ctx.channel_binding_id,
            default_workspace_id=ctx.default_workspace_id,
        )
        with workspace_resolution_scope(scope):
            return await self._execute_in_scope(
                name=name,
                args=args,
                ctx=ctx,
                device_targets=device_targets,
                mcp_snapshot=mcp_snapshot,
                device_registry=device_registry,
                on_issued=on_issued,
                loaded_mcp_names=loaded_mcp_names,
                disabled_tools=disabled_tools,
                skill_catalog=skill_catalog,
            )

    async def _execute_in_scope(
        self,
        *,
        name: str,
        args: dict[str, Any],
        ctx: ToolContext,
        device_targets: Mapping[str, UUID] | None = None,
        mcp_snapshot: OwnerMcpSnapshot | CompositeMcpSnapshot | None = None,
        device_registry: DeviceToolDispatcher | None = None,
        on_issued: Callable[[], None] | None = None,
        loaded_mcp_names: Collection[str] | None = None,
        disabled_tools: Collection[str] = (),
        skill_catalog: Sequence[SkillCatalogEntry] = (),
    ) -> ToolResult:
        if name in frozenset(disabled_tools):
            return _normalized_error(
                ErrorCode.TOOL_NOT_ALLOWED,
                f"Tool '{name}' is disabled",
            )

        profile_error = _profile_gate(ctx.tool_profile, name=name, args=args)
        if profile_error is not None:
            return profile_error

        if name == SEARCH_MCP_TOOLS_NAME:
            return _execute_search_mcp_tools(
                args=args,
                mcp_snapshot=mcp_snapshot,
                loaded_mcp_names=loaded_mcp_names,
                on_issued=on_issued,
            )
        if name == LOAD_MCP_TOOLS_NAME:
            return await _execute_load_mcp_tools(
                args=args,
                ctx=ctx,
                mcp_snapshot=mcp_snapshot,
                loaded_mcp_names=loaded_mcp_names,
                mcp_tool_loader=self._mcp_tool_loader,
                on_issued=on_issued,
            )
        if name == SEARCH_SKILLS_NAME:
            return await _execute_search_skills(
                args=args,
                ctx=ctx,
                skill_catalog=skill_catalog,
                skill_tool_loader=self._skill_tool_loader,
                on_issued=on_issued,
            )

        tool = self._tools.get(name)
        if tool is None:
            if (
                loaded_mcp_names is not None
                and mcp_snapshot is not None
                and any(schema.name == name for schema in mcp_snapshot.schemas)
                and name not in frozenset(loaded_mcp_names)
            ):
                return _normalized_error(
                    ErrorCode.TOOL_INVALID_ARGS,
                    f"MCP tool '{name}' is not loaded yet. "
                    f"Call {LOAD_MCP_TOOLS_NAME}(names=['{name}']) first.",
                )
            try:
                selected: SelectedMcpCall | SelectedCompositeMcpCall | None
                if isinstance(mcp_snapshot, CompositeMcpSnapshot):
                    selected = select_composite_mcp_call(
                        mcp_snapshot,
                        final_name=name,
                        provider_args=args,
                    )
                elif mcp_snapshot is not None:
                    selected = select_mcp_call(
                        mcp_snapshot,
                        final_name=name,
                        provider_args=args,
                    )
                else:
                    selected = None
            except (McpRouteSelectionError, ServerMcpRouteSelectionError) as exc:
                return _normalized_error(_selection_error_code(exc), exc.message)
            if selected is None:
                return _normalized_error(
                    ErrorCode.TOOL_INVALID_ARGS,
                    f"Unknown tool: {name}",
                )
            if isinstance(selected.route, FrozenServerMcpEntryRoute):
                if self._server_mcp_dispatcher is None:
                    return _normalized_error(
                        ErrorCode.TOOL_MCP_UNAVAILABLE,
                        "Server MCP capability is unavailable",
                    )
                return await _execute_mcp_on_server(
                    dispatcher=self._server_mcp_dispatcher,
                    route=selected.route,
                    name=name,
                    args=selected.source_args,
                    ctx=ctx,
                    on_issued=on_issued,
                    server_mcp_authority=self._server_mcp_authority,
                )
            if self._mcp_route_resolver is None:
                return _normalized_error(
                    ErrorCode.TOOL_MCP_UNAVAILABLE,
                    "MCP capability is no longer available",
                )
            try:
                route_resolution = await self._mcp_route_resolver(
                    ctx.user_id,
                    selected.route,
                )
            except Exception:
                return _normalized_error(
                    ErrorCode.TOOL_DB_ERROR,
                    "MCP capability state could not be verified",
                )
            if route_resolution is False or route_resolution is None:
                return _normalized_error(
                    ErrorCode.TOOL_MCP_UNAVAILABLE,
                    "MCP capability changed before it could be called",
                )
            mcp_owner_user_id = (
                ctx.user_id if route_resolution is True else route_resolution
            )
            if device_registry is None:
                return _normalized_error(
                    ErrorCode.TOOL_DEVICE_UNREACHABLE,
                    "MCP install site is unavailable",
                )
            return await _execute_mcp_on_device(
                device_registry=device_registry,
                route=selected.route,
                owner_user_id=mcp_owner_user_id,
                name=name,
                args=selected.source_args,
                ctx=ctx,
                on_issued=on_issued,
                server_mcp_authority=self._server_mcp_authority,
            )

        routed_args = dict(args)
        routed_ctx = ctx
        client_limits: tuple[int, float] | None = None
        if tool.routing_mode in {
            ToolRoutingMode.ROUTING_ONLY,
            ToolRoutingMode.CLIENT_ONLY,
        }:
            device = routed_args.pop(DEVICE_FIELD_NAME, None)
            if device is None:
                return _normalized_error(
                    ErrorCode.TOOL_MISSING_REQUIRED_FIELD,
                    f"Missing required field: {DEVICE_FIELD_NAME}",
                )
            if tool.routing_mode is ToolRoutingMode.CLIENT_ONLY:
                try:
                    client_limits = _client_call_limits(name, routed_args)
                except (ValidationError, ValueError):
                    return _normalized_error(
                        ErrorCode.TOOL_INVALID_ARGS,
                        "Tool arguments are invalid",
                    )
            if device != "server" or tool.routing_mode is ToolRoutingMode.CLIENT_ONLY:
                device_id = device_targets.get(device) if device_targets is not None else None
                if device_id is None or device_registry is None:
                    return _normalized_error(
                        ErrorCode.TOOL_DEVICE_UNREACHABLE,
                        f"Tool install site is unavailable: {device}",
                    )
                owner_user_id = ctx.user_id
                expected_device_name = device
                live_target: ResolvedDeviceTarget | UUID | None = None
                if self._device_resolver is not None:
                    live_target = await self._device_resolver(ctx.user_id, device)
                    if isinstance(live_target, ResolvedDeviceTarget):
                        if live_target.device_id != device_id:
                            return _normalized_error(
                                ErrorCode.TOOL_DEVICE_UNREACHABLE,
                                f"Tool install site is unavailable: {device}",
                            )
                        if live_target.role == "viewer":
                            if name not in READ_ONLY_DEVICE_TOOLS:
                                return _normalized_error(
                                    ErrorCode.TOOL_NOT_ALLOWED,
                                    f"Viewers cannot invoke '{name}' on device '{device}'",
                                )
                            raw_path = routed_args.get("path")
                            candidate_path = raw_path if isinstance(raw_path, str) else None
                            if not is_path_within_device_workspace(
                                live_target.workspace_path,
                                candidate_path,
                            ):
                                return _normalized_error(
                                    ErrorCode.TOOL_PATH_OUTSIDE_WORKSPACE,
                                    "Viewers can only access paths inside the device workspace",
                                )
                        owner_user_id = live_target.owner_id
                        expected_device_name = live_target.canonical_name
                    elif live_target != device_id:
                        return _normalized_error(
                            ErrorCode.TOOL_DEVICE_UNREACHABLE,
                            f"Tool install site is unavailable: {device}",
                        )
                # M5 L1 hard device capability gate: deny before dispatch so no
                # session, even in Turbo mode, can bypass the device switches.
                capability_field = _DEVICE_CAPABILITY_BY_TOOL.get(name)
                if (
                    capability_field is not None
                    and isinstance(live_target, ResolvedDeviceTarget)
                    and not live_target.capability_enabled(capability_field)
                ):
                    if name == "exec" and self._device_exec_audit is not None:
                        await self._device_exec_audit(
                            DeviceExecAuditRecord(
                                user_id=live_target.owner_id,
                                session_id=ctx.session_id,
                                device_id=live_target.device_id,
                                device_name=live_target.canonical_name,
                                command=_exec_command_preview(routed_args),
                                cwd=_exec_working_dir(routed_args),
                                verdict="denied_by_policy",
                                exit_code=None,
                                elapsed_ms=None,
                                succeeded=False,
                            )
                        )
                    return _normalized_error(
                        ErrorCode.DEVICE_CAPABILITY_DISABLED,
                        f"Device '{device}' has '{capability_field}' disabled; "
                        f"'{name}' is unavailable on this device",
                    )
                result = await _execute_on_device(
                    device_registry=device_registry,
                    device_id=device_id,
                    device_name=device,
                    expected_device_name=expected_device_name,
                    owner_user_id=owner_user_id,
                    name=name,
                    args=routed_args,
                    ctx=ctx,
                    max_output_chars=(
                        client_limits[0] if client_limits is not None else tool.max_output_chars()
                    ),
                    timeout_seconds=(
                        client_limits[1]
                        if client_limits is not None
                        else _DEVICE_TOOL_TIMEOUT_SECONDS
                    ),
                    on_issued=on_issued,
                )
                if name == "exec" and self._device_exec_audit is not None:
                    report = _exec_report_text(result.content)
                    report_exit, report_cwd, report_elapsed = (
                        _parse_exec_report_fields(report)
                        if report is not None
                        else (None, None, None)
                    )
                    await self._device_exec_audit(
                        DeviceExecAuditRecord(
                            user_id=owner_user_id,
                            session_id=ctx.session_id,
                            device_id=device_id,
                            device_name=device,
                            command=_exec_command_preview(routed_args),
                            cwd=report_cwd or _exec_working_dir(routed_args),
                            verdict=ctx.exec_verdict or "auto_allowed",
                            exit_code=report_exit,
                            elapsed_ms=report_elapsed,
                            succeeded=not result.is_error,
                        )
                    )
                return result
            routed_ctx = replace(ctx, openoctopus_device=device)
        elif tool.routing_mode is ToolRoutingMode.INTRINSIC_DEVICE:
            routed_ctx = replace(ctx, device_targets=device_targets)
        if tool.manages_issue_boundary:
            routed_ctx = replace(routed_ctx, on_issued=on_issued)

        try:
            if on_issued is not None and not tool.manages_issue_boundary:
                on_issued()
            result = await tool.execute(routed_args, routed_ctx)
        except OpenOctopusError as exc:
            result = ToolResult(
                content=_error_text(exc.code, exc.message),
                is_error=True,
                code=exc.code,
            )
        except Exception:
            result = ToolResult(
                content=_error_text(ErrorCode.TOOL_DB_ERROR, "Tool execution failed"),
                is_error=True,
                code=ErrorCode.TOOL_DB_ERROR,
            )

        return ToolResult(
            content=normalize_tool_result(
                result.content,
            ),
            is_error=result.is_error,
            code=result.code,
            side_effect=result.side_effect if not result.is_error else None,
        )


def build_py3_registry(
    *,
    engine: AsyncEngine | None = None,
    resolver: Resolver | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    web_admission: KeyedAdmission | None = None,
    content_converter: HtmlContentConverter | None = None,
    server_mcp_dispatcher: ServerMcpDispatcher | None = None,
    server_mcp_authority: ServerMcpAuthorityFence | None = None,
) -> ToolRegistry:
    return ToolRegistry(
        (
            WebFetchTool(
                web_admission=web_admission or get_web_fetch_admission(),
                content_converter=content_converter or get_content_converter(),
                resolver=resolver,
                transport=transport,
                policy_loader=_web_fetch_policy_loader(engine),
            ),
        ),
        mcp_route_resolver=(
            _owned_mcp_route_resolver(engine) if engine is not None else None
        ),
        server_mcp_dispatcher=server_mcp_dispatcher,
        server_mcp_authority=server_mcp_authority,
        mcp_tool_loader=_session_mcp_tool_loader(engine) if engine is not None else None,
        skill_tool_loader=_session_skill_tool_loader(engine) if engine is not None else None,
    )


def build_py4_registry(
    engine: AsyncEngine,
    workspace_service: WorkspaceService,
    workspace_fs: WorkspaceFS,
    *,
    resolver: Resolver | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    web_admission: KeyedAdmission | None = None,
    content_converter: DocumentParser | None = None,
    device_registry: DeviceRegistry | None = None,
    server_mcp_dispatcher: ServerMcpDispatcher | None = None,
    server_mcp_authority: ServerMcpAuthorityFence | None = None,
    message_target_resolver: MessageTargetResolver | None = None,
    message_delivery_router: MessageDeliveryRouter | None = None,
    searxng_url: str | None = None,
    web_search_admission: KeyedAdmission | None = None,
    channel_adapter_lookup: ChannelAdapterLookup | None = None,
    connection_manager_provider: Callable[[], Any] | None = None,
    browser_admission_provider: Callable[[], Any] | None = None,
) -> ToolRegistry:
    settings = get_settings()
    devices = device_registry or get_device_registry()
    converter = content_converter or get_content_converter()
    backend = WorkspaceToolDispatcher(
        engine,
        workspace_service,
        document_parser=converter,
    )
    effective_searxng_url = (
        searxng_url if searxng_url is not None else settings.searxng_url
    )
    optional_search_tools: tuple[Tool, ...] = (
        (
            WebSearchTool(
                base_url=effective_searxng_url,
                admission=web_search_admission or get_web_search_admission(),
                transport=transport,
            ),
        )
        if effective_searxng_url
        else ()
    )
    return ToolRegistry(
        (
            WebFetchTool(
                web_admission=web_admission or get_web_fetch_admission(),
                content_converter=converter,
                resolver=resolver,
                transport=transport,
                policy_loader=_web_fetch_policy_loader(engine),
            ),
            *optional_search_tools,
            MessageTool(
                engine,
                workspace_service,
                target_resolver=message_target_resolver,
                delivery_router=message_delivery_router,
                device_registry=devices,
            ),
            ReadChannelAttachmentTool(
                adapter_lookup=channel_adapter_lookup,
                document_parser=converter,
            ),
            CronTool(engine),
            *build_self_manage_tools(
                engine,
                workspace_service,
                device_registry=devices,
                connection_manager_provider=connection_manager_provider,
                browser_admission_provider=browser_admission_provider,
            ),
            FileTransferTool(
                engine,
                workspace_service,
                devices,
                workspace_fs,
            ),
            _ClientOnlyTool("exec", _EXEC_SCHEMA),
            _ClientOnlyTool("write_stdin", _WRITE_STDIN_SCHEMA),
            _ClientOnlyTool("list_exec_sessions", _LIST_EXEC_SESSIONS_SCHEMA),
            CloudSandboxTool(engine, workspace_service),
            *build_workspace_file_tools(
                backend,
                document_read_timeout_seconds=math.ceil(
                    5
                    + settings.content_conversion_queue_timeout_seconds
                    + 30
                    + settings.content_conversion_timeout_seconds
                    + 5
                ),
            ),
        ),
        device_resolver=_owned_device_resolver(engine),
        mcp_route_resolver=_owned_mcp_route_resolver(engine),
        server_mcp_dispatcher=server_mcp_dispatcher,
        server_mcp_authority=server_mcp_authority,
        mcp_tool_loader=_session_mcp_tool_loader(engine),
        skill_tool_loader=_session_skill_tool_loader(engine),
        device_exec_audit=_device_exec_audit_sink(engine),
    )


def _device_exec_audit_sink(engine: AsyncEngine) -> DeviceExecAuditSink:
    """Persist every audited device ``exec`` adjudication into the L3 audit trail."""

    from openctopus_server.services import self_audit

    async def sink(record: DeviceExecAuditRecord) -> None:
        status: Literal["ok", "denied", "failed"]
        if record.verdict.startswith("denied"):
            status = "denied"
        elif record.succeeded:
            status = "ok"
        else:
            status = "failed"
        async with AsyncSession(engine, expire_on_commit=False) as db:
            await self_audit.record(
                db,
                user_id=record.user_id,
                session_id=record.session_id,
                actor_kind="agent",
                action="device.exec",
                target_type="device",
                target_id=str(record.device_id),
                summary=_device_exec_audit_summary(record),
                status=status,
            )

    return sink


def _session_mcp_tool_loader(
    engine: AsyncEngine,
) -> Callable[[UUID, UUID, Sequence[str]], Awaitable[None]]:
    async def load(session_id: UUID, invoker_user_id: UUID, names: Sequence[str]) -> None:
        await persist_session_mcp_tool_names(
            engine,
            session_id=session_id,
            invoker_user_id=invoker_user_id,
            names=names,
        )

    return load


def _session_skill_tool_loader(
    engine: AsyncEngine,
) -> Callable[[UUID, UUID, Sequence[str]], Awaitable[None]]:
    async def load(session_id: UUID, invoker_user_id: UUID, skill_ids: Sequence[str]) -> None:
        await persist_session_skill_ids(
            engine,
            session_id=session_id,
            invoker_user_id=invoker_user_id,
            skill_ids=skill_ids,
        )

    return load


def _execute_search_mcp_tools(
    *,
    args: dict[str, Any],
    mcp_snapshot: OwnerMcpSnapshot | CompositeMcpSnapshot | None,
    loaded_mcp_names: Collection[str] | None,
    on_issued: Callable[[], None] | None,
) -> ToolResult:
    if not set(args) <= {"query", "server", "limit"} or not isinstance(args.get("query"), str):
        return _normalized_error(
            ErrorCode.TOOL_INVALID_ARGS,
            f"Invalid arguments for {SEARCH_MCP_TOOLS_NAME}",
        )
    server = args.get("server")
    if server is not None and not isinstance(server, str):
        return _normalized_error(
            ErrorCode.TOOL_INVALID_ARGS,
            f"Invalid server filter for {SEARCH_MCP_TOOLS_NAME}",
        )
    limit = args.get("limit", 10)
    if isinstance(limit, bool) or not isinstance(limit, int):
        return _normalized_error(
            ErrorCode.TOOL_INVALID_ARGS,
            f"Invalid limit for {SEARCH_MCP_TOOLS_NAME}",
        )
    if on_issued is not None:
        on_issued()
    if mcp_snapshot is None:
        matches: list[dict[str, Any]] = []
        total_available = 0
    else:
        loaded = (
            {schema.name for schema in mcp_snapshot.schemas}
            if loaded_mcp_names is None
            else loaded_mcp_names
        )
        matches = search_mcp_snapshot(
            mcp_snapshot,
            query=args["query"],
            server=server,
            limit=limit,
            loaded_names=loaded,
        )
        total_available = len(mcp_snapshot.schemas)
    return ToolResult(
        content=normalize_tool_result(
            json.dumps(
                {"matches": matches, "total_available": total_available},
                ensure_ascii=False,
            )
        )
    )


async def _execute_load_mcp_tools(
    *,
    args: dict[str, Any],
    ctx: ToolContext,
    mcp_snapshot: OwnerMcpSnapshot | CompositeMcpSnapshot | None,
    loaded_mcp_names: Collection[str] | None,
    mcp_tool_loader: Callable[[UUID, UUID, Sequence[str]], Awaitable[None]] | None,
    on_issued: Callable[[], None] | None,
) -> ToolResult:
    if not set(args).issubset({"names", "server"}) or (
        "names" not in args and "server" not in args
    ):
        return _normalized_error(
            ErrorCode.TOOL_INVALID_ARGS,
            f"Invalid arguments for {LOAD_MCP_TOOLS_NAME}",
        )
    requested: list[str] = []
    names_raw = args.get("names")
    if "names" in args:
        if (
            not isinstance(names_raw, list)
            or not (1 <= len(names_raw) <= MAX_LOAD_MCP_TOOLS_PER_CALL)
            or any(not isinstance(item, str) or not item for item in names_raw)
        ):
            return _normalized_error(
                ErrorCode.TOOL_INVALID_ARGS,
                f"Invalid arguments for {LOAD_MCP_TOOLS_NAME}",
            )
        requested.extend(names_raw)
    server_raw = args.get("server")
    loaded_set = frozenset(loaded_mcp_names) if loaded_mcp_names is not None else frozenset()
    if "server" in args:
        if not isinstance(server_raw, str) or not server_raw.strip():
            return _normalized_error(
                ErrorCode.TOOL_INVALID_ARGS,
                f"Invalid arguments for {LOAD_MCP_TOOLS_NAME}",
            )
        if mcp_snapshot is not None:
            server_matches = server_tool_names(mcp_snapshot, server_raw)
            unloaded_first = [n for n in server_matches if n not in loaded_set]
            already_first = [n for n in server_matches if n in loaded_set]
            for name in [*unloaded_first, *already_first]:
                if len(requested) >= MAX_LOAD_MCP_TOOLS_PER_CALL:
                    break
                if name not in requested:
                    requested.append(name)

    requested = list(dict.fromkeys(requested))[:MAX_LOAD_MCP_TOOLS_PER_CALL]
    available = (
        {schema.name for schema in mcp_snapshot.schemas} if mcp_snapshot is not None else set()
    )
    valid = [item for item in requested if item in available]
    unknown = [item for item in requested if item not in available]
    already_loaded = [item for item in valid if item in loaded_set]
    newly_loaded = [item for item in valid if item not in loaded_set]
    if on_issued is not None:
        on_issued()
    if newly_loaded and mcp_tool_loader is not None:
        await mcp_tool_loader(ctx.session_id, ctx.user_id, newly_loaded)
    return ToolResult(
        content=normalize_tool_result(
            json.dumps(
                {
                    "loaded": newly_loaded,
                    "already_loaded": already_loaded,
                    "unknown": unknown,
                },
                ensure_ascii=False,
            )
        )
    )


async def _execute_search_skills(
    *,
    args: dict[str, Any],
    ctx: ToolContext,
    skill_catalog: Sequence[SkillCatalogEntry],
    skill_tool_loader: Callable[[UUID, UUID, Sequence[str]], Awaitable[None]] | None,
    on_issued: Callable[[], None] | None,
) -> ToolResult:
    if not set(args).issubset({"query", "group", "limit"}):
        return _normalized_error(
            ErrorCode.TOOL_INVALID_ARGS,
            f"Invalid arguments for {SEARCH_SKILLS_NAME}",
        )
    query = args.get("query", "")
    if not isinstance(query, str):
        return _normalized_error(
            ErrorCode.TOOL_INVALID_ARGS,
            f"Invalid query for {SEARCH_SKILLS_NAME}",
        )
    group = args.get("group")
    if group is not None and not isinstance(group, str):
        return _normalized_error(
            ErrorCode.TOOL_INVALID_ARGS,
            f"Invalid group filter for {SEARCH_SKILLS_NAME}",
        )
    limit = args.get("limit", 10)
    if isinstance(limit, bool) or not isinstance(limit, int):
        return _normalized_error(
            ErrorCode.TOOL_INVALID_ARGS,
            f"Invalid limit for {SEARCH_SKILLS_NAME}",
        )
    if limit < 1 or limit > MAX_SEARCH_SKILLS_LIMIT:
        return _normalized_error(
            ErrorCode.TOOL_INVALID_ARGS,
            f"Invalid limit for {SEARCH_SKILLS_NAME}",
        )
    if on_issued is not None:
        on_issued()
    matches = search_skill_catalog(
        skill_catalog,
        query=query,
        group=group,
        limit=limit,
    )
    matched_ids = [str(match["skill_id"]) for match in matches]
    if matched_ids and skill_tool_loader is not None:
        await skill_tool_loader(ctx.session_id, ctx.user_id, matched_ids)
    return ToolResult(
        content=normalize_tool_result(
            json.dumps(
                {
                    "matches": matches,
                    "total_available": len(skill_catalog),
                },
                ensure_ascii=False,
            )
        )
    )


def _web_fetch_policy_loader(engine: AsyncEngine | None) -> PolicyLoader | None:
    if engine is None:
        return None

    async def load() -> SsrfPolicy:
        return await load_web_fetch_policy(engine)

    return load


class _ClientOnlyTool(Tool):
    routing_mode = ToolRoutingMode.CLIENT_ONLY

    def __init__(self, tool_name: str, schema: dict[str, Any]) -> None:
        self._name = tool_name
        self._schema = schema

    def name(self) -> str:
        return self._name

    def schema(self) -> dict[str, Any]:
        return deepcopy(self._schema)

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        del args, ctx
        return _normalized_error(
            ErrorCode.TOOL_DEVICE_UNREACHABLE,
            "Client-only tool was not routed to a device",
        )


_EXEC_SCHEMA: dict[str, Any] = {
    "name": "exec",
    "description": (
        "在配对设备执行命令。默认使用 pipe；需要 REPL、TTY 检测或行式交互时设置 tty=true，"
        "并为长时间交互显式设置足够大的 timeout。yield_time_ms 不延长 hard timeout。"
        "background=true 时立即转入后台并返回 session_id 与 full_output_path；"
        "前台命令若超过 yield_time_ms 未完成也会自动转入后台，退出后会自动唤醒当前会话并带回输出。"
        "拿到 running 后不要 sleep 或轮询 list_exec_sessions/write_stdin，"
        "先做不依赖该命令的其他工作，或直接结束本轮回复等待自动唤醒。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "command": {"type": "string", "minLength": 1, "maxLength": 24000},
            "working_dir": {"type": "string", "minLength": 1, "maxLength": 4096},
            "timeout": {"type": "integer", "minimum": 0, "maximum": 86400},
            "shell": {
                "type": "string",
                "enum": ["bash", "sh", "zsh", "pwsh", "powershell", "powershell_x86", "cmd"],
            },
            "login": {"type": "boolean", "default": False},
            "tty": {"type": "boolean", "default": False},
            "background": {"type": "boolean", "default": False},
            "yield_time_ms": {"type": "integer", "minimum": 0, "maximum": 30000},
            "max_output_chars": {
                "type": "integer",
                "minimum": 1000,
                "maximum": 50000,
                "default": 10000,
            },
        },
        "required": ["command"],
        "additionalProperties": False,
    },
}

_WRITE_STDIN_SCHEMA: dict[str, Any] = {
    "name": "write_stdin",
    "description": (
        "查询或操作当前聊天拥有的 exec session。pipe 的唯一非空 chars=\\u0003 是 "
        "OS interrupt 控制操作，不会写入 ETX；tty 将 chars 写入终端，其中 \\u0003 "
        "只是 best-effort Ctrl-C。必须结束进程时使用 terminate=true。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "session_id": {"type": "string", "format": "uuid"},
            "chars": {
                "type": "string",
                "maxLength": 65536,
                "description": "最多 65,536 个 Unicode 字符，且 UTF-8 编码最多 65,536 bytes",
            },
            "terminate": {"type": "boolean", "default": False},
            "yield_time_ms": {"type": "integer", "minimum": 0, "maximum": 30000},
            "wait_for": {"type": "string", "minLength": 1, "maxLength": 4096},
            "wait_timeout_ms": {"type": "integer", "minimum": 0, "maximum": 30000},
            "max_output_chars": {
                "type": "integer",
                "minimum": 1000,
                "maximum": 50000,
                "default": 10000,
            },
        },
        "required": ["session_id"],
        "additionalProperties": False,
    },
}

_LIST_EXEC_SESSIONS_SCHEMA: dict[str, Any] = {
    "name": "list_exec_sessions",
    "description": "列出当前聊天在指定可信设备上拥有的 exec sessions。",
    "input_schema": {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    },
}


class _StrictClientArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _ExecArgs(_StrictClientArgs):
    command: str = Field(min_length=1, max_length=24_000)
    working_dir: str | None = Field(default=None, min_length=1, max_length=4096)
    timeout: int | None = Field(default=None, ge=0, le=86_400)
    shell: str | None = None
    login: bool = False
    tty: bool = False
    background: bool = False
    yield_time_ms: int | None = Field(default=None, ge=0, le=30_000)
    max_output_chars: int = Field(default=10_000, ge=1000, le=50_000)

    @model_validator(mode="after")
    def _validate_cross_fields(self) -> _ExecArgs:
        if "\x00" in self.command or (self.working_dir is not None and "\x00" in self.working_dir):
            raise ValueError("exec strings must not contain NUL")
        if self.shell is not None and self.shell not in {
            "bash",
            "sh",
            "zsh",
            "pwsh",
            "powershell",
            "powershell_x86",
            "cmd",
        }:
            raise ValueError("unsupported shell")
        if (
            self.timeout == 0
            and "yield_time_ms" not in self.model_fields_set
            and not self.background
        ):
            raise ValueError("unlimited timeout requires explicit yield")
        if (
            self.timeout is not None
            and self.timeout > 60
            and "yield_time_ms" not in self.model_fields_set
            and not self.background
        ):
            raise ValueError("long timeout requires explicit yield")
        return self


class _WriteArgs(_StrictClientArgs):
    session_id: str = Field(min_length=36, max_length=36)
    chars: str | None = Field(default=None, max_length=65_536)
    terminate: bool = False
    yield_time_ms: int | None = Field(default=None, ge=0, le=30_000)
    wait_for: str | None = Field(default=None, min_length=1, max_length=4096)
    wait_timeout_ms: int | None = Field(default=None, ge=0, le=30_000)
    max_output_chars: int = Field(default=10_000, ge=1000, le=50_000)

    @field_validator("session_id")
    @classmethod
    def _require_uuid7(cls, value: str) -> str:
        parsed = UUID(value)
        if parsed.version != 7:
            raise ValueError("session ID must be UUID v7")
        return value

    @model_validator(mode="after")
    def _validate_operation(self) -> _WriteArgs:
        if self.chars is not None and len(self.chars.encode("utf-8")) > 65_536:
            raise ValueError("chars exceeds UTF-8 byte limit")
        if self.terminate and ((self.chars is not None and self.chars != "") or self.wait_for):
            raise ValueError("terminate cannot be combined with input or wait_for")
        if self.wait_for is not None and "yield_time_ms" in self.model_fields_set:
            raise ValueError("wait_for and yield_time_ms are mutually exclusive")
        if self.wait_for is None and "wait_timeout_ms" in self.model_fields_set:
            raise ValueError("wait_timeout_ms requires wait_for")
        return self


class _ListArgs(_StrictClientArgs):
    pass


def _client_call_limits(name: str, args: dict[str, Any]) -> tuple[int, float]:
    if name == "exec":
        exec_args = _ExecArgs.model_validate(args, strict=True)
        if exec_args.background:
            report_ms = 0
        else:
            report_ms = (
                exec_args.yield_time_ms
                if exec_args.yield_time_ms is not None
                else _EXEC_REPORT_DEFAULT_MS
            )
        return (
            exec_args.max_output_chars,
            report_ms / 1000 + _DEVICE_TRANSPORT_GRACE_SECONDS,
        )
    if name == "write_stdin":
        write_args = _WriteArgs.model_validate(args, strict=True)
        if write_args.wait_for is not None:
            report_ms = (
                write_args.wait_timeout_ms
                if write_args.wait_timeout_ms is not None
                else _WRITE_WAIT_DEFAULT_MS
            )
        else:
            report_ms = (
                write_args.yield_time_ms
                if write_args.yield_time_ms is not None
                else _WRITE_REPORT_DEFAULT_MS
            )
        write_grace = _DEVICE_TRANSPORT_GRACE_SECONDS if write_args.chars else 0.0
        return (
            write_args.max_output_chars,
            report_ms / 1000 + _DEVICE_TRANSPORT_GRACE_SECONDS + write_grace,
        )
    if name == "list_exec_sessions":
        _ListArgs.model_validate(args, strict=True)
        return _LIST_MAX_OUTPUT_CHARS, _DEVICE_LIST_TIMEOUT_SECONDS
    raise ValueError("unknown client-only tool")


def _owned_device_resolver(
    engine: AsyncEngine,
) -> DeviceResolver:
    async def resolve(user_id: UUID, name: str) -> ResolvedDeviceTarget | None:
        scope = current_workspace_resolution_scope()
        async with AsyncSession(engine, expire_on_commit=False) as db:
            target = await devices.accessible_target(
                db,
                user_id=user_id,
                name=name,
                current_channel_binding_id=scope.channel_binding_id,
                allow_personal_resources=scope.allow_personal_resources,
            )
        if target is None:
            return None
        return ResolvedDeviceTarget(
            device_id=target.id,
            owner_id=target.owner_id,
            canonical_name=target.snapshot.name,
            role=target.role,
            workspace_path=target.snapshot.workspace_path,
            allow_exec=target.snapshot.allow_exec,
            allow_file_write=target.snapshot.allow_file_write,
            allow_web_fetch=target.snapshot.allow_web_fetch,
        )

    return resolve


def _owned_mcp_route_resolver(engine: AsyncEngine) -> McpRouteResolver:
    async def resolve(user_id: UUID, route: FrozenMcpEntryRoute) -> UUID | None:
        scope = current_workspace_resolution_scope()
        async with AsyncSession(engine, expire_on_commit=False) as db:
            if route.server_config_revision is not None:
                server_envelope = await load_server_mcp_envelope(db)
                if (
                    server_envelope.config_revision != route.server_config_revision
                    or route.server
                    in {config.name for config in server_envelope.mcp_servers}
                ):
                    return None
            device = await db.get(Device, route.device_id)
            if device is None:
                return None
            canonical_name = route.canonical_device_name or route.device_name
            if (
                device.name != canonical_name
                or device.config_revision != route.config_revision
            ):
                return None
            role = await acl.resolve_device_role(
                db,
                device=device,
                user_id=user_id,
                current_channel_binding_id=scope.channel_binding_id,
                channel_only=not scope.allow_personal_resources,
            )
            if role not in {"owner", "editor"}:
                return None
            row = device.mcp_catalog
            owner_id = device.user_id
        if not isinstance(row, dict):
            return None
        try:
            catalog = parse_stored_mcp_catalog(row)
        except OpenOctopusError:
            return None
        if catalog.digest != route.catalog_digest:
            return None
        matched = any(
            entry.enabled
            and entry.entry_id == route.entry_id
            and entry.server == route.server
            and entry.surface == route.surface
            and entry.raw_name == route.raw_name
            and entry.invocation_identity == route.invocation_identity
            and entry.final_name == route.final_name
            for server in catalog.servers
            for entry in server.entries
        )
        return owner_id if matched else None

    return resolve


def _selection_error_code(
    exc: McpRouteSelectionError | ServerMcpRouteSelectionError,
) -> ErrorCode:
    try:
        return ErrorCode(exc.code)
    except ValueError:
        return ErrorCode.TOOL_INVALID_ARGS


def _profile_gate(
    tool_profile: ToolProfile,
    *,
    name: str,
    args: Mapping[str, Any],
) -> ToolResult | None:
    if tool_profile == "owner_full":
        return None
    if tool_profile == "message_only":
        allowed_message_args = frozenset({"content", "channel", "chat_id"})
        if name == "message" and args.keys() <= allowed_message_args:
            return None
        if name in SELF_MANAGE_TOOL_NAMES:
            # `@ovo` tools stay hidden from group-chat schemas, but if one is
            # invoked anyway the tool itself enforces RBAC and audits the denial.
            return None
    return _normalized_error(
        ErrorCode.TOOL_NOT_ALLOWED,
        "Tool is not allowed for this turn",
    )


def _normalized_error(code: ErrorCode, message: str) -> ToolResult:
    return ToolResult(
        content=normalize_tool_result(_error_text(code, message)),
        is_error=True,
        code=code,
    )


def _error_text(code: ErrorCode, message: str) -> str:
    return f"[{code.value}] {message}"


async def _execute_mcp_on_device(
    *,
    device_registry: DeviceToolDispatcher,
    route: FrozenMcpEntryRoute,
    owner_user_id: UUID,
    name: str,
    args: dict[str, Any],
    ctx: ToolContext,
    on_issued: Callable[[], None] | None,
    server_mcp_authority: ServerMcpAuthorityFence | None,
) -> ToolResult:
    issued = False

    def mark_issued() -> None:
        nonlocal issued
        issued = True
        if on_issued is not None:
            on_issued()

    try:
        raw = await device_registry.dispatch_mcp_tool(
            route=route,
            user_id=owner_user_id,
            name=name,
            args=args,
            max_result_bytes=_DEVICE_MCP_MAX_RESULT_BYTES,
            timeout_seconds=_DEVICE_TOOL_TIMEOUT_SECONDS,
            chat_session_id=ctx.session_id,
            on_issued=mark_issued,
            issue_guard=(
                None
                if server_mcp_authority is None
                else lambda: server_mcp_authority.device_issue(route)
            ),
        )
    except DeviceBusyError:
        return _normalized_error(
            ErrorCode.TOOL_DEVICE_BUSY,
            "MCP install site is busy",
        )
    except DeviceMcpUnavailableError:
        return _normalized_error(
            ErrorCode.TOOL_MCP_UNAVAILABLE,
            "MCP capability is not ready on the selected device",
        )
    except DeviceOutcomeUnknownError:
        return _normalized_error(
            ErrorCode.TOOL_EXECUTION_OUTCOME_UNKNOWN,
            "MCP call may have executed, but its outcome is unknown; do not replay it blindly",
        )
    except DeviceUnavailableError:
        if issued:
            return _normalized_error(
                ErrorCode.TOOL_EXECUTION_OUTCOME_UNKNOWN,
                "MCP call may have executed, but its outcome is unknown; do not replay it blindly",
            )
        return _normalized_error(
            ErrorCode.TOOL_DEVICE_UNREACHABLE,
            "MCP install site became unavailable",
        )
    except (DeviceProtocolError, TimeoutError):
        if issued:
            return _normalized_error(
                ErrorCode.TOOL_EXECUTION_OUTCOME_UNKNOWN,
                "MCP call may have executed, but its outcome is unknown; do not replay it blindly",
            )
        return _normalized_error(
            ErrorCode.TOOL_MCP_ERROR,
            "MCP call failed before it was issued",
        )
    except Exception:
        if issued:
            return _normalized_error(
                ErrorCode.TOOL_EXECUTION_OUTCOME_UNKNOWN,
                "MCP call may have executed, but its outcome is unknown; do not replay it blindly",
            )
        return _normalized_error(
            ErrorCode.TOOL_MCP_ERROR,
            "MCP call failed",
        )

    code: ErrorCode | None = None
    if raw.code is not None:
        try:
            code = ErrorCode(raw.code)
        except ValueError:
            pass
    if raw.is_error and code is None:
        code = ErrorCode.TOOL_MCP_ERROR
    content = _bounded_mcp_content(raw)
    return ToolResult(
        content=normalize_tool_result(content, max_chars=_LIST_MAX_OUTPUT_CHARS),
        is_error=raw.is_error,
        code=code,
    )


async def _execute_mcp_on_server(
    *,
    dispatcher: ServerMcpDispatcher,
    route: FrozenServerMcpEntryRoute,
    name: str,
    args: dict[str, Any],
    ctx: ToolContext,
    on_issued: Callable[[], None] | None,
    server_mcp_authority: ServerMcpAuthorityFence | None,
) -> ToolResult:
    issued = False

    def mark_issued() -> None:
        nonlocal issued
        issued = True
        if on_issued is not None:
            on_issued()

    try:
        return await dispatcher.dispatch_server_mcp(
            route=route,
            user_id=ctx.user_id,
            session_id=ctx.session_id,
            name=name,
            args=args,
            on_issued=mark_issued,
            issue_guard=(
                None
                if server_mcp_authority is None
                else lambda: server_mcp_authority.server_issue_allowed(route)
            ),
        )
    except Exception:
        if issued:
            return _normalized_error(
                ErrorCode.TOOL_EXECUTION_OUTCOME_UNKNOWN,
                "MCP call may have executed, but its outcome is unknown; do not replay it blindly",
            )
        return _normalized_error(
            ErrorCode.TOOL_MCP_ERROR,
            "MCP call failed before it was issued",
        )


def _bounded_mcp_content(raw: ToolResultFrame) -> str | list[dict[str, Any]]:
    if isinstance(raw.content, str):
        return raw.content
    remaining = _LIST_MAX_OUTPUT_CHARS
    blocks: list[dict[str, Any]] = []
    for raw_block in raw.content:
        block = raw_block.model_dump()
        text = block.get("text")
        if not isinstance(text, str):
            blocks.append(block)
            continue
        if remaining <= 0:
            continue
        block["text"] = truncate_head(text, remaining)
        blocks.append(block)
        remaining -= min(len(text), remaining)
    return blocks


async def _execute_on_device(
    *,
    device_registry: DeviceToolDispatcher,
    device_id: UUID,
    device_name: str,
    expected_device_name: str,
    owner_user_id: UUID,
    name: str,
    args: dict[str, Any],
    ctx: ToolContext,
    max_output_chars: int,
    timeout_seconds: float,
    on_issued: Callable[[], None] | None,
) -> ToolResult:
    try:
        raw = await device_registry.dispatch_tool(
            device_id=device_id,
            user_id=owner_user_id,
            name=name,
            args=args,
            max_result_bytes=_device_result_credit(name, max_output_chars),
            timeout_seconds=timeout_seconds,
            expected_device_name=expected_device_name,
            chat_session_id=ctx.session_id,
            on_issued=on_issued,
        )
    except DeviceBusyError:
        return _normalized_error(
            ErrorCode.TOOL_DEVICE_BUSY,
            "Tool install site is busy",
        )
    except DeviceOutcomeUnknownError:
        return _normalized_error(
            ErrorCode.TOOL_EXECUTION_OUTCOME_UNKNOWN,
            "Device call may have executed, but its outcome is unknown",
        )
    except (DeviceUnavailableError, TimeoutError):
        return _normalized_error(
            ErrorCode.TOOL_DEVICE_UNREACHABLE,
            "Tool install site became unavailable",
        )

    code: ErrorCode | None = None
    if raw.code is not None:
        try:
            code = ErrorCode(raw.code)
        except ValueError:
            pass
    content = (
        raw.content
        if isinstance(raw.content, str)
        else [block.model_dump() for block in raw.content]
    )
    if not raw.is_error and name in CLIENT_FILE_MUTATIONS:
        if not isinstance(content, str):
            return _normalized_error(
                ErrorCode.TOOL_EXECUTION_OUTCOME_UNKNOWN,
                "Device file operation completed but returned an invalid result",
            )
        try:
            content = attach_device_to_client_file_result(
                name,
                content,
                device=device_name,
            )
        except (TypeError, ValueError):
            return _normalized_error(
                ErrorCode.TOOL_EXECUTION_OUTCOME_UNKNOWN,
                "Device file operation completed but returned an invalid result",
            )
    result_max_chars = max_output_chars
    if name in {"exec", "write_stdin"}:
        # The Client has already bounded the requested stdout/stderr/output.
        # Preserve its separate status, cwd, truncation, and cleanup fields;
        # they are part of the report contract rather than extra tool output.
        result_max_chars += _EXEC_RESULT_METADATA_CHARS
    return ToolResult(
        content=normalize_tool_result(content, max_chars=result_max_chars),
        is_error=raw.is_error,
        code=code,
    )


def _device_result_credit(name: str, max_output_chars: int) -> int:
    if name == "read_file":
        # An 8 MiB image is returned as base64 safe blocks rather than bounded
        # text, so it needs the full control-frame allowance.
        return MAX_TEXT_FRAME_BYTES
    return min(
        MAX_TEXT_FRAME_BYTES,
        max_output_chars * _MAX_JSON_BYTES_PER_CHAR + _RESULT_ENVELOPE_BYTES,
    )


def _input_schema(tool_schema: dict[str, Any]) -> dict[str, Any]:
    value = tool_schema.get("input_schema")
    if not isinstance(value, dict):
        raise ValueError("tool schema must contain an input_schema object")
    return value


def _properties(input_schema: dict[str, Any]) -> dict[str, Any]:
    value = input_schema.get("properties")
    if not isinstance(value, dict):
        raise ValueError("tool input_schema must contain a properties object")
    return value
