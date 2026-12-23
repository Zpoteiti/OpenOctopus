"""PR #152: user timezone setting, KV-cache-safe message timestamps, agent tool."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field
from sqlalchemy import select

from ovo_server.agent.runtime import AgentRuntime, RunRequest
from ovo_server.agent.skills_loader import build_self_management_tools
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus
from ovo_server.models import AuditLog, Message, User
from ovo_server.services.timezone_utils import (
    format_message_timestamp_note,
    normalize_timezone,
)
from tests.conftest import auth_header, register_user
from tests.fake_model import ScriptedModel, final_message


def test_normalize_timezone_iana_and_aliases() -> None:
    assert normalize_timezone("Asia/Shanghai") == "Asia/Shanghai"
    assert normalize_timezone("  America/New_York  ") == "America/New_York"
    assert normalize_timezone("UTC") == "UTC"

    # POSIX-inverted Etc/GMT naming; verify real UTC offsets via ZoneInfo.
    assert normalize_timezone("GMT+8") == "Etc/GMT-8"
    assert normalize_timezone("UTC+8") == "Etc/GMT-8"
    assert normalize_timezone("UTC+08:00") == "Etc/GMT-8"
    assert normalize_timezone("+08:00") == "Etc/GMT-8"
    assert normalize_timezone("UTC-5") == "Etc/GMT+5"
    assert normalize_timezone("GMT-5") == "Etc/GMT+5"
    assert normalize_timezone("-05:00") == "Etc/GMT+5"
    assert normalize_timezone("GMT+0") == "UTC"
    assert normalize_timezone("UTC+0") == "UTC"

    from zoneinfo import ZoneInfo

    shanghai = datetime.now(ZoneInfo(normalize_timezone("UTC+08:00") or "")).utcoffset()
    new_york_west = datetime.now(ZoneInfo(normalize_timezone("UTC-5") or "")).utcoffset()
    assert shanghai == ZoneInfo("Asia/Shanghai").utcoffset(datetime.now(UTC))
    assert new_york_west is not None and new_york_west.total_seconds() == -5 * 3600

    assert normalize_timezone(None) is None
    assert normalize_timezone("") is None
    assert normalize_timezone("   ") is None
    with pytest.raises(ValueError, match="invalid timezone"):
        normalize_timezone("Mars/Olympus")
    with pytest.raises(ValueError, match="invalid timezone"):
        normalize_timezone("UTC+99")


def test_format_message_timestamp_note_configured_and_unconfigured() -> None:
    dt = datetime(2026, 12, 23, 1, 21, tzinfo=UTC)
    assert format_message_timestamp_note(dt, "Asia/Shanghai") == (
        "<message-time>2026-12-23 09:21 Wed · Asia/Shanghai (UTC+08:00)</message-time>"
    )
    assert format_message_timestamp_note(dt.replace(tzinfo=None), "Asia/Shanghai") == (
        "<message-time>2026-12-23 09:21 Wed · Asia/Shanghai (UTC+08:00)</message-time>"
    )
    unconfigured = format_message_timestamp_note(dt, None)
    assert unconfigured == (
        "<message-time>2026-12-23 01:21 Wed · UTC (user timezone not configured; "
        "ask the user and save via ovo_set_user_timezone before creating local-time "
        "schedules)</message-time>"
    )
    # Invalid stored timezone degrades to the same UTC hint.
    assert format_message_timestamp_note(dt, "Not/AZone") == unconfigured


async def test_patch_me_timezone_update_clear_and_validation(
    api_client: httpx.AsyncClient,
) -> None:
    token, user = await register_user(api_client, display_name="TZ API")
    assert user["timezone"] is None

    resp = await api_client.patch(
        "/api/v2/auth/me",
        headers=auth_header(token),
        json={"timezone": "Asia/Shanghai"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["timezone"] == "Asia/Shanghai"

    me = await api_client.get("/api/v2/auth/me", headers=auth_header(token))
    assert me.status_code == 200
    assert me.json()["timezone"] == "Asia/Shanghai"

    # Omitted timezone leaves the stored value untouched.
    untouched = await api_client.patch(
        "/api/v2/auth/me", headers=auth_header(token), json={}
    )
    assert untouched.status_code == 200, untouched.text
    assert untouched.json()["timezone"] == "Asia/Shanghai"

    # Offset alias normalizes to a canonical IANA name.
    alias = await api_client.patch(
        "/api/v2/auth/me", headers=auth_header(token), json={"timezone": "UTC+8"}
    )
    assert alias.status_code == 200, alias.text
    assert alias.json()["timezone"] == "Etc/GMT-8"

    # Invalid timezone -> 422.
    invalid = await api_client.patch(
        "/api/v2/auth/me", headers=auth_header(token), json={"timezone": "Invalid/Zone"}
    )
    assert invalid.status_code == 422
    assert "invalid timezone" in invalid.text

    # Explicit empty string clears to None.
    cleared = await api_client.patch(
        "/api/v2/auth/me", headers=auth_header(token), json={"timezone": ""}
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["timezone"] is None


class _CapturingModel(BaseChatModel):
    captured: dict[str, Any] = Field(default_factory=dict)

    @property
    def _llm_type(self) -> str:
        return "capturing"

    def bind_tools(self, tools: Any, *args: Any, **kwargs: Any) -> Any:
        return self

    async def bind_tools_async(self, tools: Any, *args: Any, **kwargs: Any) -> Any:
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        self.captured.setdefault("system", []).extend(
            str(m.content) for m in messages if isinstance(m, SystemMessage)
        )
        self.captured.setdefault("human", []).extend(
            str(m.content) for m in messages if isinstance(m, HumanMessage)
        )
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="done"))])


async def test_runtime_injects_message_time_on_human_not_system_prompt(
    api_client: httpx.AsyncClient,
    database: Database,
    bus: NatsBus,
    settings: Settings,
    scripted_factory: Any,
) -> None:
    token, user = await register_user(api_client, display_name="TZ Runtime")
    user_id = uuid.UUID(str(user["id"]))
    resp = await api_client.patch(
        "/api/v2/auth/me",
        headers=auth_header(token),
        json={"timezone": "Asia/Shanghai"},
    )
    assert resp.status_code == 200, resp.text
    space = await api_client.get("/api/v2/teams/me/space", headers=auth_header(token))
    assert space.status_code == 200, space.text
    team_id = uuid.UUID(str(space.json()["id"]))

    session_id = uuid.uuid4()
    runtime = AgentRuntime(database, bus, settings)
    model = _CapturingModel()
    outcome = await runtime.run(
        RunRequest(
            team_id=team_id,
            session_id=session_id,
            user_id=user_id,
            content="what time is it?",
            permission_mode="turbo",
        ),
        model=model,
    )
    assert outcome.final_text == "done"
    human_text = "\n".join(model.captured["human"])
    assert human_text.startswith("what time is it?")
    assert "<message-time>" in human_text
    assert "Asia/Shanghai (UTC+08:00)" in human_text
    # Never in the System Prompt (KV-cache prefix stability).
    assert all("<message-time>" not in prompt for prompt in model.captured["system"])

    # Stored user Message.content in PostgreSQL stays clean (no injected note).
    scripted_factory(lambda _cfg: ScriptedModel(responses=[final_message("stored")]))
    conn_resp = await api_client.post(
        "/api/v2/me/model-connections",
        headers=auth_header(token),
        json={
            "name": "tz-test-openai",
            "provider": "openai",
            "api_key": "sk-test-dummy",
            "default_model": "gpt-4o-mini",
            "is_default": True,
        },
    )
    assert conn_resp.status_code == 201, conn_resp.text
    s_resp = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions",
        headers=auth_header(token),
        json={"title": "TZ Session"},
    )
    assert s_resp.status_code == 201, s_resp.text
    http_session_id = uuid.UUID(str(s_resp.json()["id"]))
    msg_resp = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{http_session_id}/messages",
        headers=auth_header(token),
        json={"content": "plain stored content", "permission_mode": "turbo"},
    )
    assert msg_resp.status_code == 201, msg_resp.text
    async with database.session() as db:
        rows = (
            await db.execute(
                select(Message).where(Message.session_id == http_session_id)
            )
        ).scalars().all()
    user_rows = [row for row in rows if row.content == "plain stored content"]
    assert user_rows, "user Message row missing"
    assert all("<message-time>" not in row.content for row in rows)


async def test_ovo_set_user_timezone_and_profile_self_config(
    api_client: httpx.AsyncClient,
    database: Database,
    settings: Settings,
) -> None:
    token, user = await register_user(api_client, display_name="TZ AgentTool")
    user_id = uuid.UUID(str(user["id"]))
    space = await api_client.get("/api/v2/teams/me/space", headers=auth_header(token))
    assert space.status_code == 200, space.text
    team_id = uuid.UUID(str(space.json()["id"]))

    tools = {
        tool.name: tool
        for tool in build_self_management_tools(
            database, settings, team_id=team_id, user_id=user_id
        )
    }
    assert "ovo_set_user_timezone" in tools
    set_tz = tools["ovo_set_user_timezone"]
    list_cfg = tools["ovo_list_self_config"]

    empty = json.loads(await set_tz.ainvoke({"timezone": "   "}))
    assert empty["error"] == "invalid_timezone"
    assert empty["message"] == "timezone is required"

    invalid = json.loads(await set_tz.ainvoke({"timezone": "Invalid/Zone"}))
    assert invalid["error"] == "invalid_timezone"

    result = json.loads(await set_tz.ainvoke({"timezone": "UTC+8"}))
    assert result["ok"] is True
    assert result["timezone"] == "Etc/GMT-8"
    assert "<message-time>" in result["current_local_time"]
    assert "(UTC+08:00)" in result["current_local_time"]

    async with database.session() as db:
        refreshed = await db.get(User, user_id)
        assert refreshed is not None and refreshed.timezone == "Etc/GMT-8"
        audits = (
            await db.execute(
                select(AuditLog).where(
                    AuditLog.action == "users.timezone.update",
                    AuditLog.user_id == user_id,
                )
            )
        ).scalars().all()
    assert audits, "timezone update audit row missing"
    assert str(team_id) in {str(a.team_id) for a in audits}
    assert any(
        a.resource == f"users/{user_id}"
        and isinstance(a.detail, dict)
        and a.detail.get("timezone") == "Etc/GMT-8"
        for a in audits
    )

    profile = json.loads(await list_cfg.ainvoke({"kind": "profile"}))
    assert profile["id"] == str(user_id)
    assert profile["display_name"] == "TZ AgentTool"
    assert profile["timezone"] == "Etc/GMT-8"
    assert profile["default_permission_mode"] == "request_review"
    assert profile["enable_native_search"] is True
