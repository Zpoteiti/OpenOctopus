"""Device sharing, workspace sharing, and org-join ``@ovo`` tools."""

from __future__ import annotations

import json
import uuid
from typing import Any

from langchain_core.tools import tool
from sqlalchemy import select

from ovo_server.agent.self_tools.common import SelfToolsContext
from ovo_server.models import User
from ovo_server.services.device_service import list_devices_for_invoker, share_device


def build_sharing_tools(ctx: SelfToolsContext) -> list[Any]:
    @tool(
        "ovo_share_device",
        description=(
            "Share a device owned by the current user with another OpenOctopus user "
            "(role: 'viewer' or 'editor'). Requires human approval (HITL)."
        ),
    )
    async def ovo_share_device(
        device: str, target_user_email: str, role: str = "viewer"
    ) -> str:
        if role not in ("viewer", "editor"):
            return json.dumps({"error": "invalid_role", "allowed": ["viewer", "editor"]})
        needle = (device or "").strip()
        email = (target_user_email or "").strip().lower()
        async with ctx.database.session() as db:
            target = (
                await db.execute(select(User).where(User.email == email))
            ).scalar_one_or_none()
            if target is None:
                return json.dumps({"error": "target_user_not_found"})

            pairs = await list_devices_for_invoker(db, user_id=ctx.user_id, team_id=ctx.team_id)
            owned = [
                dev
                for dev, effective_role in pairs
                if effective_role == "owner"
                and (str(dev.id) == needle or dev.name == needle)
            ]
            if not owned:
                return json.dumps({"error": "owned_device_not_found"})
            if len(owned) > 1:
                return json.dumps(
                    {
                        "error": "device_ambiguous",
                        "candidates": [{"id": str(d.id), "name": d.name} for d in owned],
                    }
                )
            chosen = owned[0]
            share = await share_device(
                db,
                device=chosen,
                grantee_type="user",
                grantee_id=target.id,
                role=role,
                granted_by=ctx.user_id,
            )
            await db.commit()
            return json.dumps(
                {
                    "shared": True,
                    "share_id": str(share.id),
                    "device_id": str(chosen.id),
                    "device_name": chosen.name,
                    "target_email": target.email,
                    "role": share.role,
                }
            )

    @tool(
        "ovo_share_workspace",
        description=(
            "Share a workspace owned by the current user with another OpenOctopus user "
            "(by email or UUID) or organization (by ID, slug, or name). "
            "role: 'viewer' or 'editor'. Requires human approval (HITL)."
        ),
    )
    async def ovo_share_workspace(
        workspace: str,
        target: str,
        grantee_type: str = "user",
        role: str = "viewer",
    ) -> str:
        from ovo_server.services import workspace_service
        from ovo_server.services.team_service import list_user_teams

        if role not in ("viewer", "editor"):
            return json.dumps({"error": "invalid_role", "allowed": ["viewer", "editor"]})
        if grantee_type not in ("user", "org"):
            return json.dumps({"error": "invalid_grantee_type", "allowed": ["user", "org"]})
        needle = (workspace or "").strip()
        target_raw = (target or "").strip()
        if not needle or not target_raw:
            return json.dumps({"error": "workspace_and_target_required"})

        async with ctx.database.session() as db:
            ws_pairs = await workspace_service.list_workspaces_for_user(db, user_id=ctx.user_id)
            owned = [
                ws
                for ws, eff_role in ws_pairs
                if eff_role == "owner" and (str(ws.id) == needle or ws.name == needle)
            ]
            if not owned:
                return json.dumps({"error": "owned_workspace_not_found"})
            if len(owned) > 1:
                return json.dumps(
                    {
                        "error": "workspace_ambiguous",
                        "candidates": [{"id": str(w.id), "name": w.name} for w in owned],
                    }
                )
            chosen = owned[0]

            target_id: uuid.UUID | None = None
            target_label = target_raw
            if grantee_type == "user":
                parsed_uuid: uuid.UUID | None = None
                try:
                    parsed_uuid = uuid.UUID(target_raw)
                except ValueError:
                    parsed_uuid = None
                if parsed_uuid is not None:
                    target_user = await db.get(User, parsed_uuid)
                else:
                    target_user = (
                        await db.execute(select(User).where(User.email == target_raw.lower()))
                    ).scalar_one_or_none()
                if target_user is None:
                    return json.dumps({"error": "target_user_not_found"})
                target_id = target_user.id
                target_label = target_user.email
            else:
                all_teams = await list_user_teams(db, user_id=ctx.user_id)
                orgs = [t for t in all_teams if not t.is_personal]
                matched_orgs = [
                    t
                    for t in orgs
                    if str(t.id) == target_raw
                    or t.slug == target_raw.lower()
                    or t.name == target_raw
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
                target_id = matched_orgs[0].id
                target_label = matched_orgs[0].name

            share = await workspace_service.share_workspace(
                db,
                workspace=chosen,
                grantee_type=grantee_type,
                grantee_id=target_id,
                role=role,
                granted_by=ctx.user_id,
            )
            await db.commit()
            return json.dumps(
                {
                    "shared": True,
                    "share_id": str(share.id),
                    "workspace_id": str(chosen.id),
                    "workspace_name": chosen.name,
                    "grantee_type": grantee_type,
                    "target": target_label,
                    "role": share.role,
                }
            )

    @tool(
        "ovo_join_org",
        description=(
            "Join an OpenOctopus organization using an invite code. "
            "Requires human approval (HITL)."
        ),
    )
    async def ovo_join_org(invite_code: str) -> str:
        from ovo_server.services.team_service import InvalidInviteError, redeem_invite

        code = (invite_code or "").strip()
        if not code:
            return json.dumps({"error": "invite_code_required"})
        async with ctx.database.session() as db:
            try:
                team = await redeem_invite(db, team_id_hint=None, code=code, user_id=ctx.user_id)
            except InvalidInviteError as exc:
                return json.dumps({"error": "invalid_invite", "message": str(exc)})
            await db.commit()
            return json.dumps(
                {
                    "joined": True,
                    "ctx.team_id": str(team.id),
                    "name": team.name,
                    "slug": team.slug,
                }
            )

    return [
        ovo_share_device,
        ovo_share_workspace,
        ovo_join_org,
    ]
