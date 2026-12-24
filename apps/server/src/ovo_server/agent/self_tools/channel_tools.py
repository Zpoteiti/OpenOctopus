"""IM channel connection and lifecycle ``@ovo`` self-management tools."""

from __future__ import annotations

import json
from typing import Any

from langchain_core.tools import tool
from sqlalchemy import select

from ovo_server.agent.self_tools.common import SelfToolsContext
from ovo_server.core.security import encrypt_secret
from ovo_server.models import ChannelConnection, TeamRole
from ovo_server.services.audit import record_audit


def build_channel_tools(ctx: SelfToolsContext) -> list[Any]:
    @tool(
        "ovo_configure_channel",
        description=(
            "Connect an IM channel. For discord/telegram/slack/wecom, NEVER accept bot "
            "tokens or signing secrets in chat or tool arguments — the HITL approval "
            "dialog prompts the user securely for credentials. Requires org admin/owner "
            "role and scope='org'. For kind='wechat', returns the personal QR-scan "
            "ctx.settings URL because WeChat iLink uses QR pairing rather than static tokens. "
            "Always requires human approval (HITL)."
        ),
    )
    async def ovo_configure_channel(
        kind: str,
        name: str,
        scope: str = "org",
        org: str = "",
        group_policy: str = "mention",
    ) -> str:
        from ovo_server.channels.adapters import (
            register_discord_commands,
            register_telegram_commands,
        )

        clean_kind = (kind or "").strip().lower()
        allowed_kinds = ("discord", "telegram", "slack", "wecom", "wechat")
        if clean_kind not in allowed_kinds:
            return json.dumps({"error": "invalid_kind", "allowed": list(allowed_kinds)})
        if clean_kind == "wechat":
            settings_url = ctx.deep_link("ctx.settings", [("section", "channels")])
            return json.dumps(
                {
                    "action": "open_personal_wechat_qr",
                    "configured": False,
                    "kind": "wechat",
                    "settings_url": settings_url,
                    "ui_url": settings_url,
                    "message": (
                        "Personal WeChat uses iLink QR pairing instead of static tokens. "
                        "Open Personal Settings -> Channels and scan the QR code."
                    ),
                }
            )

        clean_policy = (group_policy or "mention").strip().lower()
        allowed_policies = ("mention", "all", "ai_decides")
        if clean_policy not in allowed_policies:
            return json.dumps(
                {"error": "invalid_group_policy", "allowed": list(allowed_policies)}
            )

        clean_name = (name or "").strip()
        if not clean_name:
            return json.dumps({"error": "name_required"})
        if len(clean_name) > 128:
            return json.dumps({"error": "name_too_long"})

        clean_scope = (scope or "org").strip().lower()
        if clean_scope not in ("org", "personal"):
            return json.dumps({"error": "invalid_scope", "allowed": ["org", "personal"]})
        if clean_scope != "org":
            return json.dumps(
                {
                    "error": "org_scope_required",
                    "message": (
                        "Discord, Telegram, Slack, and WeCom group bots live in an "
                        "organization. Re-run with scope='org' and an org name/ID."
                    ),
                }
            )

        secrets_map = ctx.ephemeral_secrets or {}

        def _secret(key: str) -> str:
            raw = secrets_map.get(key)
            if not isinstance(raw, str) or not raw.strip():
                return ""
            return raw.strip()

        def _secret_alias(*keys: str) -> str:
            for key in keys:
                value = _secret(key)
                if value:
                    return value
            return ""

        credentials: dict[str, str] = {}
        missing: list[str] = []
        if clean_kind == "discord":
            bot_token = _secret("bot_token")
            if not bot_token:
                missing.append("bot_token")
            else:
                credentials["bot_token"] = bot_token
            public_key = _secret("public_key")
            if public_key:
                credentials["public_key"] = public_key
        elif clean_kind == "telegram":
            bot_token = _secret("bot_token")
            if not bot_token:
                missing.append("bot_token")
            else:
                credentials["bot_token"] = bot_token
            secret_token = _secret("secret_token")
            if secret_token:
                credentials["secret_token"] = secret_token
        elif clean_kind == "slack":
            bot_token = _secret("bot_token")
            if not bot_token:
                missing.append("bot_token")
            else:
                credentials["bot_token"] = bot_token
            signing_secret = _secret("signing_secret")
            if not signing_secret:
                missing.append("signing_secret")
            else:
                credentials["signing_secret"] = signing_secret
        else:  # wecom
            for field_name in ("corp_id", "agent_id", "secret"):
                field_value = _secret(field_name)
                if not field_value:
                    missing.append(field_name)
                else:
                    credentials[field_name] = field_value
            callback_token = _secret_alias("token", "callback_token")
            if not callback_token:
                missing.append("token")
            else:
                # Keep both the UI/task field name and the adapter's expected key.
                credentials["token"] = callback_token
                credentials["callback_token"] = callback_token
            aes_key = _secret_alias("encoding_aes_key", "encoding_aeskey")
            if not aes_key:
                missing.append("encoding_aes_key")
            else:
                credentials["encoding_aes_key"] = aes_key
                credentials["encoding_aeskey"] = aes_key
            webhook_url = _secret("webhook_url")
            if webhook_url:
                credentials["webhook_url"] = webhook_url

        async with ctx.database.session() as db:
            target_org, org_error, orgs = await ctx.match_org(
                db, org, allow_current=True
            )
            if target_org is None:
                if org_error == "org_ambiguous":
                    return json.dumps(
                        {
                            "error": "org_ambiguous",
                            "candidates": [
                                {"id": str(t.id), "name": t.name, "slug": t.slug}
                                for t in orgs
                            ],
                        }
                    )
                return json.dumps(
                    {
                        "error": org_error or "org_required",
                        "orgs": [
                            {"id": str(t.id), "name": t.name, "slug": t.slug}
                            for t in orgs
                        ],
                    }
                )
            if not await ctx.require_org_admin(db, target_org):
                return json.dumps({"error": "admin_role_required"})

            ui_url = ctx.deep_link(
                "organizations",
                [
                    ("org", str(target_org.id)),
                    ("tab", "channels"),
                    ("kind", clean_kind),
                ],
            )
            if missing:
                return json.dumps(
                    {
                        "error": "credentials_required",
                        "missing": missing,
                        "next_step": "enter_credentials_in_hitl_card",
                        "settings_url": ui_url,
                        "ui_url": ui_url,
                        "message": (
                            "For security, never paste bot tokens or signing secrets "
                            "into chat. Enter them in the HITL approval dialog."
                        ),
                    }
                )

            existing = (
                await db.execute(
                    select(ChannelConnection.id).where(
                        ChannelConnection.team_id == target_org.id,
                        ChannelConnection.name == clean_name,
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                return json.dumps({"error": "channel_name_exists"})

            connection = ChannelConnection(
                team_id=target_org.id,
                user_id=ctx.user_id,
                kind=clean_kind,
                name=clean_name,
                credentials=encrypt_secret(json.dumps(credentials), ctx.settings),
                group_policy=clean_policy,
            )
            db.add(connection)
            await db.flush()
            await record_audit(
                db,
                action="channels.connection.create",
                resource=f"channel_connections/{connection.id}",
                user_id=ctx.user_id,
                team_id=target_org.id,
                detail={
                    "kind": connection.kind,
                    "name": connection.name,
                    "group_policy": connection.group_policy,
                    "via": "agent_self_mgmt",
                },
            )
            await db.commit()
            connection_id = connection.id
            target_team_id = target_org.id
            target_org_name = target_org.name

        # External provider calls MUST run outside the DB session.
        commands_registered: bool | None = None
        bot_token = credentials.get("bot_token", "")
        if bot_token:
            if clean_kind == "telegram":
                commands_registered = await register_telegram_commands(bot_token)
            elif clean_kind == "discord":
                commands_registered = await register_discord_commands(bot_token)

        base = ctx.settings.public_base_url.rstrip("/")
        webhook_url = f"{base}/api/v2/channels/in/{connection_id}/webhook"
        final_ui_url = ctx.deep_link(
            "organizations",
            [
                ("org", str(target_team_id)),
                ("tab", "channels"),
                ("kind", clean_kind),
            ],
        )
        payload: dict[str, Any] = {
            "configured": True,
            "id": str(connection_id),
            "ctx.team_id": str(target_team_id),
            "org_name": target_org_name,
            "kind": clean_kind,
            "name": clean_name,
            "group_policy": clean_policy,
            "enabled": True,
            "credentials_set": True,
            "webhook_url": webhook_url,
            "ui_url": final_ui_url,
            "settings_url": final_ui_url,
        }
        if commands_registered is not None:
            payload["commands_registered"] = commands_registered
        return json.dumps(payload)

    @tool(
        "ovo_manage_channel",
        description=(
            "Enable, disable, or delete an IM channel connection by UUID or name across "
            "the user's admin-accessible teams. action must be one of: enable, disable, "
            "delete. Requires org admin/owner role. Requires human approval (HITL)."
        ),
    )
    async def ovo_manage_channel(channel: str, action: str) -> str:
        from ovo_server.services.team_service import list_user_teams, require_membership

        needle = (channel or "").strip()
        op = (action or "").strip().lower()
        if not needle:
            return json.dumps({"error": "channel_required"})
        if op not in ("enable", "disable", "delete"):
            return json.dumps(
                {"error": "invalid_action", "allowed": ["enable", "disable", "delete"]}
            )

        async with ctx.database.session() as db:
            user_teams = await list_user_teams(db, user_id=ctx.user_id)
            team_by_id = {t.id: t for t in user_teams}
            team_ids = set(team_by_id.keys()) | {ctx.team_id}
            rows = (
                await db.execute(
                    select(ChannelConnection).where(ChannelConnection.team_id.in_(team_ids))
                )
            ).scalars().all()
            needle_lower = needle.casefold()
            matches = [
                r
                for r in rows
                if str(r.id) == needle or r.name.casefold() == needle_lower
            ]
            if not matches:
                return json.dumps({"error": "channel_not_found"})
            if len(matches) > 1:
                return json.dumps(
                    {
                        "error": "channel_ambiguous",
                        "candidates": [
                            {
                                "id": str(r.id),
                                "name": r.name,
                                "kind": r.kind,
                                "ctx.team_id": str(r.team_id),
                                "org_name": (
                                    team_by_id[r.team_id].name
                                    if r.team_id in team_by_id
                                    and not team_by_id[r.team_id].is_personal
                                    else None
                                ),
                            }
                            for r in matches
                        ],
                    }
                )
            target = matches[0]
            try:
                await require_membership(
                    db,
                    team_id=target.team_id,
                    user_id=ctx.user_id,
                    minimum_role=TeamRole.ADMIN,
                )
            except Exception:  # noqa: BLE001 — non-admin denied
                return json.dumps({"error": "admin_role_required"})

            team = team_by_id.get(target.team_id)
            org_name: str | None = (
                team.name if team is not None and not team.is_personal else None
            )
            channel_id_str = str(target.id)
            channel_name = target.name
            target_team_id = target.team_id
            if op == "enable":
                target.enabled = True
                audit_action = "channels.connection.update"
                detail: dict[str, Any] = {
                    "changed": {"enabled": True},
                    "via": "agent_self_mgmt",
                }
            elif op == "disable":
                target.enabled = False
                audit_action = "channels.connection.update"
                detail = {"changed": {"enabled": False}, "via": "agent_self_mgmt"}
            else:
                audit_action = "channels.connection.delete"
                detail = {"name": target.name, "via": "agent_self_mgmt"}
                await db.delete(target)

            await record_audit(
                db,
                action=audit_action,
                resource=f"channel_connections/{channel_id_str}",
                user_id=ctx.user_id,
                team_id=target_team_id,
                detail=detail,
            )
            await db.commit()
            payload_out: dict[str, Any] = {
                "ok": True,
                "action": op,
                "id": channel_id_str,
                "name": channel_name,
                "ctx.team_id": str(target_team_id),
                "org_name": org_name,
                "enabled": None if op == "delete" else (op == "enable"),
            }
            if org_name is not None:
                payload_out["ui_url"] = ctx.deep_link(
                    "organizations",
                    [("org", str(target_team_id)), ("tab", "channels")],
                )
            return json.dumps(payload_out)

    return [
        ovo_configure_channel,
        ovo_manage_channel,
    ]
