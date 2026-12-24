"""PR A unit tests: risk tiering, OAuth token refresh, reasoning streaming, failure visibility."""

from __future__ import annotations

import json
import time
import uuid
from unittest.mock import AsyncMock

import httpx
import pytest
from langchain_core.messages import AIMessageChunk
from langchain_core.tools import tool

from ovo_server.agent.mcp_tools import (
    _has_oauth_flow_error,
    build_mcp_tool_search_middleware,
    has_deferred_tools,
    mark_deferred_tool,
)
from ovo_server.agent.model_router import (
    _build_reasoning_openai_model,
    _is_official_openai_base_url,
    chat_model_from_config,
)
from ovo_server.agent.runtime import (
    SENSITIVE_TOOL_NAMES,
    build_interrupt_on,
    extract_reasoning_text,
    is_cloud_workspace_path,
)
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.security import encrypt_secret
from ovo_server.models import McpOAuthToken, McpServer, McpTier, McpTransport, Team, User
from ovo_server.services.mcp_oauth import ensure_fresh_tokens
from ovo_server.services.model_resolver import ResolvedModelConfig


def test_risk_tiered_interrupt_matrix() -> None:
    read_only = build_interrupt_on("read_only")
    assert set(read_only) == set(SENSITIVE_TOOL_NAMES)

    request_review = build_interrupt_on("request_review")
    assert "write_file" not in request_review
    assert "edit_file" not in request_review
    assert "delete" in request_review
    assert "execute" in request_review
    assert "device_browser_action" in request_review
    assert "device_mcp_call" in request_review

    assert build_interrupt_on("turbo") == {}


def test_is_cloud_workspace_path_blocks_traversal() -> None:
    assert is_cloud_workspace_path("/workspace/self-intro/a.md") is True
    assert is_cloud_workspace_path("/workspace") is True
    assert is_cloud_workspace_path("/workspace/../device/secret") is False
    assert is_cloud_workspace_path("/device/home/file.txt") is False
    assert is_cloud_workspace_path("/ovo-skills/connect-mcp/SKILL.md") is False
    assert is_cloud_workspace_path("relative/path.md") is False
    assert is_cloud_workspace_path("") is False


def test_reasoning_openai_model_preserves_reasoning_content() -> None:
    model = _build_reasoning_openai_model(
        {
            "api_key": "sk-test",
            "base_url": "https://compat.example/v1",
            "use_responses_api": False,
            "stream_usage": True,
        },
        "glm-5.3-flash",
    )
    gen = model._convert_chunk_to_generation_chunk(  # type: ignore[attr-defined]
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "content": "", "reasoning_content": "think-1"},
                    "finish_reason": None,
                }
            ]
        },
        AIMessageChunk,
        None,
    )
    assert gen is not None
    assert extract_reasoning_text(gen.message) == "think-1"


def test_chat_model_from_config_disables_responses_api_on_compat() -> None:
    assert _is_official_openai_base_url(None) is True
    assert _is_official_openai_base_url("https://api.openai.com/v1") is True
    assert _is_official_openai_base_url("https://compat.example/v1") is False

    cfg = ResolvedModelConfig(
        source="personal_byok",
        provider="openai_compatible",
        model_name="glm-5.3-flash",
        api_key="sk-test",
        base_url="https://compat.example/v1",
        connection_id=uuid.uuid4(),
        billed_to="user",
        billed_org_id=None,
    )
    model = chat_model_from_config(cfg)
    assert getattr(model, "use_responses_api", None) is False
    assert getattr(model, "stream_usage", None) is True


def test_has_oauth_flow_error_unwraps_exception_group() -> None:
    class OAuthFlowError(Exception):
        pass

    eg = ExceptionGroup("tg", [OAuthFlowError("No redirect handler")])
    assert _has_oauth_flow_error(eg) is True
    assert _has_oauth_flow_error(RuntimeError("boom")) is False


def test_deferred_mcp_tools_use_tool_search_dispatch_middleware() -> None:
    @tool("remote_search")
    def remote_search(query: str) -> str:
        """Search remote docs."""
        return query

    @tool("device_mcp_list")
    def device_mcp_list() -> str:
        """List device MCP tools."""
        return "[]"

    deferred = mark_deferred_tool(remote_search)
    assert (deferred.extras or {}).get("defer_loading") is True
    assert not has_deferred_tools([device_mcp_list])
    assert has_deferred_tools([device_mcp_list, deferred])

    mw = build_mcp_tool_search_middleware()
    assert mw.loading == "dispatch"
    assert [t.name for t in mw.tools] == ["tool_search", "call_tool"]
    catalog = mw._catalog([device_mcp_list, deferred], ())
    assert "remote_search" in catalog
    assert "device_mcp_list" not in catalog


async def test_ensure_fresh_tokens_refreshes_and_handles_expiry(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "ovo_server.services.mcp_oauth.validate_mcp_url",
        lambda url, **_kw: url,
    )
    suffix = uuid.uuid4().hex[:8]
    db = await Database.connect(settings)
    try:
        async with db.session() as s:
            user = User(
                email=f"oauth-{suffix}@example.com",
                password_hash="hash",
                display_name="OAuth Tester",
            )
            team = Team(name=f"Team {suffix}", slug=f"team-{suffix}", is_personal=True)
            s.add_all([user, team])
            await s.flush()
            srv = McpServer(
                team_id=team.id,
                user_id=user.id,
                created_by=user.id,
                tier=McpTier.PERSONAL_REMOTE.value,
                name="Composio",
                transport=McpTransport.HTTP.value,
                url="https://mcp.example.com/mcp",
                auth_mode="oauth",
                enabled=True,
            )
            s.add(srv)
            await s.flush()
            row = McpOAuthToken(
                server_id=srv.id,
                user_id=user.id,
                client_info=encrypt_secret(json.dumps({"client_id": "cid-1"}), settings),
                tokens=encrypt_secret(
                    json.dumps(
                        {
                            "access_token": "old-tok",
                            "refresh_token": "ref-tok-1",
                            "token_type": "Bearer",
                            "expires_in": 3600,
                            "_expires_at": time.time() - 120,
                        }
                    ),
                    settings,
                ),
                pending_token_endpoint="https://auth.example.com/token",
            )
            s.add(row)
            await s.commit()
            srv_id = srv.id
            user_id = user.id

        # 1) Expired token refreshes cleanly (keeping existing refresh_token if omitted).
        def _refresh_ok(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"access_token": "new-tok-2", "token_type": "Bearer", "expires_in": 3600},
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(_refresh_ok)) as client:
            ok = await ensure_fresh_tokens(
                db,
                settings,
                server_id=srv_id,
                user_id=user_id,
                server_url="https://mcp.example.com/mcp",
                http_client=client,
            )
        assert ok is True

        # 2) Mark expired again and return 401 -> clears token and raises oauth_expired.
        async with db.session() as s:
            existing = await s.execute(
                McpOAuthToken.__table__.update()
                .where(McpOAuthToken.server_id == srv_id, McpOAuthToken.user_id == user_id)
                .values(
                    tokens=encrypt_secret(
                        json.dumps(
                            {
                                "access_token": "new-tok-2",
                                "refresh_token": "ref-tok-1",
                                "token_type": "Bearer",
                                "expires_in": 3600,
                                "_expires_at": time.time() - 120,
                            }
                        ),
                        settings,
                    )
                )
            )
            assert existing.rowcount == 1
            await s.commit()

        def _refresh_fail(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"error": "invalid_grant"})

        with pytest.raises(PermissionError, match="oauth_expired"):
            async with httpx.AsyncClient(transport=httpx.MockTransport(_refresh_fail)) as client:
                await ensure_fresh_tokens(
                    db,
                    settings,
                    server_id=srv_id,
                    user_id=user_id,
                    server_url="https://mcp.example.com/mcp",
                    http_client=client,
                )

        # Ensure stale token was cleared.
        _mock_client = AsyncMock()
        still_authed = await ensure_fresh_tokens(
            db,
            settings,
            server_id=srv_id,
            user_id=user_id,
            server_url="https://mcp.example.com/mcp",
            http_client=_mock_client,
        )
        assert still_authed is False
    finally:
        await db.close()
