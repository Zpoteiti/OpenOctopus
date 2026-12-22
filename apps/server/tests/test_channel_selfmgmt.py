"""Tests for HITL channel self-management, dynamic deep links, and channel listing."""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from ovo_server.agent.runtime import (
    AgentRuntime,
    RunRequest,
    _requires_secret_input_interrupt,
)
from ovo_server.agent.skills_loader import build_self_management_tools
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus
from ovo_server.core.security import decrypt_secret, encrypt_secret
from ovo_server.models import AuditLog, ChannelConnection
from tests.conftest import auth_header, register_user, unique_name


async def _create_org(
    client: httpx.AsyncClient, token: str, name: str
) -> tuple[str, str]:
    resp = await client.post("/api/v2/teams", headers=auth_header(token), json={"name": name})
    assert resp.status_code == 201, resp.text
    body = resp.json()
    return str(body["id"]), str(body["slug"])


def _tool_map(tools: list[Any]) -> dict[str, Any]:
    return {t.name: t for t in tools}


def _patch_registrations(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []

    async def fake_discord(bot_token: str) -> bool:
        calls.append(("discord", bot_token))
        return True

    async def fake_telegram(bot_token: str) -> bool:
        calls.append(("telegram", bot_token))
        return True

    monkeypatch.setattr(
        "ovo_server.channels.adapters.register_discord_commands", fake_discord
    )
    monkeypatch.setattr(
        "ovo_server.channels.adapters.register_telegram_commands", fake_telegram
    )
    return calls


async def test_ovo_configure_channel_discord_org_hitl_and_zero_leak(
    api_client: httpx.AsyncClient,
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tok_admin, user_admin = await register_user(api_client, display_name="ChanAdmin")
    tok_member, user_member = await register_user(api_client, display_name="ChanMember")
    admin_id = uuid.UUID(str(user_admin["id"]))
    member_id = uuid.UUID(str(user_member["id"]))
    personal_resp = await api_client.get(
        "/api/v2/teams/me/space", headers=auth_header(tok_admin)
    )
    personal_team_id = uuid.UUID(str(personal_resp.json()["id"]))
    org_name = unique_name("ChanOrg")
    org_id_str, org_slug = await _create_org(api_client, tok_admin, org_name)
    org_id = uuid.UUID(org_id_str)

    inv = await api_client.post(
        f"/api/v2/teams/{org_id_str}/invites",
        headers=auth_header(tok_admin),
        json={"role": "member"},
    )
    assert inv.status_code == 201, inv.text
    join_resp = await api_client.post(
        "/api/v2/teams/join",
        headers=auth_header(tok_member),
        json={"code": inv.json()["code"]},
    )
    assert join_resp.status_code == 200, join_resp.text

    registrations = _patch_registrations(monkeypatch)

    discord_secret = "dc-bot-token-secret-123456"
    discord_public_key = "ab" * 32
    tools_admin = _tool_map(
        build_self_management_tools(
            database,
            settings,
            team_id=personal_team_id,
            user_id=admin_id,
            ephemeral_secrets={
                "bot_token": discord_secret,
                "public_key": discord_public_key,
            },
        )
    )
    tools_member = _tool_map(
        build_self_management_tools(
            database, settings, team_id=org_id, user_id=member_id
        )
    )
    base = settings.public_base_url.rstrip("/")

    # Missing credentials -> structured error with dynamic deep link, no DB row.
    tools_no_secrets = _tool_map(
        build_self_management_tools(
            database, settings, team_id=personal_team_id, user_id=admin_id
        )
    )
    missing = json.loads(
        await tools_no_secrets["ovo_configure_channel"].ainvoke(
            {
                "kind": "discord",
                "name": "Missing Creds",
                "scope": "org",
                "org": org_name,
            }
        )
    )
    assert missing["error"] == "credentials_required"
    assert missing["missing"] == ["bot_token"]
    assert (
        missing["settings_url"]
        == f"{base}/#/organizations?org={org_id}&tab=channels&kind=discord"
    )

    # Non-admin is rejected clearly.
    denied = json.loads(
        await tools_member["ovo_configure_channel"].ainvoke(
            {
                "kind": "discord",
                "name": "Member Bot",
                "scope": "org",
                "org": org_name,
            }
        )
    )
    assert denied["error"] == "admin_role_required"

    # WeChat redirects to the personal QR-scan page (no token credentials).
    wechat = json.loads(
        await tools_no_secrets["ovo_configure_channel"].ainvoke(
            {
                "kind": "wechat",
                "name": "My WeChat",
                "scope": "personal",
            }
        )
    )
    assert wechat["action"] == "open_personal_wechat_qr"
    assert wechat["settings_url"] == f"{base}/#/settings?section=channels"
    assert wechat["ui_url"] == f"{base}/#/settings?section=channels"

    # Org admin strict case-insensitive name match creates an encrypted connection.
    created = json.loads(
        await tools_admin["ovo_configure_channel"].ainvoke(
            {
                "kind": "discord",
                "name": "Team Discord",
                "scope": "org",
                "org": org_name.upper(),
                "group_policy": "all",
            }
        )
    )
    assert created["configured"] is True
    assert created["kind"] == "discord"
    assert created["name"] == "Team Discord"
    assert created["team_id"] == org_id_str
    assert created["org_name"] == org_name
    assert created["group_policy"] == "all"
    assert created["enabled"] is True
    assert created["credentials_set"] is True
    connection_id = uuid.UUID(str(created["id"]))
    assert created["webhook_url"] == (
        f"{base}/api/v2/channels/in/{connection_id}/webhook"
    )
    assert (
        created["ui_url"]
        == f"{base}/#/organizations?org={org_id_str}&tab=channels&kind=discord"
    )
    assert discord_secret not in json.dumps(created)
    assert discord_public_key not in json.dumps(created)

    # Provider command registration ran after creation with the bot token.
    assert ("discord", discord_secret) in registrations

    async with database.session() as db:
        row = await db.get(ChannelConnection, connection_id)
        assert row is not None
        assert row.team_id == org_id
        assert row.kind == "discord"
        assert row.group_policy == "all"
        assert discord_secret not in row.credentials
        decrypted = json.loads(decrypt_secret(row.credentials, settings))
        assert decrypted == {
            "bot_token": discord_secret,
            "public_key": discord_public_key,
        }
        audits = (
            await db.execute(
                select(AuditLog).where(
                    AuditLog.resource == f"channel_connections/{connection_id}",
                    AuditLog.action == "channels.connection.create",
                )
            )
        ).scalars().all()
        assert audits
        for audit in audits:
            detail_json = json.dumps(audit.detail or {})
            assert discord_secret not in detail_json
            assert discord_public_key not in detail_json

    # Duplicate name within the org is rejected.
    duplicate = json.loads(
        await tools_admin["ovo_configure_channel"].ainvoke(
            {
                "kind": "discord",
                "name": "Team Discord",
                "scope": "org",
                "org": org_slug,
            }
        )
    )
    assert duplicate["error"] == "channel_name_exists"

    # Invalid kind / group policy are validated.
    bad_kind = json.loads(
        await tools_admin["ovo_configure_channel"].ainvoke(
            {"kind": "signal", "name": "nope"}
        )
    )
    assert bad_kind["error"] == "invalid_kind"
    bad_policy = json.loads(
        await tools_admin["ovo_configure_channel"].ainvoke(
            {
                "kind": "discord",
                "name": "Bad Policy",
                "scope": "org",
                "org": org_name,
                "group_policy": "whenever",
            }
        )
    )
    assert bad_policy["error"] == "invalid_group_policy"


async def test_ovo_configure_channel_triggers_secret_hitl_in_turbo_mode(
    api_client: httpx.AsyncClient,
    database: Database,
    bus: NatsBus,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.fake_model import ScriptedModel, final_message, tool_call_message

    registrations = _patch_registrations(monkeypatch)
    tok, user = await register_user(api_client, display_name="TurboChanUser")
    user_id = uuid.UUID(str(user["id"]))
    personal_resp = await api_client.get(
        "/api/v2/teams/me/space", headers=auth_header(tok)
    )
    team_id = uuid.UUID(str(personal_resp.json()["id"]))
    org_name = unique_name("TurboChanOrg")
    org_id_str, _slug = await _create_org(api_client, tok, org_name)

    sess_resp = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions",
        headers=auth_header(tok),
        json={"title": "channel hitl"},
    )
    assert sess_resp.status_code == 201, sess_resp.text
    session_id = uuid.UUID(str(sess_resp.json()["id"]))

    # Predicate matrix: group kinds require secure input; wechat does not.
    for kind in ("discord", "telegram", "slack", "wecom"):
        assert _requires_secret_input_interrupt(
            "ovo_configure_channel", {"kind": kind}
        )
    assert not _requires_secret_input_interrupt(
        "ovo_configure_channel", {"kind": "wechat"}
    )

    model = ScriptedModel(
        responses=[
            tool_call_message(
                "ovo_load_tool_group", {"group": "channels"}, call_id="load-1"
            ),
            tool_call_message(
                "ovo_configure_channel",
                {
                    "kind": "discord",
                    "name": "Turbo Discord",
                    "scope": "org",
                    "org": org_name,
                },
                call_id="cfg-1",
            ),
            final_message("channel configured"),
        ]
    )
    runtime = AgentRuntime(database, bus, settings)
    request = RunRequest(
        team_id=team_id,
        session_id=session_id,
        user_id=user_id,
        content="connect discord",
        permission_mode="turbo",
    )
    tools_run = build_self_management_tools(
        database, settings, team_id=team_id, user_id=user_id
    )
    outcome = await runtime.run(request, model=model, tools=tools_run)
    assert outcome.interrupted is True
    action_requests = outcome.interrupt_payload["action_requests"]
    assert action_requests[0]["name"] == "ovo_configure_channel"

    secret_token = "turbo-dc-token-secret-777"
    tools_resume = build_self_management_tools(
        database,
        settings,
        team_id=team_id,
        user_id=user_id,
        ephemeral_secrets={"bot_token": secret_token},
    )
    resumed = await runtime.resume(
        request,
        model=model,
        decisions=[{"type": "approve"}],
        tools=tools_resume,
    )
    assert resumed.interrupted is False
    assert "channel configured" in resumed.final_text
    assert ("discord", secret_token) in registrations

    async with database.session() as db:
        rows = (
            await db.execute(
                select(ChannelConnection).where(
                    ChannelConnection.team_id == uuid.UUID(org_id_str),
                    ChannelConnection.name == "Turbo Discord",
                )
            )
        ).scalars().all()
        assert len(rows) == 1
        assert secret_token not in rows[0].credentials
        decrypted = json.loads(decrypt_secret(rows[0].credentials, settings))
        assert decrypted["bot_token"] == secret_token


async def test_ovo_manage_channel_enable_disable_delete(
    api_client: httpx.AsyncClient,
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_registrations(monkeypatch)
    tok_admin, user_admin = await register_user(api_client, display_name="MgrAdmin")
    tok_member, user_member = await register_user(api_client, display_name="MgrMember")
    admin_id = uuid.UUID(str(user_admin["id"]))
    member_id = uuid.UUID(str(user_member["id"]))
    personal_resp = await api_client.get(
        "/api/v2/teams/me/space", headers=auth_header(tok_admin)
    )
    personal_team_id = uuid.UUID(str(personal_resp.json()["id"]))
    org_name = unique_name("MgrOrg")
    org_id_str, _slug = await _create_org(api_client, tok_admin, org_name)
    org_id = uuid.UUID(org_id_str)

    inv = await api_client.post(
        f"/api/v2/teams/{org_id_str}/invites",
        headers=auth_header(tok_admin),
        json={"role": "member"},
    )
    assert inv.status_code == 201
    await api_client.post(
        "/api/v2/teams/join",
        headers=auth_header(tok_member),
        json={"code": inv.json()["code"]},
    )

    tools_admin = _tool_map(
        build_self_management_tools(
            database,
            settings,
            team_id=personal_team_id,
            user_id=admin_id,
            ephemeral_secrets={"bot_token": "mgr-dc-secret"},
        )
    )
    created = json.loads(
        await tools_admin["ovo_configure_channel"].ainvoke(
            {
                "kind": "discord",
                "name": "Managed Discord",
                "scope": "org",
                "org": org_name,
            }
        )
    )
    connection_id = uuid.UUID(str(created["id"]))

    tools_member = _tool_map(
        build_self_management_tools(
            database, settings, team_id=org_id, user_id=member_id
        )
    )
    denied = json.loads(
        await tools_member["ovo_manage_channel"].ainvoke(
            {"channel": "Managed Discord", "action": "disable"}
        )
    )
    assert denied["error"] == "admin_role_required"

    disabled = json.loads(
        await tools_admin["ovo_manage_channel"].ainvoke(
            {"channel": "Managed Discord", "action": "disable"}
        )
    )
    assert disabled["ok"] is True
    assert disabled["enabled"] is False
    assert disabled["team_id"] == org_id_str
    assert disabled["org_name"] == org_name

    enabled = json.loads(
        await tools_admin["ovo_manage_channel"].ainvoke(
            {"channel": str(connection_id), "action": "enable"}
        )
    )
    assert enabled["ok"] is True
    assert enabled["enabled"] is True

    deleted = json.loads(
        await tools_admin["ovo_manage_channel"].ainvoke(
            {"channel": "Managed Discord", "action": "delete"}
        )
    )
    assert deleted["ok"] is True
    assert deleted["action"] == "delete"
    assert deleted["enabled"] is None

    async with database.session() as db:
        assert await db.get(ChannelConnection, connection_id) is None
        audits = (
            await db.execute(
                select(AuditLog).where(
                    AuditLog.resource == f"channel_connections/{connection_id}"
                )
            )
        ).scalars().all()
        actions = {a.action for a in audits}
        assert "channels.connection.update" in actions
        assert "channels.connection.delete" in actions

    missing = json.loads(
        await tools_admin["ovo_manage_channel"].ainvoke(
            {"channel": "no-such-channel", "action": "disable"}
        )
    )
    assert missing["error"] == "channel_not_found"


async def test_ovo_prepare_secret_form_dynamic_deep_links(
    api_client: httpx.AsyncClient,
    database: Database,
    settings: Settings,
) -> None:
    tok_admin, user_admin = await register_user(api_client, display_name="LinkAdmin")
    admin_id = uuid.UUID(str(user_admin["id"]))
    personal_resp = await api_client.get(
        "/api/v2/teams/me/space", headers=auth_header(tok_admin)
    )
    personal_team_id = uuid.UUID(str(personal_resp.json()["id"]))
    org_name = unique_name("LinkOrg")
    org_id_str, org_slug = await _create_org(api_client, tok_admin, org_name)
    base = settings.public_base_url.rstrip("/")

    tools = _tool_map(
        build_self_management_tools(
            database, settings, team_id=personal_team_id, user_id=admin_id
        )
    )

    async def prepare(**kwargs: Any) -> dict[str, Any]:
        return json.loads(
            await tools["ovo_prepare_secret_form"].ainvoke(kwargs)
        )

    # Org group channels resolve by name, slug, and UUID (case-insensitive name).
    by_name = await prepare(
        target="discord", scope="org", org=org_name.upper(), fields=["bot_token"]
    )
    assert by_name["action"] == "open_secret_form"
    assert by_name["required_fields"] == ["bot_token"]
    assert by_name["org_id"] == org_id_str
    assert by_name["org_name"] == org_name
    assert (
        by_name["settings_url"]
        == f"{base}/#/organizations?org={org_id_str}&tab=channels&kind=discord"
    )
    by_slug = await prepare(target="telegram", scope="org", org=org_slug)
    assert (
        by_slug["settings_url"]
        == f"{base}/#/organizations?org={org_id_str}&tab=channels&kind=telegram"
    )
    by_id = await prepare(target="slack", scope="org", org=org_id_str)
    assert (
        by_id["settings_url"]
        == f"{base}/#/organizations?org={org_id_str}&tab=channels&kind=slack"
    )

    # No org specified / unmatched -> omit org=.
    no_org = await prepare(target="wecom")
    assert no_org["settings_url"] == f"{base}/#/organizations?tab=channels&kind=wecom"
    unmatched = await prepare(target="discord", scope="org", org="does-not-exist")
    assert (
        unmatched["settings_url"]
        == f"{base}/#/organizations?tab=channels&kind=discord"
    )

    # Personal channels / WeChat -> settings section link.
    wechat = await prepare(target="wechat")
    assert wechat["settings_url"] == f"{base}/#/settings?section=channels"
    personal_channels = await prepare(target="channels")
    assert personal_channels["settings_url"] == f"{base}/#/settings?section=channels"
    org_channels = await prepare(target="channels", scope="org", org=org_name)
    assert (
        org_channels["settings_url"]
        == f"{base}/#/organizations?org={org_id_str}&tab=channels"
    )

    # Models and MCP links.
    org_models = await prepare(target="model", scope="org", org=org_name)
    assert (
        org_models["settings_url"]
        == f"{base}/#/organizations?org={org_id_str}&tab=models"
    )
    personal_models = await prepare(target="provider")
    assert personal_models["settings_url"] == f"{base}/#/settings?section=models"
    org_mcp = await prepare(target="org_mcp", org=org_name)
    assert org_mcp["settings_url"] == f"{base}/#/organizations?org={org_id_str}&tab=mcp"
    scoped_org_mcp = await prepare(target="mcp", scope="org", org=org_name)
    assert (
        scoped_org_mcp["settings_url"]
        == f"{base}/#/organizations?org={org_id_str}&tab=mcp"
    )
    personal_mcp = await prepare(target="mcp")
    assert personal_mcp["settings_url"] == f"{base}/#/mcp"

    # ovo_configure_model ui_url now carries dynamic section/org params.
    personal_model = json.loads(
        await tools["ovo_configure_model"].ainvoke(
            {
                "provider": "openai_compatible",
                "scope": "personal",
                "name": "Personal Model",
                "base_url": "http://127.0.0.1:47832/v1",
                "default_model": "m1",
            }
        )
    )
    assert personal_model["ui_url"] == f"{base}/#/settings?section=models"
    org_model = json.loads(
        await tools["ovo_configure_model"].ainvoke(
            {
                "provider": "openai_compatible",
                "scope": "org",
                "org": org_name,
                "name": "Org Model",
                "base_url": "http://127.0.0.1:47832/v1",
                "default_model": "m1",
            }
        )
    )
    assert (
        org_model["ui_url"]
        == f"{base}/#/organizations?org={org_id_str}&tab=models"
    )


async def test_ovo_list_self_config_channels_across_personal_and_orgs(
    api_client: httpx.AsyncClient,
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_registrations(monkeypatch)
    tok_admin, user_admin = await register_user(api_client, display_name="ListAdmin")
    admin_id = uuid.UUID(str(user_admin["id"]))
    personal_resp = await api_client.get(
        "/api/v2/teams/me/space", headers=auth_header(tok_admin)
    )
    personal_team_id = uuid.UUID(str(personal_resp.json()["id"]))
    org_name = unique_name("ListOrg")
    org_id_str, _slug = await _create_org(api_client, tok_admin, org_name)

    tools = _tool_map(
        build_self_management_tools(
            database,
            settings,
            team_id=personal_team_id,
            user_id=admin_id,
            ephemeral_secrets={"bot_token": "list-dc-secret"},
        )
    )
    org_created = json.loads(
        await tools["ovo_configure_channel"].ainvoke(
            {
                "kind": "discord",
                "name": "Listed Org Discord",
                "scope": "org",
                "org": org_name,
            }
        )
    )

    # A personal-space channel (e.g. WeChat bridge) seeded directly.
    personal_secret = "wechat-personal-secret-abc"
    async with database.session() as db:
        personal_conn = ChannelConnection(
            team_id=personal_team_id,
            user_id=admin_id,
            kind="wechat",
            name="My Personal WeChat",
            credentials=encrypt_secret(
                json.dumps({"secret": personal_secret}), settings
            ),
            group_policy="mention",
        )
        db.add(personal_conn)
        await db.commit()
        personal_id = personal_conn.id

    listed = json.loads(
        await tools["ovo_list_self_config"].ainvoke({"kind": "channels"})
    )
    by_id = {item["id"]: item for item in listed}
    assert org_created["id"] in by_id
    assert str(personal_id) in by_id

    org_item = by_id[org_created["id"]]
    assert org_item["team_id"] == org_id_str
    assert org_item["org_name"] == org_name
    assert org_item["kind"] == "discord"
    assert org_item["name"] == "Listed Org Discord"
    assert org_item["credentials_set"] is True

    personal_item = by_id[str(personal_id)]
    assert personal_item["team_id"] == str(personal_team_id)
    assert personal_item["org_name"] is None
    assert personal_item["kind"] == "wechat"
    assert personal_item["name"] == "My Personal WeChat"

    # Secrets never appear in the listing.
    dumped = json.dumps(listed)
    assert "list-dc-secret" not in dumped
    assert personal_secret not in dumped
