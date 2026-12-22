"""Tests for Step 7 parity, memory wiring, SOUL.md user-only rule, and self-mgmt tools."""

from __future__ import annotations

import json
import uuid

import httpx

from ovo_server.agent.runtime import SENSITIVE_TOOL_NAMES, AgentRuntime, RunRequest
from ovo_server.agent.skills_loader import build_self_management_tools
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.embeddings import get_embedder
from ovo_server.core.nats import NatsBus
from ovo_server.services import memory_service
from ovo_server.services.agent_tools import build_builtin_agent_tools
from tests.conftest import auth_header, register_user, unique_name


async def _create_org(client: httpx.AsyncClient, token: str, name: str) -> str:
    resp = await client.post("/api/v2/teams", headers=auth_header(token), json={"name": name})
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


def _tool_by_name(tools: list[object], name: str) -> object:
    for item in tools:
        if getattr(item, "name", None) == name:
            return item
    raise AssertionError(f"tool {name!r} not found")


async def test_removed_legacy_routes_return_404(api_client: httpx.AsyncClient) -> None:
    token, _ = await register_user(api_client)
    trial_get = await api_client.get("/api/v2/instance/trial-policy", headers=auth_header(token))
    assert trial_get.status_code == 404
    me_mem = await api_client.get(
        "/api/v2/me/memory/search", params={"q": "x"}, headers=auth_header(token)
    )
    assert me_mem.status_code == 404


async def test_runtime_injects_memory_respecting_group_isolation(
    api_client: httpx.AsyncClient, database: Database, bus: NatsBus, settings: Settings
) -> None:
    token, user = await register_user(api_client, display_name="MemCtxUser")
    user_id = uuid.UUID(str(user["id"]))
    org_id = uuid.UUID(await _create_org(api_client, token, unique_name("MemCtxOrg")))
    embedder = get_embedder(settings)

    async with database.session() as db:
        await memory_service.put_personal_document(
            db, embedder, user_id=user_id, document_key="SOUL.md", content="SECRET_SOUL_TOKEN"
        )
        await memory_service.put_personal_document(
            db, embedder, user_id=user_id, document_key="MEMORY.md", content="SECRET_PERSONAL_MEM"
        )
        await memory_service.put_document(
            db,
            embedder,
            team_id=org_id,
            user_id=user_id,
            document_key="MEMORY.md",
            content="SHARED_ORG_MEM",
            scope=memory_service.SCOPE_ORG,
        )
        await db.commit()

    runtime = AgentRuntime(database, bus, settings)
    dm_prompt, _, _ = await runtime._build_run_extras(
        RunRequest(
            team_id=org_id,
            session_id=uuid.uuid4(),
            user_id=user_id,
            content="hi",
            is_group=False,
        )
    )
    assert dm_prompt is not None
    assert "SECRET_SOUL_TOKEN" in dm_prompt
    assert "SECRET_PERSONAL_MEM" in dm_prompt
    assert "SHARED_ORG_MEM" in dm_prompt

    grp_prompt, _, _ = await runtime._build_run_extras(
        RunRequest(
            team_id=org_id,
            session_id=uuid.uuid4(),
            user_id=user_id,
            content="hi",
            is_group=True,
        )
    )
    assert grp_prompt is not None
    assert "SECRET_SOUL_TOKEN" not in grp_prompt
    assert "SECRET_PERSONAL_MEM" not in grp_prompt
    assert memory_service.DEFAULT_EMPTY_MEMORY_PROMPT not in grp_prompt
    assert "SHARED_ORG_MEM" in grp_prompt


async def test_empty_personal_memory_injects_default_prompt_only_outside_groups(
    api_client: httpx.AsyncClient, database: Database, bus: NatsBus, settings: Settings
) -> None:
    token, user = await register_user(api_client, display_name="EmptyMemUser")
    user_id = uuid.UUID(str(user["id"]))
    org_id = uuid.UUID(await _create_org(api_client, token, unique_name("EmptyMemOrg")))

    async with database.session() as db:
        dm_ctx = await memory_service.build_invoker_memory_context(
            db, user_id=user_id, team_id=org_id, is_group=False
        )
        assert memory_service.DEFAULT_EMPTY_MEMORY_PROMPT in dm_ctx

        grp_ctx = await memory_service.build_invoker_memory_context(
            db, user_id=user_id, team_id=org_id, is_group=True
        )
        assert memory_service.DEFAULT_EMPTY_MEMORY_PROMPT not in grp_ctx

        embedder = get_embedder(settings)
        await memory_service.put_personal_document(
            db,
            embedder,
            user_id=user_id,
            document_key="MEMORY.md",
            content="User prefers concise Chinese updates.",
        )
        await db.commit()

        saved_ctx = await memory_service.build_invoker_memory_context(
            db, user_id=user_id, team_id=org_id, is_group=False
        )
        assert "User prefers concise Chinese updates." in saved_ctx
        assert memory_service.DEFAULT_EMPTY_MEMORY_PROMPT not in saved_ctx


async def test_builtin_memory_tools_and_soul_md_user_only(
    api_client: httpx.AsyncClient, database: Database, bus: NatsBus, settings: Settings
) -> None:
    token, user = await register_user(api_client, display_name="MemToolUser")
    user_id = uuid.UUID(str(user["id"]))
    org_id = uuid.UUID(await _create_org(api_client, token, unique_name("MemToolOrg")))
    embedder = get_embedder(settings)

    async with database.session() as db:
        await memory_service.put_personal_document(
            db, embedder, user_id=user_id, document_key="SOUL.md", content="ORIGINAL_USER_SOUL"
        )
        await db.commit()

    dm_tools = build_builtin_agent_tools(
        database, bus, settings, team_id=org_id, user_id=user_id, is_group=False
    )
    grp_tools = build_builtin_agent_tools(
        database, bus, settings, team_id=org_id, user_id=user_id, is_group=True
    )

    update_doc = _tool_by_name(dm_tools, "memory_update_doc")
    save_mem = _tool_by_name(dm_tools, "memory_save")
    search_mem = _tool_by_name(dm_tools, "memory_search")

    # SOUL.md is strictly user-only: agent MUST be blocked.
    soul_attempt = json.loads(
        await update_doc.ainvoke(  # type: ignore[attr-defined]
            {"document_key": "SOUL.md", "content": "HIJACKED", "scope": "personal"}
        )
    )
    assert soul_attempt["error"] == "soul_md_is_user_only"

    async with database.session() as db:
        soul_doc = await memory_service.get_personal_document(
            db, user_id=user_id, document_key="SOUL.md"
        )
        assert soul_doc is not None
        assert soul_doc.content == "ORIGINAL_USER_SOUL"

    # Personal MEMORY.md update + note save + search work in DM.
    mem_upd = json.loads(
        await update_doc.ainvoke(  # type: ignore[attr-defined]
            {"document_key": "MEMORY.md", "content": "Prefers concise replies", "scope": "personal"}
        )
    )
    assert mem_upd["updated"] is True and mem_upd["version"] == 1

    saved_personal = json.loads(
        await save_mem.ainvoke(  # type: ignore[attr-defined]
            {"content": "private-orchid-777", "scope": "personal"}
        )
    )
    assert saved_personal["saved"] is True

    dm_hits = json.loads(
        await search_mem.ainvoke({"query": "private-orchid-777"})  # type: ignore[attr-defined]
    )
    assert any("private-orchid-777" in h["content"] for h in dm_hits)

    # Group chat blocks personal writes and hides personal search results.
    grp_save = _tool_by_name(grp_tools, "memory_save")
    grp_update = _tool_by_name(grp_tools, "memory_update_doc")
    grp_search = _tool_by_name(grp_tools, "memory_search")

    blocked_save = json.loads(
        await grp_save.ainvoke(  # type: ignore[attr-defined]
            {"content": "should-fail", "scope": "personal"}
        )
    )
    assert blocked_save["error"] == "personal_memory_blocked_in_group_chat"

    blocked_upd = json.loads(
        await grp_update.ainvoke(  # type: ignore[attr-defined]
            {"document_key": "MEMORY.md", "content": "should-fail", "scope": "personal"}
        )
    )
    assert blocked_upd["error"] == "personal_memory_blocked_in_group_chat"

    grp_hits = json.loads(
        await grp_search.ainvoke({"query": "private-orchid-777"})  # type: ignore[attr-defined]
    )
    assert all("private-orchid-777" not in h["content"] for h in grp_hits)


async def test_self_mgmt_share_workspace_and_join_org(
    api_client: httpx.AsyncClient, database: Database, settings: Settings
) -> None:
    assert "ovo_share_workspace" in SENSITIVE_TOOL_NAMES
    assert "ovo_join_org" in SENSITIVE_TOOL_NAMES

    tok_a, user_a = await register_user(api_client, display_name="OwnerA")
    _, user_b = await register_user(api_client, display_name="MemberB")
    user_a_id = uuid.UUID(str(user_a["id"]))
    org_id = await _create_org(api_client, tok_a, unique_name("SelfMgmtOrg"))

    ws_resp = await api_client.post(
        "/api/v2/workspaces",
        headers=auth_header(tok_a),
        json={"name": "project-alpha"},
    )
    assert ws_resp.status_code == 201, ws_resp.text
    ws_id = ws_resp.json()["id"]

    inv_resp = await api_client.post(
        f"/api/v2/teams/{org_id}/invites",
        headers=auth_header(tok_a),
        json={"role": "member"},
    )
    assert inv_resp.status_code == 201, inv_resp.text
    invite_code = inv_resp.json()["code"]

    tools_a = build_self_management_tools(
        database, settings, team_id=uuid.UUID(org_id), user_id=user_a_id
    )
    share_ws = _tool_by_name(tools_a, "ovo_share_workspace")
    list_cfg = _tool_by_name(tools_a, "ovo_list_self_config")

    listed_ws = json.loads(
        await list_cfg.ainvoke({"kind": "workspaces"})  # type: ignore[attr-defined]
    )
    assert any(w["id"] == ws_id for w in listed_ws)

    shared_user = json.loads(
        await share_ws.ainvoke(  # type: ignore[attr-defined]
            {
                "workspace": "project-alpha",
                "target": user_b["email"],
                "grantee_type": "user",
                "role": "editor",
            }
        )
    )
    assert shared_user["shared"] is True and shared_user["role"] == "editor"

    shared_org = json.loads(
        await share_ws.ainvoke(  # type: ignore[attr-defined]
            {
                "workspace": ws_id,
                "target": org_id,
                "grantee_type": "org",
                "role": "viewer",
            }
        )
    )
    assert shared_org["shared"] is True and shared_org["role"] == "viewer"

    user_b_id = uuid.UUID(str(user_b["id"]))
    tools_b = build_self_management_tools(
        database, settings, team_id=uuid.UUID(org_id), user_id=user_b_id
    )
    join_org = _tool_by_name(tools_b, "ovo_join_org")
    joined = json.loads(
        await join_org.ainvoke({"invite_code": invite_code})  # type: ignore[attr-defined]
    )
    assert joined["joined"] is True and joined["team_id"] == org_id


async def test_workspace_email_share_transfer_and_webhook_json_patch(
    api_client: httpx.AsyncClient,
) -> None:
    tok_a, _ = await register_user(api_client, display_name="EmailOwner")
    tok_b, user_b = await register_user(api_client, display_name="EmailTarget")
    org_id = await _create_org(api_client, tok_a, unique_name("HookPatchOrg"))

    ws_resp = await api_client.post(
        "/api/v2/workspaces",
        headers=auth_header(tok_a),
        json={"name": "email-ws"},
    )
    assert ws_resp.status_code == 201
    ws_id = ws_resp.json()["id"]

    share_resp = await api_client.post(
        f"/api/v2/workspaces/{ws_id}/shares",
        headers=auth_header(tok_a),
        json={"grantee_type": "user", "grantee_email": user_b["email"], "role": "viewer"},
    )
    assert share_resp.status_code == 201, share_resp.text

    xfer_resp = await api_client.post(
        f"/api/v2/workspaces/{ws_id}/transfer",
        headers=auth_header(tok_a),
        json={"new_owner_email": user_b["email"]},
    )
    assert xfer_resp.status_code == 200, xfer_resp.text
    assert xfer_resp.json()["owner_user_id"] == user_b["id"]

    # New owner can delete workspace.
    del_resp = await api_client.delete(
        f"/api/v2/workspaces/{ws_id}", headers=auth_header(tok_b)
    )
    assert del_resp.status_code == 204

    hook_resp = await api_client.post(
        f"/api/v2/teams/{org_id}/webhooks",
        headers=auth_header(tok_a),
        json={"name": "CI Hook", "events": ["push"]},
    )
    assert hook_resp.status_code == 201
    hook_id = hook_resp.json()["id"]

    patch_resp = await api_client.patch(
        f"/api/v2/teams/{org_id}/webhooks/{hook_id}",
        headers=auth_header(tok_a),
        json={"name": "Deploy Hook", "events": ["release", "tag"], "enabled": False},
    )
    assert patch_resp.status_code == 200, patch_resp.text
    data = patch_resp.json()
    assert data["name"] == "Deploy Hook"
    assert data["events"] == ["release", "tag"]
    assert data["enabled"] is False
