"""On-demand `@ovo` self-management agent tools (M4-PR2).

These tools let the owner manage their own OpenOctopus account from any chat
surface (Web, WeChat, WeCom, Discord, ...) without a terminal. They are wired
into the tool registry but stay hidden from ordinary turns: the chat runtime
only projects their schemas when the inbound message mentions `@ovo`, keeping
the base prompt token cost flat.

Security red lines enforced here:

- Personal self-management requires an invoker user with the ``owner_full``
  tool profile. Strangers in shared group chats (``message_only`` turns) are
  hard-rejected with ``self_manage_permission_denied`` and a ``denied`` audit
  row; they can never trigger a write.
- Admin self-management additionally requires ``user.is_admin`` and a
  ``personal`` session scope (never a shared group).
- High-risk operations (skill delete, plugin/MCP delete, safety switches)
  require an explicit ``confirm=true`` argument.
- Every self-management write — success, denial, or failure — lands in
  ``agent_self_audit_logs`` via :mod:`openctopus_server.services.self_audit`.
- No credential, token, API key, or secret value is ever returned or audited.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID

import yaml
from pydantic import BaseModel, ConfigDict, Field, StrictInt, TypeAdapter, ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openctopus_server.chat.prompt import _load_shared_skills, _load_skills
from openctopus_server.config import resolve_public_base_url
from openctopus_server.db.models import (
    ChannelBinding,
    CronJob,
    Device,
    DiscordConfig,
    LlmUsageEvent,
    SlackConfig,
    TelegramConfig,
    User,
    UserWeChatConnection,
    WeComConfig,
)
from openctopus_server.devices.dependencies import get_device_registry
from openctopus_server.dto.config import ConfigPatch
from openctopus_server.dto.plugins import PluginEnableRequest, PluginPatchRequest
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import OpenOctopusError, WorkspaceError
from openctopus_server.identifiers import validate_display_identifier_name
from openctopus_server.plugins.catalog import get_plugin_spec
from openctopus_server.services import acl, self_audit, system_config
from openctopus_server.services import channel_bindings as binding_store
from openctopus_server.services import mcp_connections as mcp_store
from openctopus_server.services import plugins as plugin_store
from openctopus_server.tools.base import Tool, ToolContext, ToolResult, ToolRoutingMode
from openctopus_server.workspace.builtin_skills import get_builtin_skill_library
from openctopus_server.workspace.service import WorkspaceService
from openctopus_server.workspace.skills import (
    DEFAULT_SKILL_GROUP,
    get_skills_cache,
    parse_skill_manifest,
)

SELF_MANAGE_TOOL_NAMES: tuple[str, ...] = (
    "ovo_status",
    "ovo_manage_soul",
    "ovo_manage_skill",
    "ovo_manage_plugin",
    "ovo_manage_channel_binding",
    "ovo_admin_status",
    "ovo_admin_update_safety",
)
"""Registry tool names projected only when the turn mentions `@ovo`."""

SELF_MANAGE_MAX_OUTPUT_CHARS = 16_000
_SOUL_MAX_CHARS = 32_000
_SKILL_DESCRIPTION_MAX_CHARS = 1024
_SKILL_GROUP_MAX_CHARS = 64
_SKILL_BODY_MAX_CHARS = 256_000
_GROUP_GUIDANCE_MAX_CHARS = 500
_OAUTH_POLL_INTERVAL_SECONDS = 0.5
_OAUTH_POLL_DEADLINE_SECONDS = 15.0

# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

_OVO_STATUS_SCHEMA: dict[str, Any] = {
    "name": "ovo_status",
    "description": (
        "Read-only overview of the caller's own OpenOctopus account: devices, enabled "
        "plugins and MCP connections, skill counts, cron jobs, memory size, and recent "
        "spend. Never exposes secrets."
    ),
    "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
}

_OVO_MANAGE_SOUL_SCHEMA: dict[str, Any] = {
    "name": "ovo_manage_soul",
    "description": "Read or update the caller's personal SOUL.md persona instructions.",
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["read", "update"], "description": "Operation."},
            "content": {
                "type": "string",
                "maxLength": _SOUL_MAX_CHARS,
                "description": "New SOUL.md Markdown content; required for update.",
            },
        },
        "required": ["action"],
        "additionalProperties": False,
    },
}

_OVO_MANAGE_SKILL_SCHEMA: dict[str, Any] = {
    "name": "ovo_manage_skill",
    "description": (
        "List, read, create/update, or delete the caller's personal skills "
        "(skills/<name>/SKILL.md). Delete is high-risk and requires confirm=true."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["list", "read", "upsert", "delete"],
                "description": "Operation.",
            },
            "name": {"type": "string", "maxLength": 128, "description": "Skill name."},
            "description": {
                "type": "string",
                "maxLength": _SKILL_DESCRIPTION_MAX_CHARS,
                "description": "Skill description (required for upsert).",
            },
            "group": {
                "type": "string",
                "maxLength": _SKILL_GROUP_MAX_CHARS,
                "description": "Optional skill group label.",
            },
            "always_on": {"type": "boolean", "description": "Always preload this skill."},
            "body": {
                "type": "string",
                "maxLength": _SKILL_BODY_MAX_CHARS,
                "description": "Markdown instructions body (required for upsert).",
            },
            "confirm": {"type": "boolean", "description": "Required true for delete."},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
}

_OVO_MANAGE_PLUGIN_SCHEMA: dict[str, Any] = {
    "name": "ovo_manage_plugin",
    "description": (
        "Browse the plugin catalog, list enabled plugins, start an OAuth login link, "
        "toggle a plugin, or uninstall it. Delete is high-risk and requires "
        "confirm=true. Never returns tokens or API keys."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["catalog", "list", "enable_oauth", "set_enabled", "delete"],
                "description": "Operation.",
            },
            "plugin_id": {"type": "string", "maxLength": 64, "description": "Plugin id."},
            "enabled": {"type": "boolean", "description": "Desired state for set_enabled."},
            "confirm": {"type": "boolean", "description": "Required true for delete."},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
}

_OVO_MANAGE_CHANNEL_BINDING_SCHEMA: dict[str, Any] = {
    "name": "ovo_manage_channel_binding",
    "description": (
        "List channel bindings visible to the caller and update a binding's group reply "
        "policy (group_mode: mention | all | ai_decides, plus group_reply_guidance). "
        "Updating requires manage permission on the binding."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["list", "update_group_policy"],
                "description": "Operation.",
            },
            "binding_id": {"type": "string", "format": "uuid", "description": "Binding id."},
            "group_mode": {
                "type": "string",
                "enum": ["mention", "all", "ai_decides"],
                "description": "New group reply mode.",
            },
            "group_reply_guidance": {
                "type": "string",
                "maxLength": _GROUP_GUIDANCE_MAX_CHARS,
                "description": "Optional guidance injected for group replies.",
            },
        },
        "required": ["action"],
        "additionalProperties": False,
    },
}

_OVO_ADMIN_STATUS_SCHEMA: dict[str, Any] = {
    "name": "ovo_admin_status",
    "description": (
        "Admin only: system health, cloud browser concurrency occupancy, global safety "
        "switches, user count, and per-channel connection overview. Personal sessions only."
    ),
    "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
}

_OVO_ADMIN_UPDATE_SAFETY_SCHEMA: dict[str, Any] = {
    "name": "ovo_admin_update_safety",
    "description": (
        "Admin only: adjust non-sensitive runtime switches (browser_enabled, "
        "prompt_injection_defender_enabled, per-user spend ceilings). High-risk: requires "
        "confirm=true and a personal session. Never touches passwords or API keys."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "browser_enabled": {"type": "boolean"},
            "prompt_injection_defender_enabled": {"type": "boolean"},
            "spend_daily_usd_limit": {"type": "number", "minimum": 0},
            "spend_daily_token_limit": {"type": "integer", "minimum": 0},
            "spend_monthly_usd_limit": {"type": "number", "minimum": 0},
            "spend_monthly_token_limit": {"type": "integer", "minimum": 0},
            "confirm": {"type": "boolean", "description": "Required true."},
        },
        "additionalProperties": False,
    },
}


# ---------------------------------------------------------------------------
# Argument models
# ---------------------------------------------------------------------------


class _SoulReadArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["read"]


class _SoulUpdateArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["update"]
    content: str = Field(min_length=1, max_length=_SOUL_MAX_CHARS)


_SoulArgs = Annotated[_SoulReadArgs | _SoulUpdateArgs, Field(discriminator="action")]
_SOUL_ARGS_ADAPTER: TypeAdapter[_SoulArgs] = TypeAdapter(_SoulArgs)


class _SkillListArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["list"]


class _SkillReadArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["read"]
    name: str = Field(min_length=1, max_length=128)


class _SkillUpsertArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["upsert"]
    name: str = Field(min_length=1, max_length=128)
    description: str = Field(min_length=1, max_length=_SKILL_DESCRIPTION_MAX_CHARS)
    group: str | None = Field(default=None, max_length=_SKILL_GROUP_MAX_CHARS)
    always_on: bool = False
    body: str = Field(min_length=1, max_length=_SKILL_BODY_MAX_CHARS)


class _SkillDeleteArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["delete"]
    name: str = Field(min_length=1, max_length=128)
    confirm: bool = False


_SkillArgs = Annotated[
    _SkillListArgs | _SkillReadArgs | _SkillUpsertArgs | _SkillDeleteArgs,
    Field(discriminator="action"),
]
_SKILL_ARGS_ADAPTER: TypeAdapter[_SkillArgs] = TypeAdapter(_SkillArgs)


class _PluginCatalogArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["catalog"]


class _PluginListArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["list"]


class _PluginEnableOAuthArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["enable_oauth"]
    plugin_id: str = Field(min_length=1, max_length=64)


class _PluginSetEnabledArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["set_enabled"]
    plugin_id: str = Field(min_length=1, max_length=64)
    enabled: bool


class _PluginDeleteArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["delete"]
    plugin_id: str = Field(min_length=1, max_length=64)
    confirm: bool = False


_PluginArgs = Annotated[
    _PluginCatalogArgs | _PluginListArgs | _PluginEnableOAuthArgs
    | _PluginSetEnabledArgs | _PluginDeleteArgs,
    Field(discriminator="action"),
]
_PLUGIN_ARGS_ADAPTER: TypeAdapter[_PluginArgs] = TypeAdapter(_PluginArgs)


class _BindingListArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["list"]


class _BindingUpdateArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["update_group_policy"]
    binding_id: UUID
    group_mode: Literal["mention", "all", "ai_decides"] | None = None
    group_reply_guidance: str | None = Field(default=None, max_length=_GROUP_GUIDANCE_MAX_CHARS)


_BindingArgs = Annotated[_BindingListArgs | _BindingUpdateArgs, Field(discriminator="action")]
_BINDING_ARGS_ADAPTER: TypeAdapter[_BindingArgs] = TypeAdapter(_BindingArgs)


class _SafetyArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    browser_enabled: bool | None = None
    prompt_injection_defender_enabled: bool | None = None
    spend_daily_usd_limit: float | None = Field(default=None, ge=0)
    spend_daily_token_limit: StrictInt | None = Field(default=None, ge=0)
    spend_monthly_usd_limit: float | None = Field(default=None, ge=0)
    spend_monthly_token_limit: StrictInt | None = Field(default=None, ge=0)
    confirm: bool = False

    def provided_fields(self) -> dict[str, Any]:
        return {
            key: getattr(self, key)
            for key in (
                "browser_enabled",
                "prompt_injection_defender_enabled",
                "spend_daily_usd_limit",
                "spend_daily_token_limit",
                "spend_monthly_usd_limit",
                "spend_monthly_token_limit",
            )
            if key in self.model_fields_set
        }


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


class _PermissionDeniedError(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


async def _personal_user(db: AsyncSession, ctx: ToolContext) -> User:
    """Personal self-management gate: an invoker user with owner-full profile."""
    if ctx.tool_profile != "owner_full" or ctx.user_id is None:
        raise _PermissionDeniedError(
            "self-management requires the account owner's full tool profile"
        )
    user = await db.get(User, ctx.user_id)
    if user is None:
        raise _PermissionDeniedError("the invoker account no longer exists")
    return user


async def _admin_user(db: AsyncSession, ctx: ToolContext) -> User:
    """Admin gate: admin account, owner-full profile, personal session only."""
    user = await _personal_user(db, ctx)
    if ctx.session_scope != "personal":
        raise _PermissionDeniedError("admin self-management requires a personal session")
    if not user.is_admin:
        raise _PermissionDeniedError("admin self-management requires an admin account")
    return user


async def _audit_write(
    engine: AsyncEngine,
    ctx: ToolContext,
    *,
    action: str,
    target_type: str,
    target_id: str | None,
    summary: str,
    status: self_audit.AuditStatus,
) -> None:
    """Persist one audit row in a fresh session so callers stay transaction-clean."""
    if ctx.user_id is None:
        return
    async with AsyncSession(engine, expire_on_commit=False) as db:
        await self_audit.record(
            db,
            user_id=ctx.user_id,
            session_id=ctx.session_id,
            actor_kind="agent",
            action=action,
            target_type=target_type,
            target_id=target_id,
            summary=summary,
            status=status,
        )


def _json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)


def _error(code: ErrorCode, message: str) -> ToolResult:
    return ToolResult(content=f"[{code.value}] {message}", is_error=True, code=code)


def _invalid_args(message: str = "Self-management arguments are invalid") -> ToolResult:
    return _error(ErrorCode.TOOL_INVALID_ARGS, message)


def _service_error(exc: OpenOctopusError) -> ToolResult:
    if exc.code is ErrorCode.AUTH_FORBIDDEN:
        return _error(ErrorCode.SELF_MANAGE_PERMISSION_DENIED, exc.message)
    if exc.code in {ErrorCode.NOT_FOUND, ErrorCode.WORKSPACE_NOT_FOUND}:
        return _error(ErrorCode.NOT_FOUND, exc.message)
    if exc.code is ErrorCode.WORKSPACE_PERMISSION_DENIED:
        return _error(ErrorCode.SELF_MANAGE_PERMISSION_DENIED, exc.message)
    return _error(ErrorCode.TOOL_DB_ERROR, exc.message)


def _normalize_skill_name(name: str) -> str:
    try:
        normalized = validate_display_identifier_name(name)
    except ValueError as exc:
        raise _PermissionDeniedError("skill name contains forbidden characters") from exc
    if normalized != name:
        raise _PermissionDeniedError("skill name must match its normalized display form")
    return normalized


def _render_skill_md(
    *, name: str, description: str, group: str | None, always_on: bool, body: str
) -> bytes:
    frontmatter: dict[str, object] = {"name": name, "description": description}
    if group:
        frontmatter["group"] = group
    frontmatter["always_on"] = always_on
    header = yaml.safe_dump(frontmatter, allow_unicode=True, sort_keys=False)
    return f"---\n{header}---\n{body}".encode()


class _SelfManageTool(Tool):
    routing_mode = ToolRoutingMode.PURE_SERVER

    def __init__(
        self,
        engine: AsyncEngine,
        workspace_service: WorkspaceService,
    ) -> None:
        self._engine = engine
        self._workspace_service = workspace_service


# ---------------------------------------------------------------------------
# ovo_status
# ---------------------------------------------------------------------------


class OvoStatusTool(_SelfManageTool):
    def __init__(
        self,
        engine: AsyncEngine,
        workspace_service: WorkspaceService,
        *,
        device_registry: Any = None,
    ) -> None:
        super().__init__(engine, workspace_service)
        self._device_registry = device_registry

    def name(self) -> str:
        return "ovo_status"

    def schema(self) -> dict[str, Any]:
        return deepcopy(_OVO_STATUS_SCHEMA)

    def max_output_chars(self) -> int:
        return SELF_MANAGE_MAX_OUTPUT_CHARS

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        del args
        device_registry = (
            self._device_registry if self._device_registry is not None else get_device_registry()
        )
        try:
            async with AsyncSession(self._engine, expire_on_commit=False) as db:
                user = await _personal_user(db, ctx)
                payload = await _build_status(
                    db,
                    user=user,
                    workspace_service=self._workspace_service,
                    device_registry=device_registry,
                )
            return ToolResult(content=_json(payload))
        except _PermissionDeniedError as denied:
            await _audit_write(
                self._engine,
                ctx,
                action="status.read",
                target_type="account",
                target_id=None,
                summary=f"Denied ovo_status: {denied.reason}",
                status="denied",
            )
            return _error(ErrorCode.SELF_MANAGE_PERMISSION_DENIED, denied.reason)
        except Exception:
            return _error(ErrorCode.TOOL_DB_ERROR, "Self-management storage is unavailable")


async def _build_status(
    db: AsyncSession,
    *,
    user: User,
    workspace_service: WorkspaceService,
    device_registry: Any,
) -> dict[str, Any]:
    devices = list(
        (
            await db.scalars(
                select(Device)
                .where(Device.user_id == user.id)
                .order_by(Device.created_at, Device.id)
            )
        ).all()
    )
    device_items: list[dict[str, Any]] = []
    for device in devices:
        try:
            online = await device_registry.is_online(device.id, user_id=user.id)
        except Exception:
            online = False
        device_items.append({"name": device.name, "online": online})

    catalog = await plugin_store.catalog_items(db, user)
    plugin_items = [
        {
            "plugin_id": item.plugin_id,
            "display_name": item.display_name,
            "enabled": item.enabled,
            "status": item.status,
        }
        for item in catalog
    ]
    connections = await mcp_store.visible_connections(db, user)
    mcp_items = [
        {"name": row.name, "scope": mcp_store.connection_scope(row), "enabled": row.enabled}
        for row in connections
    ]

    personal_skills = await _load_skills(
        workspace_service, user_id=user.id, cache=get_skills_cache()
    )
    workspace_pairs = await acl.list_accessible_workspaces(
        db, user_id=user.id, current_channel_binding_id=None, channel_only=False
    )
    shared_count = 0
    for workspace, _role in workspace_pairs:
        workspace_ref = f"{workspace.name}@{workspace.suffix}"
        shared_skills = await _load_shared_skills(
            workspace_service,
            workspace_id=workspace.id,
            workspace_ref=workspace_ref,
            cache=get_skills_cache(),
        )
        shared_count += len(shared_skills)

    cron_count = await db.scalar(
        select(func.count()).select_from(CronJob).where(CronJob.user_id == user.id)
    )

    memory_entries: int | None = None
    try:
        async with db.begin_nested():
            memory_entries = await db.scalar(
                text("SELECT count(*) FROM agent_memory WHERE path LIKE :prefix"),
                {"prefix": f"{user.id}/%"},
            )
    except Exception:
        memory_entries = None

    spend_cutoff = datetime.now(UTC) - timedelta(days=7)
    spend_row = (
        await db.execute(
            select(
                func.coalesce(func.sum(LlmUsageEvent.input_tokens), 0),
                func.coalesce(func.sum(LlmUsageEvent.output_tokens), 0),
                func.coalesce(func.sum(LlmUsageEvent.total_tokens), 0),
                func.count(),
            ).where(
                LlmUsageEvent.user_id == user.id,
                LlmUsageEvent.created_at >= spend_cutoff,
            )
        )
    ).one()

    return {
        "account": {
            "id": str(user.id),
            "name": user.name,
            "email": user.email,
            "is_admin": user.is_admin,
            "timezone": user.timezone,
            "email_verified": user.email_verified,
            "created_at": user.created_at,
        },
        "devices": device_items,
        "plugins": plugin_items,
        "mcp_connections": mcp_items,
        "skills": {
            "personal": len(personal_skills),
            "shared": shared_count,
            "builtin": len(get_builtin_skill_library().skills),
        },
        "cron_jobs": int(cron_count or 0),
        "memory_entries": memory_entries,
        "spend_last_7_days": {
            "input_tokens": int(spend_row[0]),
            "output_tokens": int(spend_row[1]),
            "total_tokens": int(spend_row[2]),
            "requests": int(spend_row[3]),
        },
    }


# ---------------------------------------------------------------------------
# ovo_manage_soul
# ---------------------------------------------------------------------------


class OvoManageSoulTool(_SelfManageTool):
    def name(self) -> str:
        return "ovo_manage_soul"

    def schema(self) -> dict[str, Any]:
        return deepcopy(_OVO_MANAGE_SOUL_SCHEMA)

    def max_output_chars(self) -> int:
        return SELF_MANAGE_MAX_OUTPUT_CHARS

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            parsed = _SOUL_ARGS_ADAPTER.validate_python(args)
        except ValidationError:
            return _invalid_args("Soul arguments are invalid")

        try:
            async with AsyncSession(self._engine, expire_on_commit=False) as db:
                try:
                    user = await _personal_user(db, ctx)
                except _PermissionDeniedError as denied:
                    await _audit_write(
                        self._engine,
                        ctx,
                        action="soul.update",
                        target_type="soul",
                        target_id=None,
                        summary=f"Denied soul.update: {denied.reason}",
                        status="denied",
                    )
                    return _error(ErrorCode.SELF_MANAGE_PERMISSION_DENIED, denied.reason)

                if isinstance(parsed, _SoulReadArgs):
                    stored = await self._workspace_service.read_with_metadata(
                        db, user_id=user.id, path="SOUL.md"
                    )
                    return ToolResult(
                        content=_json({"exists": True, "content": stored.data.decode("utf-8")})
                    )

                content = parsed.content.strip()
                if not content:
                    return _invalid_args("SOUL content must not be empty")
                await self._workspace_service.write(
                    db, user_id=user.id, path="SOUL.md", data=content.encode("utf-8")
                )
            await _audit_write(
                self._engine,
                ctx,
                action="soul.update",
                target_type="soul",
                target_id=None,
                summary=f"Updated personal SOUL.md ({len(content)} characters)",
                status="ok",
            )
            return ToolResult(content=_json({"updated": True, "characters": len(content)}))
        except WorkspaceError as exc:
            if exc.code is ErrorCode.WORKSPACE_NOT_FOUND and isinstance(parsed, _SoulReadArgs):
                return ToolResult(content=_json({"exists": False, "content": ""}))
            return _service_error(exc)
        except OpenOctopusError as exc:
            await _audit_write(
                self._engine,
                ctx,
                action="soul.update",
                target_type="soul",
                target_id=None,
                summary=f"Failed soul.update: {exc.message}",
                status="failed",
            )
            return _service_error(exc)
        except Exception:
            return _error(ErrorCode.TOOL_DB_ERROR, "Self-management storage is unavailable")


# ---------------------------------------------------------------------------
# ovo_manage_skill
# ---------------------------------------------------------------------------


class OvoManageSkillTool(_SelfManageTool):
    def name(self) -> str:
        return "ovo_manage_skill"

    def schema(self) -> dict[str, Any]:
        return deepcopy(_OVO_MANAGE_SKILL_SCHEMA)

    def max_output_chars(self) -> int:
        return SELF_MANAGE_MAX_OUTPUT_CHARS

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            parsed = _SKILL_ARGS_ADAPTER.validate_python(args)
        except ValidationError:
            return _invalid_args("Skill arguments are invalid")

        audit_target = getattr(parsed, "name", None)
        try:
            async with AsyncSession(self._engine, expire_on_commit=False) as db:
                try:
                    user = await _personal_user(db, ctx)
                except _PermissionDeniedError as denied:
                    await _audit_write(
                        self._engine,
                        ctx,
                        action="skill.list",
                        target_type="skill",
                        target_id=None,
                        summary=f"Denied skill operation: {denied.reason}",
                        status="denied",
                    )
                    return _error(ErrorCode.SELF_MANAGE_PERMISSION_DENIED, denied.reason)

                if isinstance(parsed, _SkillListArgs):
                    skills = await _load_skills(
                        self._workspace_service, user_id=user.id, cache=get_skills_cache()
                    )
                    return ToolResult(
                        content=_json(
                            {
                                "skills": [
                                    {
                                        "name": skill.name,
                                        "description": skill.description,
                                        "group": skill.group or DEFAULT_SKILL_GROUP,
                                        "always_on": skill.always_on,
                                    }
                                    for skill in sorted(skills, key=lambda s: s.name.lower())
                                ]
                            }
                        )
                    )

                try:
                    name = _normalize_skill_name(parsed.name)
                except _PermissionDeniedError as denied:
                    return _error(ErrorCode.SELF_MANAGE_PERMISSION_DENIED, denied.reason)

                if isinstance(parsed, _SkillReadArgs):
                    stored = await self._workspace_service.read_with_metadata(
                        db, user_id=user.id, path=f"skills/{name}/SKILL.md"
                    )
                    skill = parse_skill_manifest(f"skills/{name}/SKILL.md", stored.data)
                    return ToolResult(
                        content=_json(
                            {
                                "name": skill.name,
                                "description": skill.description,
                                "group": skill.group,
                                "always_on": skill.always_on,
                                "content": stored.data.decode("utf-8"),
                            }
                        )
                    )

                if isinstance(parsed, _SkillUpsertArgs):
                    description = parsed.description.strip()
                    body = parsed.body.rstrip()
                    if not description:
                        return _invalid_args("Skill description must not be empty")
                    if not body:
                        return _invalid_args("Skill instructions body must not be empty")
                    group = parsed.group.strip() if parsed.group else None
                    data = _render_skill_md(
                        name=name,
                        description=description,
                        group=group or None,
                        always_on=parsed.always_on,
                        body=body,
                    )
                    await self._workspace_service.write(
                        db, user_id=user.id, path=f"skills/{name}/SKILL.md", data=data
                    )
                    await _audit_write(
                        self._engine,
                        ctx,
                        action="skill.upsert",
                        target_type="skill",
                        target_id=name,
                        summary=f"Upserted personal skill '{name}'",
                        status="ok",
                    )
                    return ToolResult(content=_json({"upserted": True, "name": name}))

                # Delete: high-risk, requires explicit confirmation.
                if not parsed.confirm:
                    await _audit_write(
                        self._engine,
                        ctx,
                        action="skill.delete",
                        target_type="skill",
                        target_id=name,
                        summary=f"Denied skill.delete '{name}': confirm=true required",
                        status="denied",
                    )
                    return _error(
                        ErrorCode.SELF_MANAGE_PERMISSION_DENIED,
                        "Deleting a skill requires confirm=true",
                    )
                await self._workspace_service.delete_folder(
                    db, user_id=user.id, path=f"skills/{name}"
                )
                await _audit_write(
                    self._engine,
                    ctx,
                    action="skill.delete",
                    target_type="skill",
                    target_id=name,
                    summary=f"Deleted personal skill '{name}'",
                    status="ok",
                )
                return ToolResult(content=_json({"deleted": True, "name": name}))
        except WorkspaceError as exc:
            return _service_error(exc)
        except OpenOctopusError as exc:
            await _audit_write(
                self._engine,
                ctx,
                action="skill.upsert",
                target_type="skill",
                target_id=audit_target,
                summary=f"Failed skill operation: {exc.message}",
                status="failed",
            )
            return _service_error(exc)
        except Exception:
            return _error(ErrorCode.TOOL_DB_ERROR, "Self-management storage is unavailable")


# ---------------------------------------------------------------------------
# ovo_manage_plugin
# ---------------------------------------------------------------------------


class OvoManagePluginTool(_SelfManageTool):
    def __init__(
        self,
        engine: AsyncEngine,
        workspace_service: WorkspaceService,
        *,
        connection_manager_provider: Callable[[], Any] | None = None,
    ) -> None:
        super().__init__(engine, workspace_service)
        self._connection_manager_provider = connection_manager_provider

    def name(self) -> str:
        return "ovo_manage_plugin"

    def schema(self) -> dict[str, Any]:
        return deepcopy(_OVO_MANAGE_PLUGIN_SCHEMA)

    def max_output_chars(self) -> int:
        return SELF_MANAGE_MAX_OUTPUT_CHARS

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            parsed = _PLUGIN_ARGS_ADAPTER.validate_python(args)
        except ValidationError:
            return _invalid_args("Plugin arguments are invalid")

        audit_target = getattr(parsed, "plugin_id", None)
        try:
            async with AsyncSession(self._engine, expire_on_commit=False) as db:
                try:
                    user = await _personal_user(db, ctx)
                except _PermissionDeniedError as denied:
                    await _audit_write(
                        self._engine,
                        ctx,
                        action="plugin.list",
                        target_type="plugin",
                        target_id=None,
                        summary=f"Denied plugin operation: {denied.reason}",
                        status="denied",
                    )
                    return _error(ErrorCode.SELF_MANAGE_PERMISSION_DENIED, denied.reason)

                if isinstance(parsed, _PluginCatalogArgs):
                    catalog = await plugin_store.catalog_items(db, user)
                    return ToolResult(
                        content=_json(
                            {
                                "plugins": [
                                    {
                                        "plugin_id": item.plugin_id,
                                        "display_name": item.display_name,
                                        "kind": item.kind,
                                        "auth_kind": item.auth_kind,
                                        "enabled": item.enabled,
                                        "status": item.status,
                                        "available": item.available,
                                    }
                                    for item in catalog
                                ]
                            }
                        )
                    )

                if isinstance(parsed, _PluginListArgs):
                    catalog = await plugin_store.catalog_items(db, user)
                    enabled = [
                        {
                            "plugin_id": item.plugin_id,
                            "display_name": item.display_name,
                            "status": item.status,
                        }
                        for item in catalog
                        if item.enabled
                    ]
                    connections = await mcp_store.visible_connections(db, user)
                    return ToolResult(
                        content=_json(
                            {
                                "enabled_plugins": enabled,
                                "mcp_connections": [
                                    {
                                        "name": row.name,
                                        "scope": mcp_store.connection_scope(row),
                                        "enabled": row.enabled,
                                    }
                                    for row in connections
                                ],
                            }
                        )
                    )

                if isinstance(parsed, _PluginEnableOAuthArgs):
                    return await self._enable_oauth(db, user, parsed.plugin_id, ctx)

                if isinstance(parsed, _PluginSetEnabledArgs):
                    return await self._set_enabled(db, user, parsed, ctx)

                return await self._delete(db, user, parsed, ctx)
        except WorkspaceError as exc:
            return _service_error(exc)
        except OpenOctopusError as exc:
            await _audit_write(
                self._engine,
                ctx,
                action="plugin.operation",
                target_type="plugin",
                target_id=audit_target,
                summary=f"Failed plugin operation: {exc.message}",
                status="failed",
            )
            return _service_error(exc)
        except Exception:
            return _error(ErrorCode.TOOL_DB_ERROR, "Self-management storage is unavailable")

    async def _enable_oauth(
        self,
        db: AsyncSession,
        user: User,
        plugin_id: str,
        ctx: ToolContext,
    ) -> ToolResult:
        result = await plugin_store.enable_plugin(
            db, user, plugin_id, PluginEnableRequest(enabled=True)
        )
        authorization_url: str | None = None
        note: str | None = None
        if result.requires_login and result.connection_ids:
            authorization_url = await self._start_oauth_login(
                db, user, result.connection_ids[0]
            )
            if authorization_url is None:
                note = (
                    "Login link is starting in the background; finish the OAuth sign-in "
                    f"on the Connections page: {resolve_public_base_url()}/connections"
                )
        await _audit_write(
            self._engine,
            ctx,
            action="plugin.enable",
            target_type="plugin",
            target_id=plugin_id,
            summary=(
                f"Started OAuth login for plugin '{plugin_id}'"
                if result.requires_login
                else f"Enabled plugin '{plugin_id}'"
            ),
            status="ok",
        )
        return ToolResult(
            content=_json(
                {
                    "plugin_id": plugin_id,
                    "status": result.status,
                    "requires_login": result.requires_login,
                    "authorization_url": authorization_url,
                    "note": note,
                }
            )
        )

    async def _start_oauth_login(
        self, db: AsyncSession, user: User, connection_id: UUID
    ) -> str | None:
        manager = (
            self._connection_manager_provider()
            if self._connection_manager_provider is not None
            else None
        )
        if manager is None:
            return None
        try:
            row = await mcp_store.get_connection(db, connection_id, user)
            browser_token = f"agent-self-manage:{user.id}"
            attempt_id = await manager.authorize(row, user, browser_token)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + _OAUTH_POLL_DEADLINE_SECONDS
            while loop.time() < deadline:
                view = await manager.authorization_view(attempt_id, user, browser_token)
                url = view.get("url")
                if isinstance(url, str) and url:
                    return url
                await asyncio.sleep(_OAUTH_POLL_INTERVAL_SECONDS)
        except Exception:
            return None
        return None

    async def _set_enabled(
        self,
        db: AsyncSession,
        user: User,
        parsed: _PluginSetEnabledArgs,
        ctx: ToolContext,
    ) -> ToolResult:
        if parsed.enabled:
            result = await plugin_store.enable_plugin(
                db, user, parsed.plugin_id, PluginEnableRequest(enabled=True)
            )
            status: str = result.status
            action = "plugin.enable"
        else:
            item = await plugin_store.patch_plugin(
                db, user, parsed.plugin_id, PluginPatchRequest(enabled=False)
            )
            status = item.status
            action = "plugin.disable"
        await _audit_write(
            self._engine,
            ctx,
            action=action,
            target_type="plugin",
            target_id=parsed.plugin_id,
            summary=f"Set plugin '{parsed.plugin_id}' to enabled={parsed.enabled}",
            status="ok",
        )
        return ToolResult(
            content=_json(
                {"plugin_id": parsed.plugin_id, "enabled": parsed.enabled, "status": status}
            )
        )

    async def _delete(
        self,
        db: AsyncSession,
        user: User,
        parsed: _PluginDeleteArgs,
        ctx: ToolContext,
    ) -> ToolResult:
        if not parsed.confirm:
            await _audit_write(
                self._engine,
                ctx,
                action="mcp.delete",
                target_type="plugin",
                target_id=parsed.plugin_id,
                summary=f"Denied plugin delete '{parsed.plugin_id}': confirm=true required",
                status="denied",
            )
            return _error(
                ErrorCode.SELF_MANAGE_PERMISSION_DENIED,
                "Deleting a plugin requires confirm=true",
            )
        spec = get_plugin_spec(parsed.plugin_id)
        if spec is None:
            return _error(ErrorCode.NOT_FOUND, "Unknown plugin")
        deleted_connections = await plugin_store.delete_plugin(db, user, parsed.plugin_id)
        action = "mcp.delete" if spec.kind == "remote_mcp" else "plugin.delete"
        await _audit_write(
            self._engine,
            ctx,
            action=action,
            target_type="plugin",
            target_id=parsed.plugin_id,
            summary=(
                f"Uninstalled plugin '{parsed.plugin_id}' "
                f"({len(deleted_connections)} connection(s) removed)"
            ),
            status="ok",
        )
        return ToolResult(content=_json({"deleted": True, "plugin_id": parsed.plugin_id}))


# ---------------------------------------------------------------------------
# ovo_manage_channel_binding
# ---------------------------------------------------------------------------


class OvoManageChannelBindingTool(_SelfManageTool):
    def name(self) -> str:
        return "ovo_manage_channel_binding"

    def schema(self) -> dict[str, Any]:
        return deepcopy(_OVO_MANAGE_CHANNEL_BINDING_SCHEMA)

    def max_output_chars(self) -> int:
        return SELF_MANAGE_MAX_OUTPUT_CHARS

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            parsed = _BINDING_ARGS_ADAPTER.validate_python(args)
        except ValidationError:
            return _invalid_args("Channel binding arguments are invalid")

        audit_target = (
            str(parsed.binding_id) if isinstance(parsed, _BindingUpdateArgs) else None
        )
        try:
            async with AsyncSession(self._engine, expire_on_commit=False) as db:
                try:
                    user = await _personal_user(db, ctx)
                except _PermissionDeniedError as denied:
                    await _audit_write(
                        self._engine,
                        ctx,
                        action="channel.list",
                        target_type="channel_binding",
                        target_id=None,
                        summary=f"Denied channel binding operation: {denied.reason}",
                        status="denied",
                    )
                    return _error(ErrorCode.SELF_MANAGE_PERMISSION_DENIED, denied.reason)

                if isinstance(parsed, _BindingListArgs):
                    views = await binding_store.list_bindings(
                        db, user_id=user.id, is_admin=user.is_admin
                    )
                    return ToolResult(
                        content=_json(
                            {
                                "bindings": [
                                    {
                                        "id": str(view.id),
                                        "platform": str(view.platform),
                                        "chat_id": view.chat_id,
                                        "display_name": view.display_name,
                                        "group_mode": str(view.group_mode),
                                        "group_reply_guidance": view.group_reply_guidance,
                                        "can_manage": view.can_manage,
                                        "member_count": len(view.members),
                                    }
                                    for view in views
                                ]
                            }
                        )
                    )

                # update_group_policy mirrors the REST ACL: manage permission is
                # admin-level under the current product contract.
                if not user.is_admin:
                    await _audit_write(
                        self._engine,
                        ctx,
                        action="channel.update",
                        target_type="channel_binding",
                        target_id=audit_target,
                        summary="Denied channel.update: manage permission required",
                        status="denied",
                    )
                    return _error(
                        ErrorCode.SELF_MANAGE_PERMISSION_DENIED,
                        "Updating a channel binding's group policy requires manage permission",
                    )
                if parsed.group_mode is None and parsed.group_reply_guidance is None:
                    return _invalid_args(
                        "Provide group_mode and/or group_reply_guidance to update"
                    )
                kwargs: dict[str, Any] = {}
                if parsed.group_mode is not None:
                    kwargs["group_mode"] = parsed.group_mode
                if parsed.group_reply_guidance is not None:
                    kwargs["group_reply_guidance"] = parsed.group_reply_guidance
                view = await binding_store.update_binding(
                    db, binding_id=parsed.binding_id, **kwargs
                )
                await _audit_write(
                    self._engine,
                    ctx,
                    action="channel.update",
                    target_type="channel_binding",
                    target_id=str(view.id),
                    summary=(
                        f"Updated group policy for binding {view.platform}:{view.chat_id} "
                        f"(group_mode={view.group_mode})"
                    ),
                    status="ok",
                )
                return ToolResult(
                    content=_json(
                        {
                            "updated": True,
                            "id": str(view.id),
                            "group_mode": str(view.group_mode),
                            "group_reply_guidance": view.group_reply_guidance,
                        }
                    )
                )
        except OpenOctopusError as exc:
            await _audit_write(
                self._engine,
                ctx,
                action="channel.update",
                target_type="channel_binding",
                target_id=audit_target,
                summary=f"Failed channel binding operation: {exc.message}",
                status="failed",
            )
            return _service_error(exc)
        except Exception:
            return _error(ErrorCode.TOOL_DB_ERROR, "Self-management storage is unavailable")


# ---------------------------------------------------------------------------
# ovo_admin_status
# ---------------------------------------------------------------------------


class OvoAdminStatusTool(_SelfManageTool):
    def __init__(
        self,
        engine: AsyncEngine,
        workspace_service: WorkspaceService,
        *,
        browser_admission_provider: Callable[[], Any] | None = None,
    ) -> None:
        super().__init__(engine, workspace_service)
        self._browser_admission_provider = browser_admission_provider

    def name(self) -> str:
        return "ovo_admin_status"

    def schema(self) -> dict[str, Any]:
        return deepcopy(_OVO_ADMIN_STATUS_SCHEMA)

    def max_output_chars(self) -> int:
        return SELF_MANAGE_MAX_OUTPUT_CHARS

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        del args
        try:
            async with AsyncSession(self._engine, expire_on_commit=False) as db:
                try:
                    await _admin_user(db, ctx)
                except _PermissionDeniedError as denied:
                    await _audit_write(
                        self._engine,
                        ctx,
                        action="admin.status.read",
                        target_type="system",
                        target_id=None,
                        summary=f"Denied ovo_admin_status: {denied.reason}",
                        status="denied",
                    )
                    return _error(ErrorCode.SELF_MANAGE_PERMISSION_DENIED, denied.reason)
                browser_active: int | None = None
                if self._browser_admission_provider is not None:
                    admission = self._browser_admission_provider()
                    if admission is not None:
                        browser_active = getattr(admission, "active_sessions", None)
                payload = await _build_admin_status(db, browser_active=browser_active)
            return ToolResult(content=_json(payload))
        except Exception:
            return _error(ErrorCode.TOOL_DB_ERROR, "Self-management storage is unavailable")


async def _build_admin_status(
    db: AsyncSession, *, browser_active: int | None
) -> dict[str, Any]:
    db_ok = True
    try:
        await db.execute(text("SELECT 1"))
    except Exception:
        db_ok = False

    config_view = await system_config.get_config_view(db)
    user_count = int(await db.scalar(select(func.count()).select_from(User)) or 0)

    binding_rows = (
        await db.execute(
            select(ChannelBinding.platform, func.count()).group_by(ChannelBinding.platform)
        )
    ).all()
    binding_counts = {str(platform): int(count) for platform, count in binding_rows}

    channels: dict[str, Any] = {}
    for platform, model in (
        ("discord", DiscordConfig),
        ("telegram", TelegramConfig),
        ("slack", SlackConfig),
        ("wecom", WeComConfig),
    ):
        configured = int(await db.scalar(select(func.count()).select_from(model)) or 0)
        channels[platform] = {
            "configured": configured > 0,
            "bindings": binding_counts.get(platform, 0),
        }
    wechat_personal = int(
        await db.scalar(select(func.count()).select_from(UserWeChatConnection)) or 0
    )

    return {
        "health": {"database": "ok" if db_ok else "error"},
        "browser_active_sessions": browser_active,
        "safety": {
            "browser_enabled": config_view.browser_enabled,
            "browser_configured": config_view.browser_configured,
            "prompt_injection_defender_enabled": config_view.prompt_injection_defender_enabled,
            "prompt_injection_defender_available": config_view.prompt_injection_defender_available,
            "web_search_enabled": config_view.web_search_enabled,
            "web_search_configured": config_view.web_search_configured,
            "spend_daily_usd_limit": config_view.spend_daily_usd_limit,
            "spend_daily_token_limit": config_view.spend_daily_token_limit,
            "spend_monthly_usd_limit": config_view.spend_monthly_usd_limit,
            "spend_monthly_token_limit": config_view.spend_monthly_token_limit,
            "quota_bytes": config_view.quota_bytes,
        },
        "user_count": user_count,
        "channels": channels,
        "wechat_personal_connections": wechat_personal,
    }


# ---------------------------------------------------------------------------
# ovo_admin_update_safety
# ---------------------------------------------------------------------------


class OvoAdminUpdateSafetyTool(_SelfManageTool):
    def name(self) -> str:
        return "ovo_admin_update_safety"

    def schema(self) -> dict[str, Any]:
        return deepcopy(_OVO_ADMIN_UPDATE_SAFETY_SCHEMA)

    def max_output_chars(self) -> int:
        return SELF_MANAGE_MAX_OUTPUT_CHARS

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            parsed = _SafetyArgs.model_validate(args)
        except ValidationError:
            return _invalid_args("Safety arguments are invalid")

        updates = parsed.provided_fields()
        try:
            async with AsyncSession(self._engine, expire_on_commit=False) as db:
                try:
                    await _admin_user(db, ctx)
                except _PermissionDeniedError as denied:
                    await _audit_write(
                        self._engine,
                        ctx,
                        action="admin.safety.update",
                        target_type="system_config",
                        target_id=None,
                        summary=f"Denied admin.safety.update: {denied.reason}",
                        status="denied",
                    )
                    return _error(ErrorCode.SELF_MANAGE_PERMISSION_DENIED, denied.reason)

                if not updates:
                    return _invalid_args("Provide at least one safety switch to update")
                if not parsed.confirm:
                    await _audit_write(
                        self._engine,
                        ctx,
                        action="admin.safety.update",
                        target_type="system_config",
                        target_id=None,
                        summary=(
                            f"Denied admin.safety.update ({', '.join(sorted(updates))}): "
                            "confirm=true required"
                        ),
                        status="denied",
                    )
                    return _error(
                        ErrorCode.SELF_MANAGE_PERMISSION_DENIED,
                        "Updating safety switches requires confirm=true",
                    )
                await system_config.patch_config(db, ConfigPatch(**updates))
            await _audit_write(
                self._engine,
                ctx,
                action="admin.safety.update",
                target_type="system_config",
                target_id=None,
                summary=f"Updated safety switches: {', '.join(sorted(updates))}",
                status="ok",
            )
            return ToolResult(content=_json({"updated": updates}))
        except OpenOctopusError as exc:
            await _audit_write(
                self._engine,
                ctx,
                action="admin.safety.update",
                target_type="system_config",
                target_id=None,
                summary=f"Failed admin.safety.update: {exc.message}",
                status="failed",
            )
            return _service_error(exc)
        except Exception:
            return _error(ErrorCode.TOOL_DB_ERROR, "Self-management storage is unavailable")


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


def build_self_manage_tools(
    engine: AsyncEngine,
    workspace_service: WorkspaceService,
    *,
    device_registry: Any = None,
    connection_manager_provider: Callable[[], Any] | None = None,
    browser_admission_provider: Callable[[], Any] | None = None,
) -> tuple[Tool, ...]:
    """Construct the seven `@ovo` self-management tools for the registry."""
    return (
        OvoStatusTool(engine, workspace_service, device_registry=device_registry),
        OvoManageSoulTool(engine, workspace_service),
        OvoManageSkillTool(engine, workspace_service),
        OvoManagePluginTool(
            engine,
            workspace_service,
            connection_manager_provider=connection_manager_provider,
        ),
        OvoManageChannelBindingTool(engine, workspace_service),
        OvoAdminStatusTool(
            engine,
            workspace_service,
            browser_admission_provider=browser_admission_provider,
        ),
        OvoAdminUpdateSafetyTool(engine, workspace_service),
    )


__all__ = [
    "SELF_MANAGE_TOOL_NAMES",
    "build_self_manage_tools",
]
