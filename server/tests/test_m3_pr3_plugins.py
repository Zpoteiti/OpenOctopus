"""M3-PR3 tests for the built-in plugin catalog and native plugins."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import UUID

import pytest
from pydantic_ai import Agent
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openctopus_server.db.models import McpConnection, PluginInstallation, SystemConfig, User
from openctopus_server.plugins.catalog import (
    GUARDRAIL_PLUGINS,
    NATIVE_PLUGINS,
    PLUGIN_CATALOG,
    get_plugin_spec,
)
from openctopus_server.plugins.native import (
    NATIVE_MENTION_PLUGINS,
    defender_installed,
    resolve_prompt_injection_defender,
    resolve_spend_limits,
)
from openctopus_server.services import mcp_connections as store
from openctopus_server.services import plugins as plugin_service


async def _user(db: AsyncSession, email: str) -> User:
    row = await db.scalar(select(User).where(User.email == email))
    assert row is not None
    return row


@pytest.fixture(autouse=True)
def _mcp_secret_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Plugin credential encryption needs the 32-byte AES-GCM key, like MCP grants."""
    import base64

    from openctopus_server.config import get_settings

    monkeypatch.setenv("OPENOCTOPUS_MCP_SECRET_KEY", base64.b64encode(b"p" * 32).decode())
    get_settings.cache_clear()


async def _register(client, email: str, *, admin: bool = False) -> None:
    payload: dict[str, object] = {
        "email": email,
        "password": "testpassword",
        "name": email.split("@")[0],
    }
    if admin:
        payload["admin_token"] = "dev-admin-token"
    response = await client.post("/api/auth/register", json=payload)
    assert response.status_code in {200, 201}, response.text
    await _login(client, email)


async def _login(client, email: str) -> None:
    response = await client.post(
        "/api/auth/login", json={"email": email, "password": "testpassword"}
    )
    assert response.status_code == 200, response.text


def test_catalog_contains_all_builtin_plugins() -> None:
    plugin_ids = {spec.plugin_id for spec in PLUGIN_CATALOG}
    assert plugin_ids == {
        "google_workspace",
        "github",
        "notion",
        "linear",
        "slack_mcp",
        "posthog",
        "day_ai",
        "grain",
        "pylon",
        "ordinal",
        "logfire",
        "browser",
        "exa",
        "youdotcom",
        "planning",
        "prompt_injection_defender",
        "spend_limits",
    }
    assert NATIVE_PLUGINS == {"browser", "exa", "youdotcom"}
    assert GUARDRAIL_PLUGINS == {"prompt_injection_defender", "spend_limits"}
    assert get_plugin_spec("notion") is not None
    assert get_plugin_spec("nope") is None
    for spec in PLUGIN_CATALOG:
        assert spec.kind in {"remote_mcp", "native", "guardrail"}
        assert spec.display_name and spec.summary


async def test_catalog_endpoint_lists_state_for_fresh_user(user_client) -> None:
    response = await user_client.get("/api/plugins")
    assert response.status_code == 200
    body = response.json()
    assert len(body) == len(PLUGIN_CATALOG)
    by_id = {item["plugin_id"]: item for item in body}
    assert by_id["notion"]["status"] == "not_installed"
    assert by_id["exa"]["status"] == "not_installed"
    assert by_id["planning"]["enabled"] is True
    assert by_id["prompt_injection_defender"]["enabled"] is False
    assert by_id["spend_limits"]["enabled"] is False
    assert by_id["google_workspace"]["options"][1]["kind"] == "multiselect"


async def test_enable_notion_creates_oauth_personal_connection(
    user_client, pg_engine
) -> None:
    await _register(user_client, "notion-user@test.com")
    response = await user_client.post(
        "/api/plugins/notion/enable", json={"enabled": True}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["plugin_id"] == "notion"
    assert body["installed"] is True
    assert body["status"] == "login_required"
    assert body["requires_login"] is True
    assert len(body["connection_ids"]) == 1

    async with AsyncSession(pg_engine) as db:
        user = await _user(db, "notion-user@test.com")
        connection = await db.scalar(
            select(McpConnection).where(McpConnection.owner_user_id == user.id)
        )
        assert connection is not None
        assert connection.name == "notion"
        assert connection.enabled is True
        assert connection.definition["plugin_id"] == "notion"
        config = connection.definition["config"]
        assert config["transport"] == "streamable_http"
        assert config["url"] == "https://mcp.notion.com/mcp"
        auth = connection.definition["auth"]
        assert auth["method"] == "oauth"
        assert auth["ownership"] == "personal"


async def test_enable_google_workspace_selected_services(
    user_client, pg_engine
) -> None:
    await _register(user_client, "gws-user@test.com")
    response = await user_client.post(
        "/api/plugins/google_workspace/enable",
        json={"services": ["gmail", "calendar"], "enabled": True},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["connection_ids"]) == 2
    assert body["requires_login"] is True

    async with AsyncSession(pg_engine) as db:
        user = await _user(db, "gws-user@test.com")
        connections = list(
            await db.scalars(
                select(McpConnection)
                .where(McpConnection.owner_user_id == user.id)
                .order_by(McpConnection.name)
            )
        )
        assert [row.name for row in connections] == ["google_calendar", "google_gmail"]
        urls = {
            row.definition["plugin_service"]: row.definition["config"]["url"]
            for row in connections
        }
        assert urls["gmail"] == "https://gmailmcp.googleapis.com/mcp/v1"
        assert urls["calendar"] == "https://calendarmcp.googleapis.com/mcp/v1"
        assert all(row.definition["auth"]["method"] == "oauth" for row in connections)

    # Unknown service rejected.
    response = await user_client.post(
        "/api/plugins/google_workspace/enable",
        json={"services": ["notion"], "enabled": True},
    )
    assert response.status_code == 400, response.text


async def test_enable_github_with_token_stores_bearer_credential(
    user_client, pg_engine
) -> None:
    await _register(user_client, "gh-user@test.com")
    response = await user_client.post(
        "/api/plugins/github/enable",
        json={"api_key": "ghp_secret_token", "read_only": True, "enabled": True},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "ready"
    assert body["requires_login"] is False
    connection_id = UUID(body["connection_ids"][0])

    async with AsyncSession(pg_engine) as db:
        user = await _user(db, "gh-user@test.com")
        connection = await db.get(McpConnection, connection_id)
        assert connection is not None
        assert connection.definition["plugin_id"] == "github"
        auth = connection.definition["auth"]
        assert auth["method"] == "static"
        assert auth["credential_keys"] == ["Authorization"]
        headers = connection.definition["config"].get("headers", {})
        assert headers.get("x-mcp-readonly") == "true"
        grant = await store.get_grant(db, connection, user.id)
        assert grant is not None and grant.encrypted is not None
        data = store.grant_data(connection, grant)
        assert data["static"]["Authorization"] == "Bearer ghp_secret_token"


async def test_enable_exa_encrypts_key_and_isolates_users(
    user_client, pg_engine
) -> None:
    await _register(user_client, "exa-a@test.com")
    response = await user_client.post(
        "/api/plugins/exa/enable",
        json={"api_key": "exa-user-a-key", "enabled": True},
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "ready"

    async with AsyncSession(pg_engine) as db:
        user_a = await _user(db, "exa-a@test.com")
        row = await db.scalar(
            select(PluginInstallation).where(
                PluginInstallation.plugin_id == "exa",
                PluginInstallation.owner_user_id == user_a.id,
            )
        )
        assert row is not None
        assert row.enabled is True
        assert row.encrypted_secret is not None
        owner = f"plugin:exa:user:{user_a.id}"
        from openctopus_server.mcp.secrets import decrypt

        assert decrypt(row.encrypted_secret, owner=owner) == {"api_key": "exa-user-a-key"}
        key = await plugin_service.user_plugin_secret(db, "exa", user_a.id)
        assert key == "exa-user-a-key"

    # The catalog reports the plugin as ready for its owner.
    response = await user_client.get("/api/plugins")
    by_id = {item["plugin_id"]: item for item in response.json()}
    assert by_id["exa"]["status"] == "ready"
    assert by_id["exa"]["enabled"] is True


async def test_org_shared_search_key_fallback_and_user_precedence(
    user_client, admin_client, pg_engine
) -> None:
    await _register(user_client, "you-user@test.com")
    # No user key yet: the plugin is not installed.
    response = await user_client.get("/api/plugins")
    by_id = {item["plugin_id"]: item for item in response.json()}
    assert by_id["youdotcom"]["status"] == "not_installed"

    # Admin configures the organization-shared key.
    await _register(admin_client, "shared-admin@test.com", admin=True)
    patch = await admin_client.patch(
        "/api/admin/config", json={"youdotcom_api_key": "you-shared-key"}
    )
    assert patch.status_code == 200, patch.text
    assert patch.json()["youdotcom_api_key"] == "<redacted>"

    await _login(user_client, "you-user@test.com")
    async with AsyncSession(pg_engine) as db:
        user = await _user(db, "you-user@test.com")
        # Shared key alone is not enablement: the user must install the plugin.
        assert await plugin_service.user_plugin_secret(db, "youdotcom", user.id) == "you-shared-key"

    response = await user_client.post(
        "/api/plugins/youdotcom/enable", json={"enabled": True}
    )
    assert response.status_code == 200, response.text
    # With the shared key available, enabling without a personal key is ready.
    assert response.json()["status"] == "ready"

    response = await user_client.get("/api/plugins")
    by_id = {item["plugin_id"]: item for item in response.json()}
    assert by_id["youdotcom"]["status"] == "ready"
    assert by_id["youdotcom"]["enabled"] is True

    # A personal key takes precedence over the shared one.
    response = await user_client.patch(
        "/api/plugins/youdotcom",
        json={"api_key": "you-personal-key"},
    )
    assert response.status_code == 200, response.text
    async with AsyncSession(pg_engine) as db:
        user = await _user(db, "you-user@test.com")
        assert await plugin_service.user_plugin_secret(db, "youdotcom", user.id) == "you-personal-key"


async def test_patch_and_delete_plugin_lifecycle(user_client, pg_engine) -> None:
    await _register(user_client, "life-user@test.com")
    response = await user_client.post(
        "/api/plugins/exa/enable", json={"api_key": "k", "enabled": True}
    )
    assert response.status_code == 200

    response = await user_client.patch("/api/plugins/exa", json={"enabled": False})
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "disabled"
    assert response.json()["enabled"] is False

    response = await user_client.delete("/api/plugins/exa")
    assert response.status_code == 204
    response = await user_client.get("/api/plugins")
    by_id = {item["plugin_id"]: item for item in response.json()}
    assert by_id["exa"]["status"] == "not_installed"

    # MCP preset toggle and uninstall.
    response = await user_client.post("/api/plugins/notion/enable", json={})
    assert response.status_code == 200, response.text
    response = await user_client.patch("/api/plugins/notion", json={"enabled": False})
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "disabled"
    async with AsyncSession(pg_engine) as db:
        user = await _user(db, "life-user@test.com")
        connection = await db.scalar(
            select(McpConnection).where(
                McpConnection.owner_user_id == user.id,
                McpConnection.name == "notion",
            )
        )
        assert connection is not None
        assert connection.enabled is False

    response = await user_client.delete("/api/plugins/notion")
    assert response.status_code == 204
    async with AsyncSession(pg_engine) as db:
        user = await _user(db, "life-user@test.com")
        connection = await db.scalar(
            select(McpConnection).where(McpConnection.owner_user_id == user.id)
        )
        assert connection is None


async def test_browser_user_preference_gates_capability(
    user_client, test_app, pg_engine, monkeypatch
) -> None:
    monkeypatch.setenv("OPENOCTOPUS_BROWSER_CDP_URL", "http://127.0.0.1:19222")
    from openctopus_server.config import get_settings

    get_settings.cache_clear()
    await _register(user_client, "browser-user@test.com")

    # Default: browser enabled for the user when the admin toggle is on.
    response = await user_client.get("/api/capabilities")
    assert response.status_code == 200
    kinds = {item["kind"] for item in response.json()}
    assert "browser" in kinds

    # User disables the browser preference.
    response = await user_client.post(
        "/api/plugins/browser/enable", json={"enabled": False}
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "disabled"

    response = await user_client.get("/api/capabilities")
    kinds = {item["kind"] for item in response.json()}
    assert "browser" not in kinds

    async with AsyncSession(pg_engine) as db:
        user = await _user(db, "browser-user@test.com")
        assert await plugin_service.user_plugin_enabled(db, "browser", user.id) is False


async def test_guardrail_admin_toggle_and_resolve(pg_engine, user_client, admin_client) -> None:
    await _register(admin_client, "guard-admin@test.com", admin=True)
    response = await admin_client.get("/api/plugins")
    by_id = {item["plugin_id"]: item for item in response.json()}
    assert by_id["prompt_injection_defender"]["available"] == defender_installed()
    assert by_id["prompt_injection_defender"]["enabled"] is False

    patch = await admin_client.patch(
        "/api/admin/config", json={"prompt_injection_defender_enabled": True}
    )
    assert patch.status_code == 200, patch.text
    assert patch.json()["prompt_injection_defender_enabled"] is True

    async with AsyncSession(pg_engine) as db:
        user = await _user(db, "guard-admin@test.com")
        resolved = await resolve_prompt_injection_defender(db, SimpleRun(user.id))
        if defender_installed():
            assert type(resolved).__name__ == "PromptInjectionDefender"
        else:
            assert resolved is None
        await db.rollback()

    # Non-admin cannot manage guardrails through the plugin API.
    await _register(user_client, "guard-user@test.com")
    response = await user_client.post(
        "/api/plugins/prompt_injection_defender/enable", json={"enabled": True}
    )
    assert response.status_code == 403, response.text


async def test_spend_limits_resolve_and_block(pg_engine) -> None:
    from pydantic_ai.messages import ModelResponse, TextPart
    from pydantic_ai.models.function import FunctionModel
    from pydantic_ai_harness.spend import InMemorySpendStore, SpendLimitExceeded, SpendLimits

    await _configure_system(pg_engine, spend_daily_token_limit=50)

    from openctopus_server.chat.runner import ChatRuntime

    runtime = ChatRuntime(pg_engine)
    try:
        resolve = resolve_spend_limits(runtime)
        async with AsyncSession(pg_engine) as db:
            user = await _register_user(pg_engine, "spend@test.com")
            resolved = await resolve(db, SimpleRun(user.id))
            assert isinstance(resolved, SpendLimits)
    finally:
        await runtime.close()

    # The configured budget genuinely blocks an over-spent account.
    def fn(messages, info):
        del messages, info
        return ModelResponse(parts=[TextPart("word " * 100)])

    spend_store = InMemorySpendStore()
    agent = Agent(
        FunctionModel(function=fn),
        capabilities=[
            SpendLimits(
                budgets=[_daily_token_budget(50, "spend-user")],
                store=spend_store,
            )
        ],
    )
    await agent.run("a")
    with pytest.raises(SpendLimitExceeded):
        await agent.run("b")


def _daily_token_budget(tokens: int, scope: str):
    from pydantic_ai_harness.spend import Budget

    return Budget(tokens=tokens, window="day", scope=lambda _ctx: scope, name="daily_tokens")


class SimpleRun:
    def __init__(self, user_id: UUID) -> None:
        self.user_id = user_id
        self.turn = SimpleNamespace(tool_profile="owner_full", session_id=None)


async def _configure_system(engine: AsyncEngine, **values: object) -> None:
    async with AsyncSession(engine) as db:
        for key, value in values.items():
            await db.merge(SystemConfig(key=key, value=value))
        await db.commit()


async def _register_user(engine: AsyncEngine, email: str) -> User:
    from openctopus_server.auth.password import hash_password

    async with AsyncSession(engine) as db:
        user = User(email=email, password_hash=hash_password("testpassword"), name=email)
        db.add(user)
        await db.commit()
        await db.refresh(user)
        return user


async def test_admin_config_exposes_plugin_guardrail_fields(
    admin_client, pg_engine
) -> None:
    response = await admin_client.get("/api/admin/config")
    assert response.status_code == 200
    body = response.json()
    assert body["prompt_injection_defender_enabled"] is False
    assert body["prompt_injection_defender_available"] == defender_installed()
    assert body["spend_daily_usd_limit"] is None
    assert body["spend_daily_token_limit"] is None
    assert body["spend_monthly_usd_limit"] is None
    assert body["spend_monthly_token_limit"] is None
    assert body["exa_api_key"] is None
    assert body["youdotcom_api_key"] is None

    patch = await admin_client.patch(
        "/api/admin/config",
        json={
            "spend_daily_usd_limit": 10.0,
            "spend_daily_token_limit": 200_000,
            "exa_api_key": "exa-shared",
        },
    )
    assert patch.status_code == 200, patch.text
    body = patch.json()
    assert body["spend_daily_usd_limit"] == 10.0
    assert body["spend_daily_token_limit"] == 200_000
    assert body["exa_api_key"] == "<redacted>"

    # Null clears the spend ceilings.
    patch = await admin_client.patch(
        "/api/admin/config",
        json={"spend_daily_usd_limit": None, "spend_daily_token_limit": None},
    )
    assert patch.status_code == 200, patch.text
    assert patch.json()["spend_daily_usd_limit"] is None
    assert patch.json()["spend_daily_token_limit"] is None

    # Redaction marker rejected.
    patch = await admin_client.patch(
        "/api/admin/config", json={"exa_api_key": "<redacted>"}
    )
    assert patch.status_code == 400, patch.text


def test_native_mention_mapping() -> None:
    assert NATIVE_MENTION_PLUGINS == {"exa": "exa", "yousearch": "youdotcom"}


class _Provider:
    def __init__(self, model):
        self.model = model

    def native_model(self, config):
        del config
        return self.model

    async def close(self) -> None:
        pass


async def _configure_llm(engine: AsyncEngine) -> None:
    async with AsyncSession(engine) as db:
        for key, value in {
            "llm_endpoint": "http://test.invalid",
            "llm_model": "fixture",
            "llm_api_key": "fixture",
        }.items():
            await db.merge(SystemConfig(key=key, value=value))
        await db.commit()


async def _post_turn(client, session_id, text: str) -> None:
    response = await client.post(
        f"/api/sessions/{session_id}/messages",
        json={"content": [{"type": "text", "text": text}], "attachments": []},
    )
    assert response.status_code == 200, response.text


async def test_native_search_mention_preloads_tools(
    user_client, test_app, pg_engine
) -> None:
    from uuid import uuid4

    from pydantic_ai.models.function import FunctionModel

    from openctopus_server.chat.runner import ChatRuntime

    await _configure_llm(pg_engine)
    await _register(user_client, "exa-run@test.com")
    response = await user_client.post(
        "/api/plugins/exa/enable",
        json={"api_key": "exa-runtime-key", "enabled": True},
    )
    assert response.status_code == 200, response.text

    captured_tools: list[set[str]] = []

    async def stream(messages, info):
        del messages
        captured_tools.append({tool.name for tool in info.function_tools})
        yield "ok"

    runtime = ChatRuntime(
        pg_engine,
        provider_factory=lambda _: _Provider(FunctionModel(stream_function=stream)),
    )
    test_app.state.chat_runtime = runtime
    try:
        # Without the mention, the deferred Exa tools stay hidden.
        await _post_turn(user_client, uuid4(), "hello without plugin mention")
        assert "exa_web_search" not in captured_tools[0]

        # With @exa, the search tools are preloaded for that turn.
        await _post_turn(user_client, uuid4(), "use @exa to search the web")
        assert "exa_web_search" in captured_tools[-1]
    finally:
        await runtime.close()
