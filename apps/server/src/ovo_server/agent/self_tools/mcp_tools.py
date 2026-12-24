"""MCP server configuration and lifecycle ``@ovo`` self-management tools."""

from __future__ import annotations

import json
import uuid
from typing import Any

from langchain_core.tools import tool
from sqlalchemy import and_, or_, select

from ovo_server.agent.self_tools.common import SelfToolsContext
from ovo_server.core.security import encrypt_secret
from ovo_server.models import McpServer, McpTier, McpTransport, TeamRole
from ovo_server.services.audit import record_audit
from ovo_server.services.device_service import list_devices_for_invoker


def build_mcp_tools(ctx: SelfToolsContext) -> list[Any]:
    @tool(
        "ovo_configure_mcp",
        description=(
            "Register a new MCP server. scope must be 'personal' (personal remote HTTP/SSE), "
            "'device' (bound to a paired device), or 'org' (org-shared HTTP/SSE; requires "
            "admin/owner role). NEVER pass API keys or bearer tokens — for auth_mode='bearer', "
            "this creates the shell and returns the secure UI URL. For auth_mode='oauth', it "
            "returns the browser authorization_url. Requires human approval (HITL)."
        ),
    )
    async def ovo_configure_mcp(
        name: str,
        scope: str = "personal",
        url: str = "",
        transport: str = "http",
        auth_mode: str = "none",
        device: str = "",
        org: str = "",
    ) -> str:
        from ovo_server.services.mcp_oauth import McpOAuthError, start_oauth_flow
        from ovo_server.services.ssrf import SsrfRefusedError, validate_mcp_url
        from ovo_server.services.team_service import (
            list_user_teams,
            require_membership,
        )

        clean_name = (name or "").strip()
        if not clean_name:
            return json.dumps({"error": "name_required"})
        if len(clean_name) > 128:
            return json.dumps({"error": "name_too_long"})

        clean_scope = (scope or "").strip().lower()
        if clean_scope not in ("personal", "device", "org"):
            return json.dumps(
                {"error": "invalid_scope", "allowed": ["personal", "device", "org"]}
            )

        clean_transport = (transport or "").strip().lower()
        clean_auth = (auth_mode or "none").strip().lower()
        clean_url = (url or "").strip()
        base = ctx.settings.public_base_url.rstrip("/")

        if clean_scope in ("personal", "org"):
            if clean_transport == "stdio":
                return json.dumps({"error": "stdio_transport_forbidden"})
            if clean_transport not in (McpTransport.HTTP.value, McpTransport.SSE.value):
                return json.dumps(
                    {"error": "invalid_transport", "allowed": ["http", "sse"]}
                )
            if clean_auth not in ("none", "oauth", "bearer"):
                return json.dumps(
                    {"error": "invalid_auth_mode", "allowed": ["none", "oauth", "bearer"]}
                )
            if not clean_url:
                return json.dumps({"error": "url_required"})
            try:
                validate_mcp_url(clean_url, allow_private=ctx.settings.mcp_allow_private_urls)
            except SsrfRefusedError as exc:
                return json.dumps({"error": "ssrf_refused", "reason": exc.reason})

        created_id: uuid.UUID
        target_team_id: uuid.UUID
        target_org_name: str | None = None
        bound_device_id: uuid.UUID | None = None
        bound_device_name: str | None = None
        tier_value: str
        stored_transport: str
        stored_auth: str

        async with ctx.database.session() as db:
            user_teams = await list_user_teams(db, user_id=ctx.user_id)
            if clean_scope == "personal":
                personal_team = next((t for t in user_teams if t.is_personal), None)
                target_team_id = personal_team.id if personal_team is not None else ctx.team_id
                tier_value = McpTier.PERSONAL_REMOTE.value
                stored_transport = clean_transport
                stored_auth = clean_auth
                owner_user_id: uuid.UUID | None = ctx.user_id
                url_value: str | None = clean_url
            elif clean_scope == "device":
                needle = (device or "").strip()
                if not needle:
                    return json.dumps({"error": "device_required"})
                pairs = await list_devices_for_invoker(db, user_id=ctx.user_id, team_id=ctx.team_id)
                matches = [
                    (dev, role)
                    for dev, role in pairs
                    if str(dev.id) == needle or dev.name == needle
                ]
                if not matches:
                    return json.dumps({"error": "device_not_found"})
                if len(matches) > 1:
                    return json.dumps(
                        {
                            "error": "device_ambiguous",
                            "candidates": [{"id": str(d.id), "name": d.name} for d, _ in matches],
                        }
                    )
                chosen_dev, eff_role = matches[0]
                is_allowed = eff_role == "owner"
                if not is_allowed:
                    try:
                        await require_membership(
                            db,
                            team_id=chosen_dev.team_id,
                            user_id=ctx.user_id,
                            minimum_role=TeamRole.ADMIN,
                        )
                        is_allowed = True
                    except Exception:  # noqa: BLE001 — mapped to denied
                        is_allowed = False
                if not is_allowed:
                    return json.dumps({"error": "device_permission_denied"})
                target_team_id = chosen_dev.team_id
                bound_device_id = chosen_dev.id
                bound_device_name = chosen_dev.name
                tier_value = McpTier.DEVICE.value
                stored_transport = McpTransport.DEVICE.value
                stored_auth = "static"
                owner_user_id = None
                url_value = None
            else:
                org_needle = (org or "").strip()
                if not org_needle:
                    return json.dumps({"error": "org_required"})
                orgs = [t for t in user_teams if not t.is_personal]
                matched_orgs = [
                    t
                    for t in orgs
                    if str(t.id) == org_needle
                    or t.slug.lower() == org_needle.lower()
                    or t.name.casefold() == org_needle.casefold()
                ]
                if not matched_orgs:
                    return json.dumps({"error": "target_org_not_found"})
                if len(matched_orgs) > 1:
                    return json.dumps(
                        {
                            "error": "org_ambiguous",
                            "candidates": [{"id": str(t.id), "name": t.name} for t in matched_orgs],
                        }
                    )
                target_org = matched_orgs[0]
                try:
                    await require_membership(
                        db,
                        team_id=target_org.id,
                        user_id=ctx.user_id,
                        minimum_role=TeamRole.ADMIN,
                    )
                except Exception:  # noqa: BLE001 — non-admin denied
                    return json.dumps({"error": "admin_role_required"})
                target_team_id = target_org.id
                target_org_name = target_org.name
                tier_value = McpTier.SERVER.value
                stored_transport = clean_transport
                stored_auth = clean_auth
                owner_user_id = None
                url_value = clean_url

            existing = (
                await db.execute(
                    select(McpServer.id).where(
                        McpServer.team_id == target_team_id,
                        McpServer.name == clean_name,
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                return json.dumps({"error": "mcp_server_name_exists"})

            raw_bearer = (
                ((ctx.ephemeral_secrets or {}).get("bearer_token") or "").strip() or None
                if clean_scope in ("personal", "org") and clean_auth == "bearer"
                else None
            )
            credentials_blob = (
                encrypt_secret(
                    json.dumps({"headers": {"Authorization": f"Bearer {raw_bearer}"}}),
                    ctx.settings,
                )
                if raw_bearer
                else None
            )

            server = McpServer(
                team_id=target_team_id,
                user_id=owner_user_id,
                tier=tier_value,
                name=clean_name,
                transport=stored_transport,
                url=url_value,
                device_id=bound_device_id,
                credentials=credentials_blob,
                auth_mode=stored_auth,
                created_by=ctx.user_id,
            )
            db.add(server)
            await db.flush()
            await record_audit(
                db,
                action="mcp.servers.create",
                resource=f"mcp_servers/{server.id}",
                user_id=ctx.user_id,
                team_id=target_team_id,
                detail={
                    "tier": server.tier,
                    "name": server.name,
                    "transport": server.transport,
                    "via": "agent_self_mgmt",
                },
            )
            await db.commit()
            created_id = server.id

        if clean_scope == "org":
            ui_url = ctx.deep_link(
                "organizations", [("org", str(target_team_id)), ("tab", "mcp")]
            )
        else:
            ui_url = ctx.deep_link("mcp", [])
        payload_out: dict[str, Any] = {
            "configured": True,
            "id": str(created_id),
            "ctx.team_id": str(target_team_id),
            "name": clean_name,
            "scope": clean_scope,
            "tier": tier_value,
            "transport": stored_transport,
            "auth_mode": stored_auth,
            "enabled": True,
            "settings_url": ui_url,
            "ui_url": ui_url,
        }
        if target_org_name is not None:
            payload_out["org_name"] = target_org_name
        if bound_device_id is not None:
            payload_out["device_id"] = str(bound_device_id)
            payload_out["device_name"] = bound_device_name
        if clean_scope in ("personal", "org"):
            payload_out["url"] = clean_url
            if clean_auth == "oauth":
                # External OAuth discovery / DCR MUST run outside any DB session.
                try:
                    oauth_res = await start_oauth_flow(
                        ctx.database,
                        ctx.settings,
                        server_id=created_id,
                        user_id=ctx.user_id,
                        server_url=clean_url,
                        redirect_uri=f"{base}/api/v2/mcp/oauth/callback",
                    )
                    payload_out["authorization_url"] = oauth_res["authorization_url"]
                    payload_out["next_step"] = "open_authorization_url_in_browser"
                except (SsrfRefusedError, McpOAuthError) as exc:
                    payload_out["oauth_start_error"] = str(exc)
                    payload_out["next_step"] = "authorize_in_ui"
            elif clean_auth == "bearer":
                payload_out["credentials_set"] = bool(raw_bearer)
                if not raw_bearer:
                    payload_out["next_step"] = "enter_bearer_token_in_ui"
                    payload_out["message"] = (
                        "For security, never paste bearer tokens into chat. "
                        "Enter the token in the HITL approval dialog or open the UI link."
                    )
        return json.dumps(payload_out)

    @tool(
        "ovo_manage_mcp",
        description=(
            "Enable, disable, or delete an accessible MCP server by ID or name. "
            "action must be one of: enable, disable, delete. "
            "Org-shared and device MCPs require org admin/owner role. "
            "Requires human approval (HITL)."
        ),
    )
    async def ovo_manage_mcp(server: str, action: str) -> str:
        from ovo_server.services.team_service import list_user_teams, require_membership

        needle = (server or "").strip()
        op = (action or "").strip().lower()
        if not needle:
            return json.dumps({"error": "server_required"})
        if op not in ("enable", "disable", "delete"):
            return json.dumps(
                {"error": "invalid_action", "allowed": ["enable", "disable", "delete"]}
            )

        async with ctx.database.session() as db:
            user_teams = await list_user_teams(db, user_id=ctx.user_id)
            member_team_ids = {t.id for t in user_teams} | {ctx.team_id}
            personal_team_ids = {t.id for t in user_teams if t.is_personal} | {ctx.team_id}
            rows = (
                await db.execute(
                    select(McpServer).where(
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
                )
            ).scalars().all()
            matches = [r for r in rows if str(r.id) == needle or r.name == needle]
            if not matches:
                return json.dumps({"error": "mcp_server_not_found"})
            if len(matches) > 1:
                return json.dumps(
                    {
                        "error": "mcp_server_ambiguous",
                        "candidates": [
                            {"id": str(r.id), "name": r.name, "tier": r.tier} for r in matches
                        ],
                    }
                )
            target = matches[0]
            if target.tier == McpTier.PERSONAL_REMOTE.value:
                if target.user_id != ctx.user_id:
                    return json.dumps({"error": "permission_denied"})
            else:
                try:
                    await require_membership(
                        db,
                        team_id=target.team_id,
                        user_id=ctx.user_id,
                        minimum_role=TeamRole.ADMIN,
                    )
                except Exception:  # noqa: BLE001 — non-admin denied
                    return json.dumps({"error": "admin_role_required"})

            server_id_str = str(target.id)
            server_name = target.name
            if op == "enable":
                target.enabled = True
                audit_action = "mcp.servers.update"
                detail: dict[str, Any] = {"changed": {"enabled": True}, "via": "agent_self_mgmt"}
            elif op == "disable":
                target.enabled = False
                audit_action = "mcp.servers.update"
                detail = {"changed": {"enabled": False}, "via": "agent_self_mgmt"}
            else:
                audit_action = "mcp.servers.delete"
                detail = {"name": target.name, "via": "agent_self_mgmt"}
                await db.delete(target)

            await record_audit(
                db,
                action=audit_action,
                resource=f"mcp_servers/{server_id_str}",
                user_id=ctx.user_id,
                team_id=target.team_id,
                detail=detail,
            )
            await db.commit()
            return json.dumps(
                {
                    "ok": True,
                    "action": op,
                    "id": server_id_str,
                    "name": server_name,
                    "enabled": None if op == "delete" else (op == "enable"),
                }
            )

    return [
        ovo_configure_mcp,
        ovo_manage_mcp,
    ]
