"""Core always-visible and secret-form ``@ovo`` self-management tools."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from langchain_core.tools import tool
from sqlalchemy import and_, or_, select

from ovo_server.agent.self_tools.common import (
    SELF_MGMT_TOOL_GROUPS,
    SelfToolsContext,
    list_builtin_skill_names,
)
from ovo_server.core.security import decrypt_secret, mask_secret
from ovo_server.models import (
    AutomationJob,
    ChannelConnection,
    McpServer,
    McpTier,
    ModelConnection,
    User,
)
from ovo_server.services.audit import record_audit
from ovo_server.services.device_service import list_devices_for_invoker
from ovo_server.services.timezone_utils import (
    format_message_timestamp_note,
    normalize_timezone,
)


def build_core_tools(ctx: SelfToolsContext) -> list[Any]:
    @tool(
        "ovo_load_tool_group",
        description=(
            "Unlock OpenOctopus self-management tools for a functional category on demand. "
            "group must be one of: models, mcp, sharing, skills, channels, "
            "browser, desktop, device_mcp."
        ),
    )
    async def ovo_load_tool_group(group: str) -> str:
        clean_group = (group or "").strip().lower()
        if clean_group not in SELF_MGMT_TOOL_GROUPS:
            return json.dumps(
                {"error": "invalid_group", "allowed": sorted(SELF_MGMT_TOOL_GROUPS)}
            )
        return json.dumps(
            {
                "loaded": True,
                "group": clean_group,
                "tools": list(SELF_MGMT_TOOL_GROUPS[clean_group]),
            }
        )

    @tool(
        "ovo_set_user_timezone",
        description=(
            "Save the current user's IANA timezone (for example Asia/Shanghai or "
            "America/New_York) so the assistant knows their local time and can "
            "convert schedules. Offset aliases like UTC+8 are also accepted. "
            "Non-destructive preference update — no human approval required."
        ),
    )
    async def ovo_set_user_timezone(timezone: str) -> str:
        raw = timezone.strip() if isinstance(timezone, str) else ""
        if not raw:
            return json.dumps({"error": "invalid_timezone", "message": "timezone is required"})
        try:
            normalized = normalize_timezone(raw)
        except ValueError as exc:
            return json.dumps({"error": "invalid_timezone", "message": str(exc)})
        if normalized is None:
            return json.dumps({"error": "invalid_timezone", "message": "timezone is required"})
        async with ctx.database.session() as db:
            user = await db.get(User, ctx.user_id)
            if user is None:
                return json.dumps({"error": "user_not_found", "message": "user not found"})
            user.timezone = normalized
            await record_audit(
                db,
                action="users.timezone.update",
                resource=f"users/{ctx.user_id}",
                user_id=ctx.user_id,
                team_id=ctx.team_id,
                detail={"timezone": normalized},
            )
            await db.commit()
        return json.dumps(
            {
                "ok": True,
                "timezone": normalized,
                "current_local_time": format_message_timestamp_note(
                    datetime.now(UTC), normalized
                ),
            }
        )

    @tool(
        "ovo_list_self_config",
        description=(
            "List non-secret OpenOctopus configuration for the current user/org. "
            "kind must be one of: channels, mcp, models, automations, devices, "
            "skills, workspaces, orgs, profile."
        ),
    )
    async def ovo_list_self_config(kind: str) -> str:
        normalized = (kind or "").strip().lower()
        if normalized == "skills":
            return json.dumps({"skills": list_builtin_skill_names()})
        async with ctx.database.session() as db:
            if normalized == "profile":
                user = await db.get(User, ctx.user_id)
                if user is None:
                    return json.dumps(
                        {"error": "user_not_found", "message": "user not found"}
                    )
                return json.dumps(
                    {
                        "id": str(user.id),
                        "display_name": user.display_name,
                        "timezone": user.timezone,
                        "default_permission_mode": user.default_permission_mode,
                        "enable_native_search": bool(user.enable_native_search),
                    }
                )
            if normalized == "channels":
                from ovo_server.services.team_service import list_user_teams

                user_teams = await list_user_teams(db, user_id=ctx.user_id)
                team_by_id = {t.id: t for t in user_teams}
                member_team_ids = set(team_by_id.keys()) | {ctx.team_id}
                rows = (
                    await db.execute(
                        select(ChannelConnection)
                        .where(ChannelConnection.team_id.in_(member_team_ids))
                        .order_by(ChannelConnection.created_at.desc())
                    )
                ).scalars().all()
                return json.dumps(
                    [
                        {
                            "id": str(r.id),
                            "team_id": str(r.team_id),
                            "org_name": (
                                team_by_id[r.team_id].name
                                if r.team_id in team_by_id
                                and not team_by_id[r.team_id].is_personal
                                else None
                            ),
                            "kind": r.kind,
                            "name": r.name,
                            "group_policy": r.group_policy,
                            "enabled": r.enabled,
                            "credentials_set": bool(r.credentials),
                        }
                        for r in rows
                    ]
                )
            if normalized == "mcp":
                from ovo_server.services.team_service import list_user_teams

                user_teams = await list_user_teams(db, user_id=ctx.user_id)
                team_by_id = {t.id: t for t in user_teams}
                member_team_ids = set(team_by_id.keys()) | {ctx.team_id}
                personal_team_ids = {t.id for t in user_teams if t.is_personal} | {ctx.team_id}
                servers = (
                    await db.execute(
                        select(McpServer)
                        .where(
                            or_(
                                and_(
                                    McpServer.tier == McpTier.SERVER.value,
                                    McpServer.team_id.in_(member_team_ids),
                                ),
                                and_(
                                    McpServer.tier == McpTier.PERSONAL_REMOTE.value,
                                    McpServer.team_id.in_(personal_team_ids),
                                    McpServer.user_id == ctx.user_id,
                                ),
                                and_(
                                    McpServer.tier == McpTier.DEVICE.value,
                                    McpServer.team_id.in_(member_team_ids),
                                ),
                            )
                        )
                        .order_by(McpServer.created_at.desc())
                    )
                ).scalars().all()
                return json.dumps(
                    [
                        {
                            "id": str(s.id),
                            "team_id": str(s.team_id),
                            "org_name": (
                                team_by_id[s.team_id].name
                                if s.team_id in team_by_id and not team_by_id[s.team_id].is_personal
                                else None
                            ),
                            "name": s.name,
                            "tier": s.tier,
                            "transport": s.transport,
                            "auth_mode": s.auth_mode,
                            "url": s.url,
                            "device_id": str(s.device_id) if s.device_id is not None else None,
                            "credentials_set": bool(s.credentials),
                            "enabled": s.enabled,
                        }
                        for s in servers
                    ]
                )
            if normalized == "automations":
                jobs = (
                    await db.execute(
                        select(AutomationJob).where(AutomationJob.team_id == ctx.team_id)
                    )
                ).scalars().all()
                return json.dumps(
                    [
                        {
                            "id": str(j.id),
                            "name": j.name,
                            "kind": j.kind,
                            "cron_expression": j.cron_expression,
                            "enabled": j.enabled,
                        }
                        for j in jobs
                    ]
                )
            if normalized == "devices":
                pairs = await list_devices_for_invoker(db, user_id=ctx.user_id, team_id=ctx.team_id)
                return json.dumps(
                    [
                        {
                            "id": str(dev.id),
                            "name": dev.name,
                            "role": role,
                            "allow_exec": dev.allow_exec,
                            "allow_file_write": dev.allow_file_write,
                        }
                        for dev, role in pairs
                    ]
                )
            if normalized == "workspaces":
                from ovo_server.services import workspace_service

                ws_pairs = await workspace_service.list_workspaces_for_user(db, user_id=ctx.user_id)
                return json.dumps(
                    [
                        {
                            "id": str(ws.id),
                            "name": ws.name,
                            "role": role,
                            "is_default": ws.is_default,
                            "org_id": str(ws.org_id) if ws.org_id is not None else None,
                        }
                        for ws, role in ws_pairs
                    ]
                )
            if normalized == "models":
                from ovo_server.services.team_service import list_user_teams

                user_teams = await list_user_teams(db, user_id=ctx.user_id)
                org_by_id = {t.id: t for t in user_teams if not t.is_personal}
                filters = [
                    and_(
                        ModelConnection.owner_type == "user",
                        ModelConnection.owner_id == ctx.user_id,
                    )
                ]
                if org_by_id:
                    filters.append(
                        and_(
                            ModelConnection.owner_type == "org",
                            ModelConnection.owner_id.in_(set(org_by_id.keys())),
                        )
                    )
                conns = (
                    await db.execute(
                        select(ModelConnection)
                        .where(or_(*filters))
                        .order_by(ModelConnection.created_at.desc())
                    )
                ).scalars().all()
                out_models: list[dict[str, Any]] = []
                for conn in conns:
                    key_masked = ""
                    if conn.api_key:
                        try:
                            key_masked = mask_secret(decrypt_secret(conn.api_key, ctx.settings))
                        except Exception:  # noqa: BLE001 — unparseable/rotated key
                            key_masked = "••••"
                    out_models.append(
                        {
                            "id": str(conn.id),
                            "scope": "org" if conn.owner_type == "org" else "personal",
                            "org_name": (
                                org_by_id[conn.owner_id].name
                                if conn.owner_type == "org" and conn.owner_id in org_by_id
                                else None
                            ),
                            "name": conn.name,
                            "provider": conn.provider,
                            "base_url": conn.base_url,
                            "default_model": conn.default_model,
                            "api_key_set": bool(conn.api_key),
                            "api_key_masked": key_masked,
                            "is_default": conn.is_default,
                            "enabled": conn.enabled,
                        }
                    )
                return json.dumps(out_models)
            if normalized == "orgs":
                from ovo_server.services.team_service import list_user_teams

                teams = await list_user_teams(db, user_id=ctx.user_id)
                return json.dumps(
                    [
                        {"id": str(t.id), "name": t.name, "slug": t.slug}
                        for t in teams
                        if not t.is_personal
                    ]
                )
        return json.dumps(
            {
                "error": "invalid_kind",
                "allowed": [
                    "channels",
                    "mcp",
                    "models",
                    "automations",
                    "devices",
                    "skills",
                    "workspaces",
                    "orgs",
                    "profile",
                ],
            }
        )

    @tool(
        "ovo_prepare_secret_form",
        description=(
            "Direct the user to enter API keys, bot tokens, signing secrets, or OAuth "
            "credentials in the secure OpenOctopus UI form instead of pasting secrets "
            "into chat. Never ask for or accept secret values in chat. Supports optional "
            "scope ('org' or 'personal') and org (UUID, slug, or name) to build a "
            "dynamic deep link with the right tab/kind/section preselected."
        ),
    )
    async def ovo_prepare_secret_form(
        target: str,
        fields: list[str] | None = None,
        scope: str = "",
        org: str = "",
    ) -> str:
        target_key = (target or "").strip().lower()
        clean_scope = (scope or "").strip().lower()
        clean_org = (org or "").strip()
        group_kinds = {"discord", "telegram", "slack", "wecom"}

        org_route = False
        route = "settings"
        tab = ""
        kind = ""
        section = ""
        resolved_org_id: str | None = None
        resolved_org_name: str | None = None

        if target_key in group_kinds:
            org_route = True
            tab = "channels"
            kind = target_key
        elif target_key == "wechat":
            section = "channels"
        elif target_key in ("channel", "channels"):
            if clean_scope == "org":
                org_route = True
                tab = "channels"
            else:
                section = "channels"
        elif target_key in ("model", "provider", "models"):
            if clean_scope == "org":
                org_route = True
                tab = "models"
            else:
                section = "models"
        elif target_key == "org_mcp":
            org_route = True
            tab = "mcp"
        elif target_key == "mcp":
            if clean_scope == "org":
                org_route = True
                tab = "mcp"
            else:
                route = "mcp"
        elif target_key in ("org", "organization", "organizations"):
            org_route = True
            tab = "channels"
        else:
            section = "preferences"

        if org_route and clean_org:
            async with ctx.database.session() as db:
                matched_org, _error, _orgs = await ctx.match_org(
                    db, clean_org, allow_current=False
                )
            if matched_org is not None:
                resolved_org_id = str(matched_org.id)
                resolved_org_name = matched_org.name

        if org_route:
            org_params: list[tuple[str, str]] = []
            if resolved_org_id:
                org_params.append(("org", resolved_org_id))
            if tab:
                org_params.append(("tab", tab))
            if kind:
                org_params.append(("kind", kind))
            url = ctx.deep_link("organizations", org_params)
        elif route == "mcp":
            url = ctx.deep_link("mcp", [])
        else:
            section_params: list[tuple[str, str]] = []
            if section:
                section_params.append(("section", section))
            url = ctx.deep_link("settings", section_params)

        payload: dict[str, Any] = {
            "action": "open_secret_form",
            "target": target,
            "required_fields": list(fields or []),
            "settings_url": url,
            "ui_url": url,
            "message": (
                "For security, please do NOT paste API keys, bot tokens, or signing "
                "secrets into this chat. Enter them directly in the OpenOctopus UI form."
            ),
        }
        if resolved_org_id is not None:
            payload["org_id"] = resolved_org_id
            payload["org_name"] = resolved_org_name
        return json.dumps(payload)

    return [
        ovo_list_self_config,
        ovo_set_user_timezone,
        ovo_load_tool_group,
        ovo_prepare_secret_form,
    ]
