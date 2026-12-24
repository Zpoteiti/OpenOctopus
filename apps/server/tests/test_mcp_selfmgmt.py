"""Tests for progressive self-management groups, MCP/model tools, HITL secrets,
and cross-org shared MCP loading."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from sqlalchemy import select

from ovo_server.agent.mcp_tools import build_mcp_toolset
from ovo_server.agent.permission_engine import PermissionEngine
from ovo_server.agent.runtime import (
    SENSITIVE_TOOL_NAMES,
    AgentRuntime,
    ProgressiveSelfMgmtMiddleware,
    RunRequest,
    _build_resume_command,
    _merge_interrupt_payloads,
    build_interrupt_on,
)
from ovo_server.agent.skills_loader import (
    DEFERRED_SELF_MGMT_TOOLS,
    SELF_MGMT_TOOL_GROUPS,
    build_self_management_tools,
)
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus
from ovo_server.core.security import decrypt_secret
from ovo_server.models import AuditLog, Device, McpServer, ModelConnection
from tests.conftest import auth_header, register_user, unique_name


async def _create_org(client: httpx.AsyncClient, token: str, name: str) -> str:
    resp = await client.post("/api/v2/teams", headers=auth_header(token), json={"name": name})
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


def _tool_map(tools: list[Any]) -> dict[str, Any]:
    return {t.name: t for t in tools}


def test_hitl_gates_and_turbo_secret_middleware_predicate() -> None:
    for name in (
        "ovo_configure_mcp",
        "ovo_manage_mcp",
        "ovo_configure_model",
        "ovo_configure_channel",
        "ovo_manage_channel",
    ):
        assert name in SENSITIVE_TOOL_NAMES
    assert build_interrupt_on("turbo") == {}
    engine = PermissionEngine.for_mode("turbo")
    assert engine.evaluate_tool("ovo_configure_model", {}).effect == "ask"
    assert (
        engine.evaluate_tool("ovo_configure_mcp", {"auth_mode": "bearer"}).effect
        == "ask"
    )
    # Explicit-only action: wildcard turbo allow does not cover it, so auth_mode=none
    # still requires explicit approval.
    assert (
        engine.evaluate_tool("ovo_configure_mcp", {"auth_mode": "none"}).effect
        == "ask"
    )
    for kind in ("discord", "telegram", "slack", "wecom", "wechat"):
        assert (
            engine.evaluate_tool("ovo_configure_channel", {"kind": kind}).effect
            == "ask"
        )
    assert engine.evaluate_tool("write_file", {"file_path": "/workspace/x"}).effect == "allow"


def test_progressive_self_mgmt_middleware_filters_and_unlocks_by_group() -> None:
    mw = ProgressiveSelfMgmtMiddleware()
    all_tools: list[Any] = [
        SimpleNamespace(name=name)
        for name in (
            "read_file",
            "ovo_list_self_config",
            "ovo_load_tool_group",
            *sorted(DEFERRED_SELF_MGMT_TOOLS),
        )
    ]

    # Turn 1: all deferred self-mgmt tools are hidden.
    req1: Any = SimpleNamespace(
        messages=[HumanMessage(content="help me add a model")],
        tools=all_tools,
        override=lambda **kw: SimpleNamespace(tools=kw["tools"]),
    )
    out1 = mw._filter_request(req1)
    names1 = {t.name for t in out1.tools}
    assert {"read_file", "ovo_list_self_config", "ovo_load_tool_group"} == names1

    # After loading `models` group, only models tools unlock (mcp/sharing stay hidden).
    req2: Any = SimpleNamespace(
        messages=[
            HumanMessage(content="help me add a model"),
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "ovo_load_tool_group", "args": {"group": "models"}, "id": "c1"}
                ],
            ),
            ToolMessage(
                name="ovo_load_tool_group",
                tool_call_id="c1",
                content=json.dumps(
                    {
                        "loaded": True,
                        "group": "models",
                        "tools": list(SELF_MGMT_TOOL_GROUPS["models"]),
                    }
                ),
            ),
        ],
        tools=all_tools,
        override=lambda **kw: SimpleNamespace(tools=kw["tools"]),
    )
    out2 = mw._filter_request(req2)
    names2 = {t.name for t in out2.tools}
    assert "ovo_configure_model" in names2
    assert "ovo_prepare_secret_form" in names2
    assert "ovo_configure_mcp" not in names2
    assert "ovo_share_device" not in names2

    # Resume safety: an AIMessage already invoking a deferred tool keeps it unlocked.
    req3: Any = SimpleNamespace(
        messages=[
            HumanMessage(content="add mcp"),
            AIMessage(
                content="",
                tool_calls=[{"name": "ovo_configure_mcp", "args": {"name": "x"}, "id": "c2"}],
            ),
        ],
        tools=all_tools,
        override=lambda **kw: SimpleNamespace(tools=kw["tools"]),
    )
    out3 = mw._filter_request(req3)
    names3 = {t.name for t in out3.tools}
    assert "ovo_configure_mcp" in names3
    assert "ovo_configure_model" not in names3


async def test_ovo_configure_and_manage_mcp_all_scopes(
    api_client: httpx.AsyncClient,
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tok_admin, user_admin = await register_user(api_client, display_name="McpAdmin")
    tok_member, user_member = await register_user(api_client, display_name="McpMember")
    admin_id = uuid.UUID(str(user_admin["id"]))
    member_id = uuid.UUID(str(user_member["id"]))

    personal_resp = await api_client.get("/api/v2/teams/me/space", headers=auth_header(tok_admin))
    personal_team_id = uuid.UUID(str(personal_resp.json()["id"]))
    org_id_str = await _create_org(api_client, tok_admin, unique_name("McpOrg"))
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

    # Add a device owned by admin.
    async with database.session() as db:
        dev = Device(
            team_id=personal_team_id,
            user_id=admin_id,
            name="xiaoshu-lab",
            platform="linux",
        )
        db.add(dev)
        await db.commit()
        device_id = dev.id

    async def fake_start_oauth(*_args: Any, **_kwargs: Any) -> dict[str, str]:
        return {"authorization_url": "https://auth.example.com/authorize?state=ok", "state": "ok"}

    monkeypatch.setattr("ovo_server.services.mcp_oauth.start_oauth_flow", fake_start_oauth)
    monkeypatch.setattr(
        "ovo_server.services.ssrf._default_resolver",
        lambda _host: ["93.184.216.34"],
    )

    tools_admin = _tool_map(
        build_self_management_tools(
            database,
            settings,
            team_id=personal_team_id,
            user_id=admin_id,
            ephemeral_secrets={"bearer_token": "tok-super-secret-999"},
        )
    )

    # stdio & SSRF refused.
    res_stdio = json.loads(
        await tools_admin["ovo_configure_mcp"].ainvoke(
            {"name": "bad-stdio", "scope": "personal", "transport": "stdio", "url": "https://mcp.example.com/mcp"}
        )
    )
    assert res_stdio["error"] == "stdio_transport_forbidden"

    res_ssrf = json.loads(
        await tools_admin["ovo_configure_mcp"].ainvoke(
            {"name": "bad-ssrf", "scope": "personal", "transport": "http", "url": "http://127.0.0.1:9999/mcp"}
        )
    )
    assert res_ssrf["error"] == "ssrf_refused"

    # Personal none.
    res_none = json.loads(
        await tools_admin["ovo_configure_mcp"].ainvoke(
            {
                "name": "pub-docs",
                "scope": "personal",
                "transport": "http",
                "auth_mode": "none",
                "url": "https://docs.example.com/mcp",
            }
        )
    )
    assert res_none["configured"] is True and res_none["tier"] == "personal_remote"

    # Duplicate name returns structured error.
    res_dup = json.loads(
        await tools_admin["ovo_configure_mcp"].ainvoke(
            {
                "name": "pub-docs",
                "scope": "personal",
                "transport": "http",
                "auth_mode": "none",
                "url": "https://docs.example.com/mcp",
            }
        )
    )
    assert res_dup["error"] == "mcp_server_name_exists"

    # Personal bearer with ephemeral secret encrypts token and never echoes plaintext.
    res_bearer = json.loads(
        await tools_admin["ovo_configure_mcp"].ainvoke(
            {
                "name": "priv-api",
                "scope": "personal",
                "transport": "http",
                "auth_mode": "bearer",
                "url": "https://api.example.com/mcp",
            }
        )
    )
    assert res_bearer["configured"] is True and res_bearer["credentials_set"] is True
    assert "tok-super-secret-999" not in json.dumps(res_bearer)
    async with database.session() as db:
        row = await db.get(McpServer, uuid.UUID(res_bearer["id"]))
        assert row is not None and row.credentials is not None
        assert "tok-super-secret-999" not in row.credentials
        decrypted = json.loads(decrypt_secret(row.credentials, settings))
        assert decrypted["headers"]["Authorization"] == "Bearer tok-super-secret-999"

    # Personal bearer without ephemeral secret falls back to UI link.
    tools_no_secret = _tool_map(
        build_self_management_tools(
            database, settings, team_id=personal_team_id, user_id=admin_id
        )
    )
    res_shell = json.loads(
        await tools_no_secret["ovo_configure_mcp"].ainvoke(
            {
                "name": "shell-api",
                "scope": "personal",
                "transport": "sse",
                "auth_mode": "bearer",
                "url": "https://sse.example.com/mcp",
            }
        )
    )
    assert res_shell["configured"] is True
    assert res_shell["credentials_set"] is False
    assert res_shell["next_step"] == "enter_bearer_token_in_ui"

    # Personal OAuth returns authorization_url.
    res_oauth = json.loads(
        await tools_no_secret["ovo_configure_mcp"].ainvoke(
            {
                "name": "oauth-app",
                "scope": "personal",
                "transport": "http",
                "auth_mode": "oauth",
                "url": "https://oauth.example.com/mcp",
            }
        )
    )
    assert res_oauth["configured"] is True
    assert res_oauth["authorization_url"].startswith("https://auth.example.com/")

    # Device scope: owner succeeds; non-owner rejected.
    res_dev = json.loads(
        await tools_no_secret["ovo_configure_mcp"].ainvoke(
            {"name": "local-exchange", "scope": "device", "device": "xiaoshu-lab"}
        )
    )
    assert res_dev["configured"] is True and res_dev["device_id"] == str(device_id)

    # Org scope: admin succeeds; member rejected.
    res_org = json.loads(
        await tools_no_secret["ovo_configure_mcp"].ainvoke(
            {
                "name": "org-shared",
                "scope": "org",
                "org": org_id_str,
                "transport": "http",
                "auth_mode": "none",
                "url": "https://org-mcp.example.com/mcp",
            }
        )
    )
    assert res_org["configured"] is True and res_org["tier"] == "server"

    tools_member = _tool_map(
        build_self_management_tools(database, settings, team_id=org_id, user_id=member_id)
    )
    res_org_denied = json.loads(
        await tools_member["ovo_configure_mcp"].ainvoke(
            {
                "name": "member-blocked",
                "scope": "org",
                "org": org_id_str,
                "transport": "http",
                "auth_mode": "none",
                "url": "https://blocked.example.com/mcp",
            }
        )
    )
    assert res_org_denied["error"] == "admin_role_required"

    res_dev_denied = json.loads(
        await tools_member["ovo_configure_mcp"].ainvoke(
            {"name": "steal-dev", "scope": "device", "device": str(device_id)}
        )
    )
    assert res_dev_denied["error"] in ("device_not_found", "device_permission_denied")

    # ovo_list_self_config(kind="mcp") from personal space includes org-shared MCP.
    listed_mcp = json.loads(
        await tools_no_secret["ovo_list_self_config"].ainvoke({"kind": "mcp"})
    )
    assert any(item["name"] == "org-shared" and item["tier"] == "server" for item in listed_mcp)

    # ovo_manage_mcp: disable/enable/delete + non-admin denied on org server.
    res_mgr_denied = json.loads(
        await tools_member["ovo_manage_mcp"].ainvoke({"server": "org-shared", "action": "disable"})
    )
    assert res_mgr_denied["error"] == "admin_role_required"

    res_disable = json.loads(
        await tools_no_secret["ovo_manage_mcp"].ainvoke(
            {"server": "org-shared", "action": "disable"}
        )
    )
    assert res_disable["ok"] is True and res_disable["enabled"] is False
    res_enable = json.loads(
        await tools_no_secret["ovo_manage_mcp"].ainvoke(
            {"server": "org-shared", "action": "enable"}
        )
    )
    assert res_enable["ok"] is True and res_enable["enabled"] is True
    res_del = json.loads(
        await tools_no_secret["ovo_manage_mcp"].ainvoke({"server": "shell-api", "action": "delete"})
    )
    assert res_del["ok"] is True and res_del["action"] == "delete"


async def test_ovo_configure_model_and_zero_leak_secret_storage(
    api_client: httpx.AsyncClient, database: Database, settings: Settings
) -> None:
    tok_admin, user_admin = await register_user(api_client, display_name="ModelAdmin")
    tok_member, user_member = await register_user(api_client, display_name="ModelMember")
    admin_id = uuid.UUID(str(user_admin["id"]))
    member_id = uuid.UUID(str(user_member["id"]))
    personal_resp = await api_client.get("/api/v2/teams/me/space", headers=auth_header(tok_admin))
    personal_team_id = uuid.UUID(str(personal_resp.json()["id"]))
    org_id_str = await _create_org(api_client, tok_admin, unique_name("ModelOrg"))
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

    # Built-in provider without ephemeral secret asks for key via HITL.
    tools_no_key = _tool_map(
        build_self_management_tools(database, settings, team_id=personal_team_id, user_id=admin_id)
    )
    missing = json.loads(
        await tools_no_key["ovo_configure_model"].ainvoke(
            {"provider": "openai", "scope": "personal"}
        )
    )
    assert missing["error"] == "api_key_required"

    # Built-in provider with ephemeral secret encrypts at rest and never leaks plaintext.
    secret_val = "sk-hitl-secret-xyz-123456"
    tools_with_key = _tool_map(
        build_self_management_tools(
            database,
            settings,
            team_id=personal_team_id,
            user_id=admin_id,
            ephemeral_secrets={"api_key": secret_val},
        )
    )
    created = json.loads(
        await tools_with_key["ovo_configure_model"].ainvoke(
            {"provider": "openai", "scope": "personal", "is_default": True}
        )
    )
    assert created["configured"] is True and created["api_key_set"] is True
    assert secret_val not in json.dumps(created)

    async with database.session() as db:
        conn = await db.get(ModelConnection, uuid.UUID(created["id"]))
        assert conn is not None and conn.api_key is not None
        assert secret_val not in conn.api_key
        assert decrypt_secret(conn.api_key, settings) == secret_val
        audits = (
            await db.execute(
                select(AuditLog).where(AuditLog.resource == f"model_connections/{conn.id}")
            )
        ).scalars().all()
        assert audits
        for audit in audits:
            assert secret_val not in json.dumps(audit.detail or {})

    # Org custom endpoint with blank API key succeeds for admin, denied for member.
    org_created = json.loads(
        await tools_no_key["ovo_configure_model"].ainvoke(
            {
                "provider": "openai_compatible",
                "scope": "org",
                "org": org_id_str,
                "name": "Local Strata",
                "base_url": "http://127.0.0.1:47832/v1",
                "default_model": "qwen4",
                "reasoning_effort_levels": ["low", "high", "bogus"],
            }
        )
    )
    assert org_created["configured"] is True and org_created["scope"] == "org"
    assert org_created["api_key_set"] is False

    tools_member = _tool_map(
        build_self_management_tools(database, settings, team_id=org_id, user_id=member_id)
    )
    denied = json.loads(
        await tools_member["ovo_configure_model"].ainvoke(
            {
                "provider": "openai_compatible",
                "scope": "org",
                "org": org_id_str,
                "base_url": "http://127.0.0.1:47832/v1",
                "default_model": "qwen4",
            }
        )
    )
    assert denied["error"] == "admin_role_required"

    # ovo_list_self_config(kind="models") returns both personal and org connections masked.
    models_list = json.loads(
        await tools_no_key["ovo_list_self_config"].ainvoke({"kind": "models"})
    )
    assert any(m["id"] == created["id"] and m["scope"] == "personal" for m in models_list)
    assert any(m["id"] == org_created["id"] and m["scope"] == "org" for m in models_list)
    assert secret_val not in json.dumps(models_list)


async def test_build_mcp_toolset_scopes_server_mcp_to_active_team(
    api_client: httpx.AsyncClient,
    database: Database,
    bus: NatsBus,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tok_admin, user_admin = await register_user(api_client, display_name="CrossOrgUser")
    admin_id = uuid.UUID(str(user_admin["id"]))
    personal_resp = await api_client.get("/api/v2/teams/me/space", headers=auth_header(tok_admin))
    personal_team_id = uuid.UUID(str(personal_resp.json()["id"]))
    org_id = uuid.UUID(await _create_org(api_client, tok_admin, unique_name("CrossOrg")))

    async with database.session() as db:
        db.add(
            McpServer(
                team_id=org_id,
                user_id=None,
                tier="server",
                name="org-cross-tool",
                transport="http",
                url="https://cross.example.com/mcp",
                auth_mode="none",
                enabled=True,
                created_by=admin_id,
            )
        )
        await db.commit()

    seen_servers: list[str] = []

    async def fake_remote(
        server: McpServer, *_args: Any, **_kwargs: Any
    ) -> list[Any]:
        seen_servers.append(server.name)
        return [SimpleNamespace(name=f"{server.name}_ping", description="ping")]

    monkeypatch.setattr("ovo_server.agent.mcp_tools._remote_tools_for_server", fake_remote)

    # Personal space must not expose org-scoped server MCP rows (cross-team fix).
    toolset_user = await build_mcp_toolset(
        database, bus, settings, team_id=personal_team_id, speaker_user_id=admin_id
    )
    assert seen_servers == []
    assert toolset_user.names() == []

    # The active org team does load its own server MCP.
    toolset_org = await build_mcp_toolset(
        database, bus, settings, team_id=org_id, speaker_user_id=admin_id
    )
    assert "org-cross-tool" in seen_servers
    assert "org-cross-tool_ping" in toolset_org.names()

    # Unlinked speaker (None) also stays strictly scoped to active team.
    seen_servers.clear()
    toolset_none = await build_mcp_toolset(
        database, bus, settings, team_id=personal_team_id, speaker_user_id=None
    )
    assert seen_servers == []
    assert toolset_none.names() == []


def test_merge_interrupt_payloads_and_build_resume_command() -> None:
    single = [
        SimpleNamespace(
            id="int-1",
            value={
                "action_requests": [{"name": "ovo_configure_model", "args": {"a": 1}}],
                "review_configs": [
                    {"action_name": "ovo_configure_model", "allowed_decisions": ["approve"]}
                ],
            },
        )
    ]
    merged_single = _merge_interrupt_payloads(single)
    assert len(merged_single["action_requests"]) == 1
    cmd_single = _build_resume_command(single, [{"type": "approve"}])
    assert cmd_single.resume == {"decisions": [{"type": "approve"}]}

    multi = [
        SimpleNamespace(
            id="int-a",
            value={
                "action_requests": [{"name": "ovo_configure_model", "args": {"m": "a"}}],
                "review_configs": [
                    {"action_name": "ovo_configure_model", "allowed_decisions": ["approve"]}
                ],
            },
        ),
        SimpleNamespace(
            id="int-b",
            value={
                "action_requests": [{"name": "ovo_configure_model", "args": {"m": "b"}}],
                "review_configs": [
                    {"action_name": "ovo_configure_model", "allowed_decisions": ["approve"]}
                ],
            },
        ),
        SimpleNamespace(
            id="int-c",
            value={
                "action_requests": [{"name": "ovo_configure_model", "args": {"m": "c"}}],
                "review_configs": [
                    {"action_name": "ovo_configure_model", "allowed_decisions": ["approve"]}
                ],
            },
        ),
    ]
    merged_multi = _merge_interrupt_payloads(multi)
    assert [a["args"]["m"] for a in merged_multi["action_requests"]] == ["a", "b", "c"]
    cmd_multi = _build_resume_command(
        multi,
        [{"type": "approve"}, {"type": "approve", "message": "go"}],
    )
    assert cmd_multi.resume == {
        "int-a": {"decisions": [{"type": "approve"}]},
        "int-b": {"decisions": [{"type": "approve", "message": "go"}]},
        # Missing decision for the third interrupt must fail closed (reject).
        "int-c": {
            "decisions": [
                {
                    "type": "reject",
                    "message": "No explicit approval decision supplied.",
                }
            ]
        },
    }


async def test_parallel_model_config_interrupts_resume_and_share_ephemeral_secret(
    api_client: httpx.AsyncClient,
    database: Database,
    bus: NatsBus,
    settings: Settings,
) -> None:
    from tests.fake_model import ScriptedModel, final_message, tool_call_message

    tok, user = await register_user(api_client, display_name="BatchModelUser")
    user_id = uuid.UUID(str(user["id"]))
    personal_resp = await api_client.get("/api/v2/teams/me/space", headers=auth_header(tok))
    team_id = uuid.UUID(str(personal_resp.json()["id"]))
    sess_resp = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions",
        headers=auth_header(tok),
        json={"title": "batch"},
    )
    assert sess_resp.status_code == 201, sess_resp.text
    session_id = uuid.UUID(str(sess_resp.json()["id"]))

    model = ScriptedModel(
        responses=[
            tool_call_message("ovo_load_tool_group", {"group": "models"}, call_id="load-1"),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "ovo_configure_model",
                        "args": {
                            "provider": "openai_compatible",
                            "scope": "personal",
                            "name": "BatchA",
                            "base_url": "https://batch.example/v1",
                            "default_model": "model-a",
                        },
                        "id": "cfg-a",
                    },
                    {
                        "name": "ovo_configure_model",
                        "args": {
                            "provider": "openai_compatible",
                            "scope": "personal",
                            "name": "BatchB",
                            "base_url": "https://batch.example/v1",
                            "default_model": "model-b",
                        },
                        "id": "cfg-b",
                    },
                ],
            ),
            final_message("configured both models"),
        ]
    )

    runtime = AgentRuntime(database, bus, settings)
    request = RunRequest(
        team_id=team_id,
        session_id=session_id,
        user_id=user_id,
        content="add both models",
        permission_mode="turbo",
    )
    tools_run = build_self_management_tools(database, settings, team_id=team_id, user_id=user_id)
    outcome = await runtime.run(request, model=model, tools=tools_run)
    assert outcome.interrupted is True
    assert len(outcome.interrupt_payload["action_requests"]) == 2

    pending = await runtime.get_pending_approval(session_id)
    assert pending is not None and len(pending["actions"]) == 2

    tools_resume = build_self_management_tools(
        database,
        settings,
        team_id=team_id,
        user_id=user_id,
        ephemeral_secrets={"api_key": "sk-batch-key-777"},
    )
    resumed = await runtime.resume(
        request,
        model=model,
        decisions=[{"type": "approve"}, {"type": "approve"}],
        tools=tools_resume,
    )
    assert resumed.interrupted is False
    assert "configured both models" in resumed.final_text

    async with database.session() as db:
        rows = (
            await db.execute(
                select(ModelConnection).where(
                    ModelConnection.owner_type == "user",
                    ModelConnection.owner_id == user_id,
                )
            )
        ).scalars().all()
        assert {r.default_model for r in rows} == {"model-a", "model-b"}
        for r in rows:
            assert r.api_key is not None
            assert decrypt_secret(r.api_key, settings) == "sk-batch-key-777"
