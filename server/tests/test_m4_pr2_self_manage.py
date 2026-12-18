"""M4-PR2: `@ovo` server-side self-management tools, RBAC, and audit trail."""

import json
import uuid
from copy import deepcopy
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from openctopus_server.channels.types import ToolProfile
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import WorkspaceError
from openctopus_server.tools.base import ToolContext
from openctopus_server.tools.registry import ToolRegistry
from openctopus_server.tools.self_manage import (
    SELF_MANAGE_TOOL_NAMES,
    build_self_manage_tools,
)
from openctopus_server.workspace.skills import SkillInfo

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _owner_ctx(
    user_id: UUID,
    session_id: UUID,
    *,
    tool_profile: ToolProfile = "owner_full",
    session_scope: str = "personal",
) -> ToolContext:
    return ToolContext(
        user_id=user_id,
        session_id=session_id,
        tool_profile=tool_profile,
        session_scope=session_scope,  # type: ignore[arg-type]
    )


async def _seed_user(pg_engine: AsyncEngine, email: str, *, is_admin: bool = False) -> UUID:
    async with pg_engine.begin() as conn:
        user_id = (
            await conn.execute(
                text(
                    "INSERT INTO users (email, password_hash, name, is_admin) "
                    "VALUES (:email, 'hash', :name, :is_admin) RETURNING id"
                ),
                {"email": email, "name": "OvO Tester", "is_admin": is_admin},
            )
        ).scalar_one()
    return UUID(str(user_id))


async def _seed_personal_session(pg_engine: AsyncEngine, user_id: UUID) -> UUID:
    session_id = uuid.uuid4()
    async with pg_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO sessions (id, scope, user_id, session_key, channel, chat_id) "
                "VALUES (:id, 'personal', :user_id, :key, 'web', :key)"
            ),
            {"id": session_id, "user_id": user_id, "key": f"personal:{user_id}"},
        )
    return session_id


async def _seed_channel_session(
    pg_engine: AsyncEngine, binding_id: UUID | None = None
) -> UUID:
    session_id = uuid.uuid4()
    async with pg_engine.begin() as conn:
        if binding_id is not None:
            await conn.execute(
                text(
                    "INSERT INTO channel_bindings (id, platform, chat_id) "
                    "VALUES (:id, 'discord', :chat_id)"
                ),
                {"id": binding_id, "chat_id": f"group-{binding_id}"},
            )
        await conn.execute(
            text(
                "INSERT INTO sessions (id, scope, user_id, channel_binding_id, session_key, channel, chat_id) "
                "VALUES (:id, 'channel', NULL, :binding_id, :key, 'discord', :key)"
            ),
            {"id": session_id, "binding_id": binding_id, "key": f"discord:{session_id}"},
        )
    return session_id


async def _audit_rows(pg_engine: AsyncEngine) -> list[dict[str, Any]]:
    async with pg_engine.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT actor_kind, action, target_type, target_id, summary, status "
                    "FROM agent_self_audit_logs ORDER BY created_at, id"
                )
            )
        ).all()
    return [dict(row._mapping) for row in rows]


def _workspace_mock() -> Mock:
    workspace = Mock()
    workspace.read_personal_for_prompt = AsyncMock(
        side_effect=WorkspaceError(ErrorCode.WORKSPACE_NOT_FOUND, "missing")
    )
    workspace.list_personal_for_prompt = AsyncMock(
        side_effect=WorkspaceError(ErrorCode.WORKSPACE_NOT_FOUND, "missing")
    )
    workspace.read_with_metadata = AsyncMock()
    workspace.write = AsyncMock()
    workspace.delete_folder = AsyncMock()
    workspace.stat = AsyncMock()
    return workspace


# ---------------------------------------------------------------------------
# ovo_status
# ---------------------------------------------------------------------------


async def test_ovo_status_returns_account_summary_without_secrets(
    pg_engine: AsyncEngine,
) -> None:
    user_id = await _seed_user(pg_engine, "ovo-status@test.com")
    session_id = await _seed_personal_session(pg_engine, user_id)
    workspace = _workspace_mock()
    device_registry = Mock()
    device_registry.is_online = AsyncMock(return_value=False)
    tool = build_self_manage_tools(pg_engine, workspace, device_registry=device_registry)[0]

    result = await tool.execute({}, _owner_ctx(user_id, session_id))

    assert result.is_error is False
    payload = json.loads(result.content)
    assert payload["account"]["email"] == "ovo-status@test.com"
    assert payload["account"]["is_admin"] is False
    assert payload["devices"] == []
    assert payload["skills"]["builtin"] > 0
    assert payload["cron_jobs"] == 0
    assert set(payload["spend_last_7_days"]) == {
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "requests",
    }
    assert "password_hash" not in result.content
    assert "secret" not in result.content.lower()


async def test_ovo_status_lists_paired_devices_online(pg_engine: AsyncEngine) -> None:
    user_id = await _seed_user(pg_engine, "ovo-devices@test.com")
    session_id = await _seed_personal_session(pg_engine, user_id)
    async with pg_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO devices (user_id, name, token_hash, token_hint) "
                "VALUES (:uid, 'laptop', decode(repeat('07', 32), 'hex'), 'hint')"
            ),
            {"uid": user_id},
        )
    workspace = _workspace_mock()
    device_registry = Mock()
    device_registry.is_online = AsyncMock(return_value=True)
    tool = build_self_manage_tools(pg_engine, workspace, device_registry=device_registry)[0]

    result = await tool.execute({}, _owner_ctx(user_id, session_id))

    payload = json.loads(result.content)
    assert payload["devices"] == [{"name": "laptop", "online": True}]


async def test_ovo_status_stranger_in_group_is_denied_and_audited(
    pg_engine: AsyncEngine,
) -> None:
    user_id = await _seed_user(pg_engine, "ovo-stranger@test.com")
    session_id = await _seed_personal_session(pg_engine, user_id)
    tool = build_self_manage_tools(pg_engine, _workspace_mock())[0]

    ctx = _owner_ctx(user_id, session_id, tool_profile="message_only", session_scope="channel")
    result = await tool.execute({}, ctx)

    assert result.is_error is True
    assert result.code is ErrorCode.SELF_MANAGE_PERMISSION_DENIED
    audits = await _audit_rows(pg_engine)
    assert len(audits) == 1
    assert audits[0]["status"] == "denied"
    assert audits[0]["actor_kind"] == "agent"
    assert audits[0]["action"] == "status.read"


async def test_ovo_status_without_invoker_user_denies_without_audit(
    pg_engine: AsyncEngine,
) -> None:
    session_id = await _seed_personal_session(pg_engine, await _seed_user(pg_engine, "ovo-anon@test.com"))
    tool = build_self_manage_tools(pg_engine, _workspace_mock())[0]

    # Runtime may deliver a None invoker (e.g. internal actors without a user).
    ctx = ToolContext(user_id=None, session_id=session_id)  # type: ignore[arg-type]
    result = await tool.execute({}, ctx)

    assert result.is_error is True
    assert result.code is ErrorCode.SELF_MANAGE_PERMISSION_DENIED
    assert await _audit_rows(pg_engine) == []


# ---------------------------------------------------------------------------
# ovo_manage_soul
# ---------------------------------------------------------------------------


async def test_soul_read_missing_and_update_roundtrip(pg_engine: AsyncEngine) -> None:
    user_id = await _seed_user(pg_engine, "ovo-soul@test.com")
    session_id = await _seed_personal_session(pg_engine, user_id)
    workspace = _workspace_mock()
    workspace.read_with_metadata.side_effect = WorkspaceError(
        ErrorCode.WORKSPACE_NOT_FOUND, "missing"
    )
    soul_tool = build_self_manage_tools(pg_engine, workspace)[1]

    missing = await soul_tool.execute({"action": "read"}, _owner_ctx(user_id, session_id))
    assert json.loads(missing.content) == {"exists": False, "content": ""}

    stored = Mock()
    stored.data = b"# Persona\nBe helpful."
    workspace.read_with_metadata = AsyncMock(return_value=stored)
    read = await soul_tool.execute({"action": "read"}, _owner_ctx(user_id, session_id))
    assert json.loads(read.content)["content"] == "# Persona\nBe helpful."

    updated = await soul_tool.execute(
        {"action": "update", "content": "# Persona v2\nBe concise."},
        _owner_ctx(user_id, session_id),
    )
    assert json.loads(updated.content) == {"updated": True, "characters": 24}
    write_call = workspace.write.await_args
    assert write_call.kwargs["path"] == "SOUL.md"
    assert write_call.kwargs["data"] == b"# Persona v2\nBe concise."

    audits = await _audit_rows(pg_engine)
    assert len(audits) == 1
    assert audits[0]["action"] == "soul.update"
    assert audits[0]["status"] == "ok"
    assert audits[0]["target_type"] == "soul"


async def test_soul_update_denied_for_message_only_and_audited(
    pg_engine: AsyncEngine,
) -> None:
    user_id = await _seed_user(pg_engine, "ovo-soul-denied@test.com")
    session_id = await _seed_personal_session(pg_engine, user_id)
    soul_tool = build_self_manage_tools(pg_engine, _workspace_mock())[1]

    ctx = _owner_ctx(user_id, session_id, tool_profile="message_only", session_scope="channel")
    result = await soul_tool.execute(
        {"action": "update", "content": "x"}, ctx
    )

    assert result.is_error is True
    assert result.code is ErrorCode.SELF_MANAGE_PERMISSION_DENIED
    audits = await _audit_rows(pg_engine)
    assert len(audits) == 1
    assert audits[0]["status"] == "denied"
    assert audits[0]["action"] == "soul.update"


# ---------------------------------------------------------------------------
# ovo_manage_skill
# ---------------------------------------------------------------------------


async def test_skill_list_read_upsert_delete_flow(pg_engine: AsyncEngine, monkeypatch) -> None:
    import openctopus_server.tools.self_manage as self_manage_module

    user_id = await _seed_user(pg_engine, "ovo-skills@test.com")
    session_id = await _seed_personal_session(pg_engine, user_id)
    workspace = _workspace_mock()
    skill_info = SkillInfo(
        name="demo-skill",
        description="A demo skill",
        always_on=False,
        body="Do things.",
        path="skills/demo-skill/SKILL.md",
        origin="personal",
        group=None,
    )
    monkeypatch.setattr(
        self_manage_module, "_load_skills", AsyncMock(return_value=[skill_info])
    )
    skill_tool = build_self_manage_tools(pg_engine, workspace)[2]
    ctx = _owner_ctx(user_id, session_id)

    listed = await skill_tool.execute({"action": "list"}, ctx)
    skills = json.loads(listed.content)["skills"]
    assert skills == [
        {
            "name": "demo-skill",
            "description": "A demo skill",
            "group": "general",
            "always_on": False,
        }
    ]

    stored = Mock()
    stored.data = (
        b"---\nname: demo-skill\ndescription: A demo skill\nalways_on: false\n---\nDo things."
    )
    workspace.read_with_metadata = AsyncMock(return_value=stored)
    read = await skill_tool.execute({"action": "read", "name": "demo-skill"}, ctx)
    assert json.loads(read.content)["name"] == "demo-skill"

    upserted = await skill_tool.execute(
        {
            "action": "upsert",
            "name": "demo-skill",
            "description": "Updated demo",
            "group": "research",
            "always_on": True,
            "body": "Do better things.",
        },
        ctx,
    )
    assert json.loads(upserted.content) == {"upserted": True, "name": "demo-skill"}
    assert workspace.write.await_args.kwargs["path"] == "skills/demo-skill/SKILL.md"

    # Delete without confirm is intercepted and audited as denied.
    no_confirm = await skill_tool.execute({"action": "delete", "name": "demo-skill"}, ctx)
    assert no_confirm.is_error is True
    assert no_confirm.code is ErrorCode.SELF_MANAGE_PERMISSION_DENIED
    workspace.delete_folder.assert_not_called()

    deleted = await skill_tool.execute(
        {"action": "delete", "name": "demo-skill", "confirm": True}, ctx
    )
    assert json.loads(deleted.content) == {"deleted": True, "name": "demo-skill"}
    assert workspace.delete_folder.await_args.kwargs["path"] == "skills/demo-skill"

    audits = await _audit_rows(pg_engine)
    assert sorted((row["action"], row["status"]) for row in audits) == [
        ("skill.delete", "denied"),
        ("skill.delete", "ok"),
        ("skill.upsert", "ok"),
    ]
    denied_rows = [row for row in audits if row["status"] == "denied"]
    assert len(denied_rows) == 1
    assert "confirm=true" in denied_rows[0]["summary"]


# ---------------------------------------------------------------------------
# ovo_manage_plugin
# ---------------------------------------------------------------------------


async def test_plugin_catalog_list_and_set_enabled(pg_engine: AsyncEngine) -> None:
    user_id = await _seed_user(pg_engine, "ovo-plugins@test.com")
    session_id = await _seed_personal_session(pg_engine, user_id)
    plugin_tool = build_self_manage_tools(pg_engine, _workspace_mock())[3]
    ctx = _owner_ctx(user_id, session_id)

    catalog = await plugin_tool.execute({"action": "catalog"}, ctx)
    assert catalog.is_error is False
    plugins = json.loads(catalog.content)["plugins"]
    assert plugins
    assert all("options" not in item for item in plugins)
    assert "api_key" not in catalog.content

    listing = await plugin_tool.execute({"action": "list"}, ctx)
    assert listing.is_error is False
    assert "enabled_plugins" in json.loads(listing.content)

    enabled = await plugin_tool.execute(
        {"action": "set_enabled", "plugin_id": "exa", "enabled": True}, ctx
    )
    assert enabled.is_error is False
    assert json.loads(enabled.content)["enabled"] is True

    disabled = await plugin_tool.execute(
        {"action": "set_enabled", "plugin_id": "exa", "enabled": False}, ctx
    )
    assert json.loads(disabled.content)["status"] == "disabled"

    audits = await _audit_rows(pg_engine)
    assert len(audits) == 2
    assert {row["action"] for row in audits} == {"plugin.enable", "plugin.disable"}
    assert all(row["status"] == "ok" for row in audits)


async def test_plugin_delete_requires_confirm_and_audits(pg_engine: AsyncEngine) -> None:
    user_id = await _seed_user(pg_engine, "ovo-plugin-del@test.com")
    session_id = await _seed_personal_session(pg_engine, user_id)
    plugin_tool = build_self_manage_tools(pg_engine, _workspace_mock())[3]
    ctx = _owner_ctx(user_id, session_id)

    denied = await plugin_tool.execute({"action": "delete", "plugin_id": "exa"}, ctx)
    assert denied.is_error is True
    assert denied.code is ErrorCode.SELF_MANAGE_PERMISSION_DENIED

    deleted = await plugin_tool.execute(
        {"action": "delete", "plugin_id": "exa", "confirm": True}, ctx
    )
    assert json.loads(deleted.content) == {"deleted": True, "plugin_id": "exa"}

    audits = await _audit_rows(pg_engine)
    assert len(audits) == 2
    assert {row["action"] for row in audits} == {"mcp.delete", "plugin.delete"}
    assert sum(1 for row in audits if row["status"] == "denied") == 1
    assert sum(1 for row in audits if row["status"] == "ok") == 1


async def test_plugin_enable_oauth_returns_login_link(pg_engine: AsyncEngine) -> None:
    user_id = await _seed_user(pg_engine, "ovo-oauth@test.com")
    session_id = await _seed_personal_session(pg_engine, user_id)

    manager = Mock()
    manager.authorize = AsyncMock(return_value=uuid.uuid4())

    async def view(attempt_id: UUID, user: Any, browser_token: str) -> dict[str, Any]:
        del attempt_id, user, browser_token
        return {"id": "attempt", "kind": "oauth", "url": "https://login.example/authorize?state=x"}

    manager.authorization_view = AsyncMock(side_effect=view)

    plugin_tool = build_self_manage_tools(
        pg_engine, _workspace_mock(), connection_manager_provider=lambda: manager
    )[3]
    result = await plugin_tool.execute(
        {"action": "enable_oauth", "plugin_id": "google_workspace"}, _owner_ctx(user_id, session_id)
    )

    assert result.is_error is False
    payload = json.loads(result.content)
    assert payload["requires_login"] is True
    assert payload["authorization_url"] == "https://login.example/authorize?state=x"
    audits = await _audit_rows(pg_engine)
    assert len(audits) == 1
    assert audits[0]["action"] == "plugin.enable"
    assert audits[0]["status"] == "ok"


# ---------------------------------------------------------------------------
# ovo_manage_channel_binding
# ---------------------------------------------------------------------------


async def test_channel_binding_list_and_admin_policy_update(
    pg_engine: AsyncEngine,
) -> None:
    binding_id = uuid.uuid4()
    user_id = await _seed_user(pg_engine, "ovo-binding@test.com", is_admin=True)
    session_id = await _seed_personal_session(pg_engine, user_id)
    async with pg_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO channel_bindings (id, platform, chat_id, group_mode) "
                "VALUES (:id, 'discord', 'group-1', 'mention')"
            ),
            {"id": binding_id},
        )
    binding_tool = build_self_manage_tools(pg_engine, _workspace_mock())[4]
    ctx = _owner_ctx(user_id, session_id)

    listed = await binding_tool.execute({"action": "list"}, ctx)
    bindings = json.loads(listed.content)["bindings"]
    assert len(bindings) == 1
    assert bindings[0]["group_mode"] == "mention"
    assert bindings[0]["can_manage"] is True

    updated = await binding_tool.execute(
        {
            "action": "update_group_policy",
            "binding_id": str(binding_id),
            "group_mode": "all",
            "group_reply_guidance": "Answer briefly.",
        },
        ctx,
    )
    assert json.loads(updated.content)["group_mode"] == "all"

    async with pg_engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT group_mode, group_reply_guidance FROM channel_bindings WHERE id = :id"),
                {"id": binding_id},
            )
        ).one()
    assert row.group_mode == "all"
    assert row.group_reply_guidance == "Answer briefly."

    audits = await _audit_rows(pg_engine)
    assert len(audits) == 1
    assert audits[0]["action"] == "channel.update"
    assert audits[0]["status"] == "ok"


async def test_channel_binding_update_denied_for_non_admin(
    pg_engine: AsyncEngine,
) -> None:
    binding_id = uuid.uuid4()
    user_id = await _seed_user(pg_engine, "ovo-binding-plain@test.com")
    session_id = await _seed_personal_session(pg_engine, user_id)
    async with pg_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO channel_bindings (id, platform, chat_id, group_mode) "
                "VALUES (:id, 'discord', 'group-2', 'mention')"
            ),
            {"id": binding_id},
        )
    binding_tool = build_self_manage_tools(pg_engine, _workspace_mock())[4]
    result = await binding_tool.execute(
        {"action": "update_group_policy", "binding_id": str(binding_id), "group_mode": "all"},
        _owner_ctx(user_id, session_id),
    )

    assert result.is_error is True
    assert result.code is ErrorCode.SELF_MANAGE_PERMISSION_DENIED
    audits = await _audit_rows(pg_engine)
    assert len(audits) == 1
    assert audits[0]["status"] == "denied"
    assert audits[0]["action"] == "channel.update"


# ---------------------------------------------------------------------------
# Admin tools
# ---------------------------------------------------------------------------


async def test_admin_status_requires_admin_and_personal_session(
    pg_engine: AsyncEngine,
) -> None:
    plain_id = await _seed_user(pg_engine, "ovo-admin-plain@test.com")
    plain_session = await _seed_personal_session(pg_engine, plain_id)
    admin_id = await _seed_user(pg_engine, "ovo-admin@test.com", is_admin=True)
    admin_session = await _seed_personal_session(pg_engine, admin_id)
    channel_session = await _seed_channel_session(pg_engine)

    admission = Mock()
    admission.active_sessions = 2
    admin_tool = build_self_manage_tools(
        pg_engine, _workspace_mock(), browser_admission_provider=lambda: admission
    )[5]

    plain = await admin_tool.execute({}, _owner_ctx(plain_id, plain_session))
    assert plain.is_error is True
    assert plain.code is ErrorCode.SELF_MANAGE_PERMISSION_DENIED

    in_group = await admin_tool.execute(
        {}, _owner_ctx(admin_id, channel_session, session_scope="channel")
    )
    assert in_group.is_error is True

    ok = await admin_tool.execute({}, _owner_ctx(admin_id, admin_session))
    assert ok.is_error is False
    payload = json.loads(ok.content)
    assert payload["health"]["database"] == "ok"
    assert payload["browser_active_sessions"] == 2
    assert payload["user_count"] == 2
    assert set(payload["channels"]) == {"discord", "telegram", "slack", "wecom"}
    assert "safety" in payload
    assert "api_key" not in ok.content

    audits = await _audit_rows(pg_engine)
    assert len(audits) == 2
    assert all(row["status"] == "denied" for row in audits)


async def test_admin_update_safety_requires_confirm_and_audits(
    pg_engine: AsyncEngine,
) -> None:
    admin_id = await _seed_user(pg_engine, "ovo-safety@test.com", is_admin=True)
    admin_session = await _seed_personal_session(pg_engine, admin_id)
    safety_tool = build_self_manage_tools(pg_engine, _workspace_mock())[6]
    ctx = _owner_ctx(admin_id, admin_session)

    no_confirm = await safety_tool.execute({"browser_enabled": False}, ctx)
    assert no_confirm.is_error is True
    assert no_confirm.code is ErrorCode.SELF_MANAGE_PERMISSION_DENIED

    no_fields = await safety_tool.execute({"confirm": True}, ctx)
    assert no_fields.is_error is True

    updated = await safety_tool.execute(
        {"browser_enabled": False, "confirm": True}, ctx
    )
    assert updated.is_error is False
    assert json.loads(updated.content)["updated"] == {"browser_enabled": False}

    async with pg_engine.connect() as conn:
        result = await conn.execute(
            text("SELECT value FROM system_config WHERE key = 'browser_enabled'")
        )
        value = result.scalar_one()
    assert value is False

    audits = await _audit_rows(pg_engine)
    assert len(audits) == 2
    assert audits[0]["status"] == "denied"
    assert audits[1]["status"] == "ok"
    assert audits[1]["action"] == "admin.safety.update"


# ---------------------------------------------------------------------------
# Registry projection and mention wiring
# ---------------------------------------------------------------------------


def test_registry_projects_ovo_tools_only_when_enabled(pg_engine: AsyncEngine) -> None:
    registry = ToolRegistry(build_self_manage_tools(pg_engine, _workspace_mock()))

    all_schemas = registry.get_tool_schemas(tool_profile="owner_full")
    assert {schema["name"] for schema in all_schemas} == set(SELF_MANAGE_TOOL_NAMES)

    hidden = registry.get_tool_schemas(
        tool_profile="owner_full", disabled_tools=SELF_MANAGE_TOOL_NAMES
    )
    assert hidden == []

    message_only = registry.get_tool_schemas(tool_profile="message_only")
    assert message_only == []


def test_ovo_mention_is_extracted_as_capability() -> None:
    from openctopus_server.tools.mcp_discovery import extract_capability_mentions

    assert extract_capability_mentions(["@ovo status please"]) == ("ovo",)
    assert extract_capability_mentions(["hello @browser and @ovo"]) == ("browser", "ovo")
    assert extract_capability_mentions(["email me@example.com"]) == ()


# ---------------------------------------------------------------------------
# API integration: capabilities discovery + end-to-end @ovo turn
# ---------------------------------------------------------------------------


async def test_capabilities_endpoint_exposes_ovo(async_client) -> None:
    await async_client.post(
        "/api/auth/register",
        json={"email": "cap-ovo@test.com", "password": "testpassword", "name": "Cap"},
    )
    response = await async_client.get("/api/capabilities")
    assert response.status_code == 200
    items = response.json()
    ovo_items = [item for item in items if item["handle"] == "ovo"]
    assert len(ovo_items) == 1
    assert ovo_items[0]["kind"] == "self"
    assert ovo_items[0]["title"]
    assert ovo_items[0]["description"]


# ---------------------------------------------------------------------------
# End-to-end: an `@ovo` mention loads the self-management tools for the turn
# ---------------------------------------------------------------------------


async def _configure_fake_provider(pg_engine: AsyncEngine) -> None:
    async with pg_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO system_config (key, value) VALUES "
                "('llm_endpoint', '\"http://fake.test\"'), "
                "('llm_api_key', '\"fake-key\"'), "
                "('llm_model', '\"fake-model\"') "
                "ON CONFLICT (key) DO NOTHING"
            )
        )


def _tool_names(tools: Any) -> set[str]:
    names: set[str] = set()
    for tool in tools or ():
        if isinstance(tool, dict) and isinstance(tool.get("name"), str):
            names.add(tool["name"])
    return names


async def test_ovo_mention_projects_self_management_tools_end_to_end(
    user_client, pg_engine: AsyncEngine, test_app
) -> None:
    from native_provider_fixture import NativeProviderFixture

    from openctopus_server.chat.runner import ChatRuntime
    from openctopus_server.provider.runtime import ProviderResult, provider_fingerprint

    await _configure_fake_provider(pg_engine)
    session_id = uuid.uuid4()
    async with pg_engine.begin() as conn:
        user_row_id = (
            await conn.execute(
                text("SELECT id FROM users WHERE email = 'user@test.com'")
            )
        ).scalar_one()
        await conn.execute(
            text(
                "INSERT INTO sessions (id, scope, user_id, session_key, channel, chat_id, title) "
                "VALUES (:id, 'personal', :user_id, :key, 'web', :chat_id, 'New chat')"
            ),
            {"id": session_id, "user_id": user_row_id, "key": f"web:{session_id}", "chat_id": str(session_id)},
        )

    steps: list[list[dict[str, Any]]] = [
        [
            {
                "type": "tool_use",
                "id": "ovo-1",
                "name": "ovo_manage_soul",
                "input": {"action": "update", "content": "# Updated persona\nBe concise."},
            }
        ],
        [{"type": "text", "text": "done"}],
    ]

    class _ScriptedProvider(NativeProviderFixture):
        async def stream_turn(self, **kwargs: Any) -> ProviderResult:
            calls.append({"system": kwargs["system"], "tools": deepcopy(kwargs["tools"])})
            return ProviderResult(
                content=steps.pop(0), fingerprint=provider_fingerprint(kwargs["config"])
            )

        async def estimate_tokens(self, **kwargs: Any) -> int:
            del kwargs
            return 1

        async def close(self) -> None:
            return None

    calls: list[dict[str, Any]] = []
    provider = _ScriptedProvider()
    workspace = _workspace_mock()

    async def estimate_tokens(**kwargs: Any) -> int:
        return await provider.estimate_tokens(**kwargs)

    runtime = ChatRuntime(
        pg_engine,
        provider_factory=lambda config: provider,
        tool_registry=ToolRegistry(build_self_manage_tools(pg_engine, workspace)),
        workspace_service=workspace,
        request_token_estimator=estimate_tokens,
    )
    test_app.state.chat_runtime = runtime

    try:
        response = await user_client.post(
            f"/api/sessions/{session_id}/messages",
            json={"content": [{"type": "text", "text": "@ovo update my soul"}], "attachments": []},
        )
        assert response.status_code == 200

        assert "ovo_manage_soul" in _tool_names(calls[0]["tools"])
        assert "Explicit @Capability Request" in calls[0]["system"]
        write_call = workspace.write.await_args
        assert write_call is not None
        assert write_call.kwargs["path"] == "SOUL.md"

        audits = await _audit_rows(pg_engine)
        assert len(audits) == 1
        assert audits[0]["action"] == "soul.update"
        assert audits[0]["status"] == "ok"
        assert audits[0]["actor_kind"] == "agent"
    finally:
        await runtime.close()


async def test_plain_turn_hides_self_management_tools(
    user_client, pg_engine: AsyncEngine, test_app
) -> None:
    from native_provider_fixture import NativeProviderFixture

    from openctopus_server.chat.runner import ChatRuntime
    from openctopus_server.provider.runtime import ProviderResult, provider_fingerprint

    await _configure_fake_provider(pg_engine)
    session_id = uuid.uuid4()
    async with pg_engine.begin() as conn:
        user_row_id = (
            await conn.execute(
                text("SELECT id FROM users WHERE email = 'user@test.com'")
            )
        ).scalar_one()
        await conn.execute(
            text(
                "INSERT INTO sessions (id, scope, user_id, session_key, channel, chat_id, title) "
                "VALUES (:id, 'personal', :user_id, :key, 'web', :chat_id, 'New chat')"
            ),
            {"id": session_id, "user_id": user_row_id, "key": f"web:{session_id}", "chat_id": str(session_id)},
        )

    calls: list[dict[str, Any]] = []

    class _ScriptedProvider(NativeProviderFixture):
        async def stream_turn(self, **kwargs: Any) -> ProviderResult:
            calls.append(deepcopy(kwargs))
            return ProviderResult(
                content=[{"type": "text", "text": "hello!"}],
                fingerprint=provider_fingerprint(kwargs["config"]),
            )

        async def estimate_tokens(self, **kwargs: Any) -> int:
            del kwargs
            return 1

        async def close(self) -> None:
            return None

    provider = _ScriptedProvider()
    workspace = _workspace_mock()

    async def estimate_tokens(**kwargs: Any) -> int:
        return await provider.estimate_tokens(**kwargs)

    runtime = ChatRuntime(
        pg_engine,
        provider_factory=lambda config: provider,
        tool_registry=ToolRegistry(build_self_manage_tools(pg_engine, workspace)),
        workspace_service=workspace,
        request_token_estimator=estimate_tokens,
    )
    test_app.state.chat_runtime = runtime

    try:
        response = await user_client.post(
            f"/api/sessions/{session_id}/messages",
            json={"content": [{"type": "text", "text": "hello there"}], "attachments": []},
        )
        assert response.status_code == 200
        tool_names = _tool_names(calls[0].get("tools"))
        assert not tool_names & set(SELF_MANAGE_TOOL_NAMES)
        assert await _audit_rows(pg_engine) == []
    finally:
        await runtime.close()
