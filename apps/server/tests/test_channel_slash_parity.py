"""IM slash-command parity + backend skill invocation recognition."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field
from sqlalchemy import select

from ovo_server.agent.runtime import AgentRuntime, RunRequest
from ovo_server.channels.adapters import _SLASH_COMMAND_SPECS
from ovo_server.channels.commands import (
    ParsedCommand,
    handle_channel_command,
    parse_channel_command,
)
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus
from ovo_server.models import (
    Message,
    MessageKind,
    MessageRole,
    Session,
    SessionMember,
)
from tests.conftest import auth_header, register_user


class RecordingBus:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    async def publish_event(
        self, subject: str, payload: dict[str, Any], *, flush: bool = True
    ) -> None:
        self.events.append((subject, payload))


def test_parse_channel_command_slash_parity() -> None:
    assert parse_channel_command("/new") == ParsedCommand(name="new", args="")
    assert parse_channel_command("/new Architecture") == ParsedCommand(
        name="new", args="Architecture"
    )
    assert parse_channel_command("/compact keep pricing") == ParsedCommand(
        name="compact", args="keep pricing"
    )
    assert parse_channel_command("/undo") == ParsedCommand(name="undo", args="")
    assert parse_channel_command("/rewind") == ParsedCommand(name="undo", args="")

    # Long guidance is allowed (up to 500 chars) for /compact and /new only.
    long_guidance = "keep pricing " * 8
    parsed = parse_channel_command(f"/compact {long_guidance.strip()}")
    assert parsed is not None
    assert parsed.name == "compact"
    assert parsed.args == long_guidance.strip()
    assert parse_channel_command(f"/status {'x' * 100}") is None
    assert parse_channel_command(f"/compact {'x' * 500}") is None


def test_slash_command_specs_include_new_compact_undo() -> None:
    names = {spec["name"] for spec in _SLASH_COMMAND_SPECS}
    assert {"new", "compact", "undo"}.issubset(names)
    assert {"models", "permissions", "effort", "status", "help"}.issubset(names)


@pytest.mark.asyncio
async def test_handle_channel_command_new_compact_undo(
    api_client: httpx.AsyncClient,
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tok, user_json = await register_user(api_client, display_name="Slash Parity")
    uid = uuid.UUID(str(user_json["id"]))
    space = await api_client.get("/api/v2/teams/me/space", headers=auth_header(tok))
    assert space.status_code == 200, space.text
    team_id = uuid.UUID(str(space.json()["id"]))

    conn_resp = await api_client.post(
        "/api/v2/me/model-connections",
        headers=auth_header(tok),
        json={
            "name": "Parity Model",
            "provider": "openai",
            "api_key": "sk-test-dummy",
            "default_model": "gpt-4o-mini",
            "is_default": True,
        },
    )
    assert conn_resp.status_code == 201, conn_resp.text

    sess_resp = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions",
        headers=auth_header(tok),
        json={"title": "Slash Parity Session"},
    )
    assert sess_resp.status_code == 201, sess_resp.text
    session_id = uuid.UUID(str(sess_resp.json()["id"]))
    bus = RecordingBus()

    async def _cmd(text: str) -> Any:
        return await handle_channel_command(
            database,
            team_id=team_id,
            session_id=session_id,
            user_id=uid,
            channel_kind="wechat",
            text=text,
            bus=bus,  # type: ignore[arg-type]
            settings=settings,
        )

    # /new rotates active_thread_id, records a topic divider, and publishes.
    new_res = await _cmd("/new Launch")
    assert new_res is not None
    assert new_res.reply == "✨ 已开启新话题（上下文已清空）。"
    async with database.session() as db:
        session_row = await db.get(Session, session_id)
        assert session_row is not None
        assert session_row.active_thread_id is not None
        assert session_row.active_thread_id != session_id
        new_thread_id = session_row.active_thread_id
        divider = (
            await db.execute(
                select(Message).where(
                    Message.session_id == session_id,
                    Message.kind == MessageKind.SYSTEM,
                )
            )
        ).scalars().first()
        assert divider is not None
        assert divider.detail == {"event": "topic_divider", "label": "Launch"}
        member = await db.get(SessionMember, (session_id, uid))
        assert member is not None and member.pending_command is None
    assert any(payload.get("type") == "session.topic_changed" for _, payload in bus.events)

    # /compact resolves the model, calls runtime.compact_session outside DB, and replies.
    compact_calls: list[dict[str, Any]] = []

    async def fake_compact(
        self: Any,
        request: Any,
        model: Any,
        *,
        instructions: str | None = None,
    ) -> dict[str, Any]:
        compact_calls.append(
            {
                "instructions": instructions,
                "thread_id": request.effective_thread_id,
                "model": model,
            }
        )
        return {
            "compacted": True,
            "reason": None,
            "messages_before": 4,
            "summary_preview": None,
        }

    monkeypatch.setattr(
        "ovo_server.agent.runtime.AgentRuntime.compact_session", fake_compact
    )
    monkeypatch.setattr(
        "ovo_server.agent.model_router.build_chat_model", lambda resolved: object()
    )

    compact_res = await _cmd("/compact keep pricing")
    assert compact_res is not None
    assert compact_res.reply == "🧹 已完成上下文压缩。"
    assert compact_calls[0]["instructions"] == "keep pricing"
    assert compact_calls[0]["thread_id"] == new_thread_id

    # Compact failures stay graceful (never crash ingress).
    async def broken_compact(
        self: Any, request: Any, model: Any, *, instructions: str | None = None
    ) -> dict[str, Any]:
        raise RuntimeError("provider down")

    monkeypatch.setattr(
        "ovo_server.agent.runtime.AgentRuntime.compact_session", broken_compact
    )
    failed = await _cmd("/compact")
    assert failed is not None
    assert "失败" in failed.reply

    # /undo without any user message after the divider.
    empty_undo = await _cmd("/undo")
    assert empty_undo is not None
    assert empty_undo.reply == "当前没有可回退的消息。"

    # Seed one user turn + assistant reply after the divider.
    now = datetime.now(UTC)
    async with database.session() as db:
        target = Message(
            team_id=team_id,
            session_id=session_id,
            author_id=uid,
            role=MessageRole.USER,
            kind=MessageKind.MESSAGE,
            content="please help",
            thread_id=new_thread_id,
            checkpoint_id="cp-old",
            created_at=now,
        )
        assistant = Message(
            team_id=team_id,
            session_id=session_id,
            author_id=None,
            role=MessageRole.ASSISTANT,
            kind=MessageKind.MESSAGE,
            content="sure",
            thread_id=new_thread_id,
            created_at=now + timedelta(seconds=1),
        )
        db.add_all([target, assistant])
        await db.commit()
        target_id = target.id
        assistant_id = assistant.id

    rewind_calls: list[dict[str, Any]] = []

    async def fake_rewind(
        self: Any,
        *,
        old_thread_id: uuid.UUID | None,
        checkpoint_id: str | None,
        new_thread_id: uuid.UUID,
        fallback_messages: Any = (),
    ) -> None:
        rewind_calls.append(
            {
                "old_thread_id": old_thread_id,
                "checkpoint_id": checkpoint_id,
                "new_thread_id": new_thread_id,
                "fallback_messages": list(fallback_messages),
            }
        )

    monkeypatch.setattr(
        "ovo_server.agent.runtime.AgentRuntime.rewind_to_checkpoint", fake_rewind
    )

    undo_res = await _cmd("/rewind")
    assert undo_res is not None
    assert undo_res.reply == "↩️ 已回退上一轮对话。"
    assert len(rewind_calls) == 1
    assert rewind_calls[0]["old_thread_id"] == new_thread_id
    assert rewind_calls[0]["checkpoint_id"] == "cp-old"
    rotated = rewind_calls[0]["new_thread_id"]
    assert rotated != new_thread_id

    async with database.session() as db:
        assert await db.get(Message, target_id) is None
        assert await db.get(Message, assistant_id) is None
        session_row = await db.get(Session, session_id)
        assert session_row is not None and session_row.active_thread_id == rotated
        remaining = (
            await db.execute(
                select(Message).where(
                    Message.session_id == session_id,
                    Message.kind == MessageKind.SYSTEM,
                )
            )
        ).scalars().all()
        assert len(remaining) == 1
    assert any(payload.get("type") == "session.rewound" for _, payload in bus.events)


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


@pytest.mark.asyncio
async def test_runtime_attaches_skill_invoke_note_only_for_builtin_skills(
    api_client: httpx.AsyncClient,
    database: Database,
    bus: NatsBus,
    settings: Settings,
) -> None:
    tok, user_json = await register_user(api_client, display_name="Skill Invoke")
    uid = uuid.UUID(str(user_json["id"]))
    space = await api_client.get("/api/v2/teams/me/space", headers=auth_header(tok))
    assert space.status_code == 200, space.text
    team_id = uuid.UUID(str(space.json()["id"]))

    runtime = AgentRuntime(database, bus, settings)
    model = _CapturingModel()
    outcome = await runtime.run(
        RunRequest(
            team_id=team_id,
            session_id=uuid.uuid4(),
            user_id=uid,
            content="/browser open youtube",
            permission_mode="turbo",
        ),
        model=model,
    )
    assert outcome.final_text == "done"
    human_text = "\n".join(model.captured["human"])
    assert human_text.startswith("/browser open youtube")
    assert "<skill-invoke>" in human_text
    assert "User explicitly invoked skill 'browser'." in human_text
    assert all("<skill-invoke>" not in prompt for prompt in model.captured["system"])

    unknown_model = _CapturingModel()
    await runtime.run(
        RunRequest(
            team_id=team_id,
            session_id=uuid.uuid4(),
            user_id=uid,
            content="/unknown hello",
            permission_mode="turbo",
        ),
        model=unknown_model,
    )
    unknown_text = "\n".join(unknown_model.captured["human"])
    assert "<skill-invoke>" not in unknown_text
