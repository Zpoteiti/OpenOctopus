"""Model provider connection ``@ovo`` self-management tool."""

from __future__ import annotations

import json
import uuid
from decimal import Decimal
from typing import Any

from langchain_core.tools import tool
from sqlalchemy import select

from ovo_server.agent.self_tools.common import ALLOWED_REASONING_EFFORTS, SelfToolsContext
from ovo_server.core.security import encrypt_secret, mask_secret
from ovo_server.models import ModelConnection, TeamRole
from ovo_server.services.audit import record_audit


def build_model_tools(ctx: SelfToolsContext) -> list[Any]:
    @tool(
        "ovo_configure_model",
        description=(
            "Create a personal or org model provider connection. NEVER accept API keys "
            "in chat or tool arguments — the HITL approval dialog prompts the user "
            "securely for api_key (optional for openai_compatible local endpoints). "
            "scope='org' requires org admin/owner role. Always requires human approval (HITL)."
        ),
    )
    async def ovo_configure_model(
        provider: str,
        scope: str = "personal",
        org: str = "",
        name: str = "",
        base_url: str = "",
        default_model: str = "",
        context_window: int | None = None,
        reasoning_effort_levels: list[str] | None = None,
        cost_input_per_1m: float | None = None,
        cost_output_per_1m: float | None = None,
        cost_cache_read_per_1m: float | None = None,
        cost_cache_write_per_1m: float | None = None,
        is_default: bool = False,
    ) -> str:
        from ovo_server.services.team_service import list_user_teams, require_membership

        clean_provider = (provider or "").strip().lower()
        if not clean_provider:
            return json.dumps({"error": "provider_required"})
        if clean_provider == "custom":
            clean_provider = "openai_compatible"

        clean_scope = (scope or "personal").strip().lower()
        if clean_scope not in ("personal", "org"):
            return json.dumps({"error": "invalid_scope", "allowed": ["personal", "org"]})

        clean_name = (name or "").strip()
        clean_base_url = (base_url or "").strip()
        clean_default_model = (default_model or "").strip()
        if clean_scope == "org":
            ui_url = ctx.deep_link("organizations", [("tab", "models")])
        else:
            ui_url = ctx.deep_link("ctx.settings", [("section", "models")])

        raw_api_key = ((ctx.ephemeral_secrets or {}).get("api_key") or "").strip() or None
        if clean_provider == "openai_compatible":
            if not clean_base_url:
                return json.dumps({"error": "base_url_required"})
            if not clean_default_model:
                return json.dumps({"error": "default_model_required"})
        elif not raw_api_key:
            return json.dumps(
                {
                    "error": "api_key_required",
                    "message": (
                        "Enter the API key in the HITL approval dialog or configure it in Settings."
                    ),
                    "settings_url": ui_url,
                }
            )

        norm_efforts: list[str] | None = None
        supports_reasoning: bool | None = None
        if reasoning_effort_levels is not None:
            wanted = {str(item).strip().lower() for item in reasoning_effort_levels}
            norm_efforts = [lvl for lvl in ALLOWED_REASONING_EFFORTS if lvl in wanted]
            supports_reasoning = bool(norm_efforts)

        def _dec(val: float | None) -> Decimal | None:
            return Decimal(str(val)) if val is not None else None

        target_org_id: uuid.UUID | None = None
        async with ctx.database.session() as db:
            target_org_name: str | None = None
            if clean_scope == "org":
                org_needle = (org or "").strip()
                if not org_needle:
                    return json.dumps({"error": "org_required"})
                all_teams = await list_user_teams(db, user_id=ctx.user_id)
                orgs = [t for t in all_teams if not t.is_personal]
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
                owner_type = "org"
                owner_id = target_org.id
                audit_team_id = target_org.id
                target_org_name = target_org.name
                target_org_id = target_org.id
            else:
                owner_type = "user"
                owner_id = ctx.user_id
                audit_team_id = ctx.team_id

            if is_default:
                existing_defaults = (
                    await db.execute(
                        select(ModelConnection).where(
                            ModelConnection.owner_type == owner_type,
                            ModelConnection.owner_id == owner_id,
                            ModelConnection.is_default.is_(True),
                        )
                    )
                ).scalars().all()
                for row in existing_defaults:
                    row.is_default = False

            conn = ModelConnection(
                owner_type=owner_type,
                owner_id=owner_id,
                name=clean_name or clean_provider,
                provider=clean_provider,
                api_key=encrypt_secret(raw_api_key, ctx.settings) if raw_api_key else None,
                base_url=clean_base_url or None,
                default_model=clean_default_model or None,
                is_default=is_default,
                created_by=ctx.user_id,
                context_window=context_window,
                supports_reasoning=supports_reasoning,
                reasoning_effort_levels=norm_efforts,
                cost_input_per_1m=_dec(cost_input_per_1m),
                cost_output_per_1m=_dec(cost_output_per_1m),
                cost_cache_read_per_1m=_dec(cost_cache_read_per_1m),
                cost_cache_write_per_1m=_dec(cost_cache_write_per_1m),
            )
            db.add(conn)
            await db.flush()
            await record_audit(
                db,
                action="model_connections.create",
                resource=f"model_connections/{conn.id}",
                user_id=ctx.user_id,
                team_id=audit_team_id,
                detail={
                    "scope": clean_scope,
                    "provider": clean_provider,
                    "name": conn.name,
                    "via": "agent_self_mgmt",
                },
            )
            await db.commit()
            if clean_scope == "org" and target_org_id is not None:
                ui_url = ctx.deep_link(
                    "organizations", [("org", str(target_org_id)), ("tab", "models")]
                )
            else:
                ui_url = ctx.deep_link("ctx.settings", [("section", "models")])
            return json.dumps(
                {
                    "configured": True,
                    "id": str(conn.id),
                    "scope": clean_scope,
                    "org_name": target_org_name,
                    "name": conn.name,
                    "provider": conn.provider,
                    "base_url": conn.base_url,
                    "default_model": conn.default_model,
                    "api_key_set": bool(raw_api_key),
                    "api_key_masked": mask_secret(raw_api_key) if raw_api_key else "",
                    "settings_url": ui_url,
                    "ui_url": ui_url,
                }
            )

    return [ovo_configure_model]
