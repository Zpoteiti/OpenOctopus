"""Discovery endpoint for `@capability` autocomplete in Chat."""

from __future__ import annotations

from typing import Literal, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.auth.dependencies import get_current_user
from openctopus_server.channels.types import SessionScope
from openctopus_server.chat.prompt import _load_shared_skills, _load_skills
from openctopus_server.chat.skills import personal_skill_id, shared_skill_id
from openctopus_server.config import get_settings
from openctopus_server.db.models import McpConnection, Session, User
from openctopus_server.db.session import get_db
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import ConfigError
from openctopus_server.services import acl
from openctopus_server.services import mcp_connections as store
from openctopus_server.services import plugins as plugin_store
from openctopus_server.services.sessions import (
    can_view_session,
    get_session_allow_personal_resources,
)
from openctopus_server.services.system_config import (
    load_browser_enabled,
    load_cloud_sandbox_enabled,
)
from openctopus_server.workspace.builtin_skills import get_builtin_skill_library
from openctopus_server.workspace.skills import (
    DEFAULT_SKILL_GROUP,
    SkillInfo,
    assign_skill_groups,
    get_skills_cache,
)

router = APIRouter(prefix="/api/capabilities", tags=["Capabilities"])


type CapabilityKind = Literal["mcp", "skill", "skill_group", "browser", "plugin", "self"]


class CapabilityItem(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    kind: CapabilityKind
    handle: str
    title: str
    description: str
    source: str
    tool_count: int | None = None


def _count_catalog_tools(catalog: dict[str, object] | None) -> int | None:
    if not isinstance(catalog, dict):
        return None
    total = 0
    for surface in ("tools", "resources", "resource_templates", "prompts"):
        items = catalog.get(surface)
        if isinstance(items, list):
            total += len(items)
    return total


@router.get("", response_model=list[CapabilityItem])
async def list_capabilities(
    request: Request,
    session_id: UUID | None = Query(default=None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[CapabilityItem]:
    session_scope: SessionScope = "personal"
    channel_binding_id: UUID | None = None
    allow_personal = True

    if session_id is not None:
        session = await db.get(Session, session_id)
        if session is None or not await can_view_session(db, session=session, user=user):
            raise ConfigError(ErrorCode.NOT_FOUND, "Session not found")
        session_scope = cast(SessionScope, session.scope)
        channel_binding_id = (
            session.channel_binding_id if session_scope == "channel" else None
        )
        allow_personal = await get_session_allow_personal_resources(
            db,
            session_id=session.id,
            user_id=user.id,
            session_scope=session_scope,
        )

    items: dict[tuple[CapabilityKind, str], CapabilityItem] = {}
    conditional_skills: list[SkillInfo] = []

    # 1. Enabled MCP connections visible to this user
    connections: list[McpConnection] = await store.visible_connections(db, user)
    for row in connections:
        if not row.enabled:
            continue
        scope = store.connection_scope(row)
        if scope == "personal_server" and not allow_personal:
            continue
        if scope == "org_server":
            auth = store.auth_config(row)
            if auth.ownership == "personal" and not allow_personal:
                continue
            if auth.ownership == "shared" and not await acl.can_use_shared_mcp_connection(
                db,
                connection_id=row.id,
                user_id=user.id,
                is_admin=user.is_admin,
                current_channel_binding_id=channel_binding_id,
                channel_only=not allow_personal,
            ):
                continue
        grant = await store.get_grant(db, row, user.id)
        tool_count = _count_catalog_tools(grant.catalog if grant else None)
        handle = row.name.lower()
        key: tuple[CapabilityKind, str] = ("mcp", handle)
        if key not in items or scope == "org_server":
            cfg = store.runtime_config(row)
            target_desc = (
                "stdio"
                if cfg.transport == "stdio"
                else getattr(cfg, "url", cfg.transport)
            )
            items[key] = CapabilityItem(
                kind="mcp",
                handle=handle,
                title=row.name,
                description=f"MCP ({scope}): {target_desc}",
                source=scope,
                tool_count=tool_count,
            )

    # 1b. Isolated cloud browser sidecar capability
    if (
        get_settings().browser_cdp_url
        and await load_browser_enabled(db)
        and await plugin_store.user_plugin_enabled(db, "browser", user.id)
    ):
        items[("browser", "browser")] = CapabilityItem(
            kind="browser",
            handle="browser",
            title="Cloud Browser",
            description=(
                "Cloud Chromium browser (@browser) for JavaScript-heavy pages, clicks, "
                "screenshots, and console/network inspection."
            ),
            source="server",
            tool_count=18,
        )

    # 1b2. Zero-host cloud Python sandbox capability
    if await load_cloud_sandbox_enabled(db):
        items[("plugin", "sandbox")] = CapabilityItem(
            kind="plugin",
            handle="sandbox",
            title="Cloud Sandbox",
            description=(
                "Zero-host Python sandbox (@sandbox): run data processing in the cloud "
                "with no host environment, files, subprocesses, or sockets visible."
            ),
            source="builtin",
            tool_count=1,
        )

    # 1a. Built-in @ovo self-management capability (always available)
    items[("self", "ovo")] = CapabilityItem(
        kind="self",
        handle="ovo",
        title="OvO Self-Management",
        description=(
            "Manage your own OpenOctopus (@ovo): account status, SOUL persona, personal "
            "skills, plugins and OAuth logins, channel group policy, and admin safety "
            "switches."
        ),
        source="builtin",
        tool_count=7,
    )

    # 1c. Native search plugins (Exa / You.com) enabled with an available key
    for native_plugin_id, handle, title, description in (
        ("exa", "exa", "Exa AI Search", "Neural web research via the Exa API (@exa)."),
        (
            "youdotcom",
            "yousearch",
            "You.com Search",
            "Web search and page reads via the You.com API (@yousearch).",
        ),
    ):
        if not await plugin_store.user_plugin_enabled(db, native_plugin_id, user.id):
            continue
        api_key = await plugin_store.user_plugin_secret(db, native_plugin_id, user.id)
        if not api_key:
            continue
        items.setdefault(
            ("plugin", handle),
            CapabilityItem(
                kind="plugin",
                handle=handle,
                title=title,
                description=description,
                source="plugin",
            ),
        )

    # 2. Built-in skills
    library = get_builtin_skill_library()
    for skill in library.skills:
        conditional_skills.append(skill)
        handle = skill.name.lower()
        items.setdefault(
            ("skill", handle),
            CapabilityItem(
                kind="skill",
                handle=handle,
                title=skill.name,
                description=skill.description,
                source="builtin",
            ),
        )

    # 3. Personal & shared workspace skills when WorkspaceService is available
    chat_runtime = getattr(request.app.state, "chat_runtime", None)
    workspace_service = getattr(chat_runtime, "workspace_service", None)
    skills_cache = getattr(chat_runtime, "skills_cache", None) or get_skills_cache()
    if workspace_service is not None:
        if session_scope != "channel":
            for skill in await _load_skills(
                workspace_service, user_id=user.id, cache=skills_cache
            ):
                if not skill.always_on:
                    conditional_skills.append(skill)
                handle = skill.name.lower()
                items.setdefault(
                    ("skill", handle),
                    CapabilityItem(
                        kind="skill",
                        handle=handle,
                        title=skill.name,
                        description=skill.description,
                        source=f"personal:{personal_skill_id(skill.name)}",
                    ),
                )
        read_shared = getattr(workspace_service, "read_shared_for_prompt", None)
        if callable(read_shared):
            workspace_pairs = await acl.list_accessible_workspaces(
                db,
                user_id=user.id,
                current_channel_binding_id=channel_binding_id,
                channel_only=not allow_personal,
            )
            workspace_pairs.sort(key=lambda pair: (pair[0].name, pair[0].suffix, pair[0].id))
            for workspace, _ in workspace_pairs:
                ws_ref = f"{workspace.name}@{workspace.suffix}"
                for skill in await _load_shared_skills(
                    workspace_service,
                    workspace_id=workspace.id,
                    workspace_ref=ws_ref,
                    cache=skills_cache,
                ):
                    if not skill.always_on:
                        conditional_skills.append(skill)
                    handle = skill.name.lower()
                    items.setdefault(
                        ("skill", handle),
                        CapabilityItem(
                            kind="skill",
                            handle=handle,
                            title=skill.name,
                            description=skill.description,
                            source=f"shared:{shared_skill_id(workspace.id, skill.name)}",
                        ),
                    )

    # 4. Skill groups for `@group` preloading and bounded group discovery
    grouped_skills: dict[str, list[SkillInfo]] = {}
    for skill in assign_skill_groups(conditional_skills):
        grouped_skills.setdefault(skill.group or DEFAULT_SKILL_GROUP, []).append(skill)
    for group_name, members in sorted(grouped_skills.items()):
        sorted_members = sorted(members, key=lambda skill: skill.name.lower())
        preview = ", ".join(skill.name for skill in sorted_members[:6])
        if len(sorted_members) > 6:
            preview += ", ..."
        handle = group_name.lower()
        items.setdefault(
            ("skill_group", handle),
            CapabilityItem(
                kind="skill_group",
                handle=handle,
                title=group_name,
                description=f"{len(sorted_members)} skills: {preview}",
                source="skill_group",
            ),
        )

    return [items[k] for k in sorted(items)]
