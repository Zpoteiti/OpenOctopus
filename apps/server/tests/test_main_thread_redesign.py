"""Tests for single OvO main thread, topic dividers, side quests, rewind,
guided compaction, silent tool-result pruning, and cron-to-OvO-main routing.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from sqlalchemy import select

from ovo_server.agent.runtime import (
    AgentRuntime,
    RunRequest,
    ToolResultPruningMiddleware,
)
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus, team_session_events_subject
from ovo_server.models import (
    AutomationJob,
    AutomationRun,
    ChannelConnection,
    ChannelSessionBinding,
    MemberRole,
    MessageKind,
    MessageRole,
    Session,
    SessionPendingMessage,
    SessionTurnLease,
)
from ovo_server.services import session_service
from ovo_server.services.automations import AutomationsWorker
from tests.conftest import auth_header, register_user, unique_name


class _EchoModel(BaseChatModel):
    """Deterministic chat model that echoes inputs and records prompts."""

    def __init__(self, *, reply: str = "ack", recorded: list[str] | None = None) -> None:
        super().__init__()
        self._reply = reply
        self._recorded = recorded if recorded is not None else []

    @property
    def _llm_type(self) -> str:
        return "echo-test"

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
        joined = "\n".join(str(m.content) for m in messages)
        self._recorded.append(joined)
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=self._reply))])


class _NoActionCronModel(BaseChatModel):
    """Model that invokes ``message(channel='NO_ACTION')`` then finishes."""

    def __init__(self) -> None:
        super().__init__()
        self._calls = 0

    @property
    def _llm_type(self) -> str:
        return "no-action-cron-test"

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
        self._calls += 1
        if self._calls == 1:
            return ChatResult(
                generations=[
                    ChatGeneration(
                        message=AIMessage(
                            content="",
                            tool_calls=[
                                {
                                    "id": "call-no-action",
                                    "name": "message",
                                    "args": {
                                        "channel": "NO_ACTION",
                                        "content": "everything normal",
                                    },
                                }
                            ],
                        )
                    )
                ]
            )
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="silent ok"))])


async def _setup_user_with_model(
    api_client: httpx.AsyncClient,
) -> tuple[str, str, str, str]:
    token, user = await register_user(api_client, display_name="MainThread User")
    headers = auth_header(token)
    space_resp = await api_client.get("/api/v2/teams/me/space", headers=headers)
    assert space_resp.status_code == 200, space_resp.text
    personal_team_id = str(space_resp.json()["id"])

    conn_resp = await api_client.post(
        "/api/v2/me/model-connections",
        headers=headers,
        json={
            "name": f"Test-{uuid.uuid4().hex[:6]}",
            "provider": "openai",
            "api_key": "sk-test-dummy-key",
            "default_model": "gpt-4o-mini",
            "is_default": True,
        },
    )
    assert conn_resp.status_code == 201, conn_resp.text
    return token, str(user["id"]), personal_team_id, str(conn_resp.json()["id"])


async def test_conversations_auto_creates_main_orders_first_and_blocks_delete(
    api_client: httpx.AsyncClient, database: Database
) -> None:
    token, user_id, personal_team_id, _ = await _setup_user_with_model(api_client)
    headers = auth_header(token)

    # Create a channel-bound session with a newer timestamp to test ordering.
    async with database.session() as db:
        conn = ChannelConnection(
            team_id=uuid.UUID(personal_team_id),
            user_id=uuid.UUID(user_id),
            kind="telegram",
            name="Personal TG Bot",
            credentials="",
            enabled=True,
        )
        db.add(conn)
        await db.flush()
        ch_sess = Session(
            team_id=uuid.UUID(personal_team_id),
            created_by=uuid.UUID(user_id),
            title="DM 12345",
            is_group=False,
            kind=session_service.SESSION_KIND_CHANNEL,
        )
        db.add(ch_sess)
        await db.flush()
        await session_service.add_session_member(
            db,
            session_id=ch_sess.id,
            user_id=uuid.UUID(user_id),
            role=MemberRole.OWNER,
        )
        db.add(
            ChannelSessionBinding(
                connection_id=conn.id,
                external_chat_id="12345",
                session_id=ch_sess.id,
                is_group=False,
            )
        )
        await db.commit()

    resp = await api_client.get("/api/v2/conversations", headers=headers)
    assert resp.status_code == 200, resp.text
    items = resp.json()
    assert len(items) >= 2
    assert items[0]["kind"] == "main"
    assert items[0]["title"] == "OvO"
    main_id = items[0]["id"]

    channel_items = [i for i in items if i["channel_kind"] == "telegram"]
    assert len(channel_items) == 1
    assert channel_items[0]["channel_name"] == "Personal TG Bot"
    assert channel_items[0]["kind"] == "channel"

    # Deleting main OvO thread is rejected with 400 (single & batch).
    del_resp = await api_client.delete(
        f"/api/v2/teams/{personal_team_id}/sessions/{main_id}", headers=headers
    )
    assert del_resp.status_code == 400, del_resp.text

    batch_resp = await api_client.post(
        f"/api/v2/teams/{personal_team_id}/sessions/batch-delete",
        headers=headers,
        json={"session_ids": [main_id]},
    )
    assert batch_resp.status_code == 400, batch_resp.text


async def test_new_topic_rotates_thread_resets_context_and_blocks_channel_mirror(
    api_client: httpx.AsyncClient, database: Database, scripted_factory: Any
) -> None:
    scripted_factory(lambda cfg: _EchoModel(reply="ok"))
    token, user_id, team_id, _ = await _setup_user_with_model(api_client)
    headers = auth_header(token)

    conv_resp = await api_client.get("/api/v2/conversations", headers=headers)
    main_id = conv_resp.json()[0]["id"]

    # Seed a message before topic rotation so context usage > 0.
    async with database.session() as db:
        await session_service.store_message(
            db,
            team_id=uuid.UUID(team_id),
            session_id=uuid.UUID(main_id),
            author_id=uuid.UUID(user_id),
            role=MessageRole.USER,
            kind=MessageKind.MESSAGE,
            content="A" * 400,
        )
        await db.commit()

    before_usage = await api_client.get(
        f"/api/v2/teams/{team_id}/sessions/{main_id}/context-usage", headers=headers
    )
    assert before_usage.status_code == 200
    assert before_usage.json()["used_tokens"] > 0

    topic_resp = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{main_id}/new-topic",
        headers=headers,
        json={"label": "Fresh design"},
    )
    assert topic_resp.status_code == 200, topic_resp.text
    topic_data = topic_resp.json()
    assert topic_data["message"]["kind"] == "system"
    assert topic_data["message"]["detail"]["event"] == "topic_divider"
    assert topic_data["message"]["content"] == "Fresh design"
    new_tid = topic_data["active_thread_id"]
    assert new_tid != main_id

    after_usage = await api_client.get(
        f"/api/v2/teams/{team_id}/sessions/{main_id}/context-usage", headers=headers
    )
    assert after_usage.status_code == 200
    assert after_usage.json()["used_tokens"] == 0

    # Channel mirrors reject /new-topic with 403.
    async with database.session() as db:
        conn = ChannelConnection(
            team_id=uuid.UUID(team_id),
            user_id=uuid.UUID(user_id),
            kind="discord",
            name="Mirror Bot",
            credentials="",
            enabled=True,
        )
        db.add(conn)
        await db.flush()
        ch_sess = Session(
            team_id=uuid.UUID(team_id),
            created_by=uuid.UUID(user_id),
            title="mirror",
            kind=session_service.SESSION_KIND_CHANNEL,
        )
        db.add(ch_sess)
        await db.flush()
        db.add(
            ChannelSessionBinding(
                connection_id=conn.id,
                external_chat_id=unique_name("chan"),
                session_id=ch_sess.id,
                is_group=True,
            )
        )
        ch_id = str(ch_sess.id)
        await db.commit()

    denied = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{ch_id}/new-topic", headers=headers, json={}
    )
    assert denied.status_code == 403


async def test_side_quest_runs_in_parallel_with_parent_lease(
    api_client: httpx.AsyncClient, database: Database, scripted_factory: Any
) -> None:
    recorded: list[str] = []
    scripted_factory(lambda cfg: _EchoModel(reply="Sunny 12C", recorded=recorded))
    token, user_id, team_id, _ = await _setup_user_with_model(api_client)
    headers = auth_header(token)

    main_id = (await api_client.get("/api/v2/conversations", headers=headers)).json()[0]["id"]
    async with database.session() as db:
        await session_service.store_message(
            db,
            team_id=uuid.UUID(team_id),
            session_id=uuid.UUID(main_id),
            author_id=uuid.UUID(user_id),
            role=MessageRole.USER,
            kind=MessageKind.MESSAGE,
            content="We are planning a trip to Beijing next week.",
        )
        # Hold an active lease on parent OvO session!
        db.add(
            SessionTurnLease(
                lock_name=f"session_turn:{main_id}",
                holder_id=uuid.uuid4(),
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
            )
        )
        await db.commit()

    sq_resp = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{main_id}/side-quest",
        headers=headers,
        json={"content": "What is the weather there tomorrow?"},
    )
    assert sq_resp.status_code == 201, sq_resp.text
    sq = sq_resp.json()["session"]
    assert sq["kind"] == "side_quest"
    assert sq["parent_session_id"] == main_id

    # Wait briefly for the background side-quest turn to complete.
    sq_id = sq["id"]
    assistant_text = ""
    for _ in range(40):
        msgs = (
            await api_client.get(
                f"/api/v2/teams/{team_id}/sessions/{sq_id}/messages", headers=headers
            )
        ).json()
        assistants = [m for m in msgs if m["role"] == "assistant"]
        if assistants:
            assistant_text = assistants[-1]["content"]
            break
        await asyncio.sleep(0.1)

    assert "Sunny 12C" in assistant_text
    assert any("Beijing" in p for p in recorded), "side quest did not receive parent context"

    # Parent message history remained untouched.
    parent_msgs = (
        await api_client.get(
            f"/api/v2/teams/{team_id}/sessions/{main_id}/messages", headers=headers
        )
    ).json()
    assert len(parent_msgs) == 1


async def test_rewind_restores_checkpoint_deletes_subsequent_and_checks_guards(
    api_client: httpx.AsyncClient, database: Database, bus: NatsBus, settings: Settings
) -> None:
    token, user_id, team_id, _ = await _setup_user_with_model(api_client)
    headers = auth_header(token)
    main_id = (await api_client.get("/api/v2/conversations", headers=headers)).json()[0]["id"]
    tid = uuid.UUID(team_id)
    sid = uuid.UUID(main_id)
    uid = uuid.UUID(user_id)

    runtime = AgentRuntime(database, bus, settings)
    model = _EchoModel(reply="first answer")
    # Turn 1 on the main thread
    cp_before_t1 = await runtime.get_current_checkpoint_id(sid)
    await runtime.run(
        RunRequest(team_id=tid, session_id=sid, user_id=uid, content="turn 1", thread_id=sid),
        model=model,
    )
    # Turn 2 on the main thread
    cp_before_t2 = await runtime.get_current_checkpoint_id(sid)
    assert cp_before_t2 is not None
    await runtime.run(
        RunRequest(team_id=tid, session_id=sid, user_id=uid, content="turn 2 bad", thread_id=sid),
        model=_EchoModel(reply="wrong answer"),
    )

    base_ts = datetime.now(UTC) - timedelta(minutes=1)
    async with database.session() as db:
        u1 = await session_service.store_message(
            db,
            team_id=tid,
            session_id=sid,
            author_id=uid,
            role=MessageRole.USER,
            kind=MessageKind.MESSAGE,
            content="turn 1",
        )
        u1.created_at = base_ts
        u1.thread_id = sid
        u1.checkpoint_id = cp_before_t1
        a1 = await session_service.store_message(
            db,
            team_id=tid,
            session_id=sid,
            author_id=None,
            role=MessageRole.ASSISTANT,
            kind=MessageKind.MESSAGE,
            content="first answer",
        )
        a1.created_at = base_ts + timedelta(seconds=1)
        u2 = await session_service.store_message(
            db,
            team_id=tid,
            session_id=sid,
            author_id=uid,
            role=MessageRole.USER,
            kind=MessageKind.MESSAGE,
            content="turn 2 bad",
        )
        u2.created_at = base_ts + timedelta(seconds=2)
        u2.thread_id = sid
        u2.checkpoint_id = cp_before_t2
        a2 = await session_service.store_message(
            db,
            team_id=tid,
            session_id=sid,
            author_id=None,
            role=MessageRole.ASSISTANT,
            kind=MessageKind.MESSAGE,
            content="wrong answer",
        )
        a2.created_at = base_ts + timedelta(seconds=3)
        db.add(
            SessionPendingMessage(
                session_id=sid,
                team_id=tid,
                user_id=uid,
                content="queued follow-up",
                status="queued",
            )
        )
        u2_id, a1_id = str(u2.id), str(a1.id)
        await db.commit()

    # Non-user message -> 422.
    bad = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{main_id}/rewind",
        headers=headers,
        json={"message_id": a1_id},
    )
    assert bad.status_code == 422

    # Active lease -> 409.
    async with database.session() as db:
        db.add(
            SessionTurnLease(
                lock_name=f"session_turn:{main_id}",
                holder_id=uuid.uuid4(),
                expires_at=datetime.now(UTC) + timedelta(minutes=2),
            )
        )
        await db.commit()
    busy = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{main_id}/rewind",
        headers=headers,
        json={"message_id": u2_id},
    )
    assert busy.status_code == 409

    # Release lease and rewind to u2.
    async with database.session() as db:
        lease = await db.get(SessionTurnLease, f"session_turn:{main_id}")
        if lease is not None:
            await db.delete(lease)
        await db.commit()

    rw = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{main_id}/rewind",
        headers=headers,
        json={"message_id": u2_id},
    )
    assert rw.status_code == 200, rw.text
    rw_data = rw.json()
    assert rw_data["rewound"] is True
    assert rw_data["deleted_count"] == 2
    assert rw_data["restored_content"] == "turn 2 bad"
    new_thread_id = uuid.UUID(rw_data["active_thread_id"])

    # Pending queue cleared and only turn 1 remains in DB.
    async with database.session() as db:
        remaining_msgs = await session_service.list_messages(db, team_id=tid, session_id=sid)
        assert [m.content for m in remaining_msgs] == ["turn 1", "first answer"]
        queued = (
            await db.execute(
                select(SessionPendingMessage).where(SessionPendingMessage.session_id == sid)
            )
        ).scalars().all()
        assert queued == []

    # Forked LangGraph thread contains turn 1 only (not turn 2 bad).
    graph = runtime.build_agent(_EchoModel(), "request_review", tools=())
    snap = await graph.aget_state({"configurable": {"thread_id": str(new_thread_id)}})
    contents = [str(m.content) for m in (snap.values or {}).get("messages", [])]
    assert any("turn 1" in c for c in contents)
    assert not any("turn 2 bad" in c for c in contents)


async def test_guided_compact_and_tool_result_pruning(
    api_client: httpx.AsyncClient,
    database: Database,
    bus: NatsBus,
    settings: Settings,
    scripted_factory: Any,
) -> None:
    recorded: list[str] = []
    scripted_factory(lambda cfg: _EchoModel(reply="Summary focused on API", recorded=recorded))
    token, user_id, team_id, _ = await _setup_user_with_model(api_client)
    headers = auth_header(token)
    main_id = (await api_client.get("/api/v2/conversations", headers=headers)).json()[0]["id"]
    tid = uuid.UUID(team_id)
    sid = uuid.UUID(main_id)
    uid = uuid.UUID(user_id)

    runtime = AgentRuntime(database, bus, settings)
    await runtime.run(
        RunRequest(team_id=tid, session_id=sid, user_id=uid, content="alpha msg", thread_id=sid),
        model=_EchoModel(reply="beta reply"),
    )

    comp = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{main_id}/compact",
        headers=headers,
        json={"instructions": "Keep {JSON} API contract, drop old SQL"},
    )
    assert comp.status_code == 200, comp.text
    assert comp.json()["compacted"] is True
    assert any("Keep {JSON} API contract, drop old SQL" in p for p in recorded)

    # ToolResultPruningMiddleware keeps last 4 tool messages intact and prunes older >2000 chars.
    mw = ToolResultPruningMiddleware(keep_recent_tools=4, max_chars=2000, preview_head=400)
    big_old = "X" * 3500
    messages = [
        HumanMessage(content="hi"),
        ToolMessage(content=big_old, tool_call_id="tc-old", name="web_fetch"),
        *[
            ToolMessage(content="Y" * 2500, tool_call_id=f"tc-{i}", name="read_file")
            for i in range(4)
        ],
    ]
    pruned, changed = mw._prune_messages(messages)
    assert changed is True
    assert "older tool output pruned" in str(pruned[1].content)
    assert len(str(pruned[1].content)) < 700
    # Original message object untouched.
    assert messages[1].content == big_old
    # Last 4 tool messages stay untouched.
    for i in range(2, 6):
        assert pruned[i].content == "Y" * 2500


async def test_cron_routes_to_ovo_main_with_sse_and_respects_no_action_silence(
    api_client: httpx.AsyncClient, database: Database, bus: NatsBus, settings: Settings
) -> None:
    token, user_id, team_id, _ = await _setup_user_with_model(api_client)
    headers = auth_header(token)
    main_id = (await api_client.get("/api/v2/conversations", headers=headers)).json()[0]["id"]

    received_events: list[dict[str, Any]] = []

    async def _on_event(msg: Any) -> None:
        received_events.append(json.loads(msg.data.decode("utf-8")))

    sub = await bus.subscribe(team_session_events_subject(team_id, main_id), _on_event)
    try:
        # 1) Normal cron saves its output into AutomationRun.detail (Option B),
        # never auto-posting into the OvO main chat.
        worker = AutomationsWorker(
            settings,
            database,
            bus,
            model_factory=lambda cfg: _EchoModel(reply="我已经把报告推到 Slack 群啦"),
        )
        async with database.session() as db:
            job = AutomationJob(
                team_id=uuid.UUID(team_id),
                kind="cron",
                name="Daily Slack Report",
                payload={"user_id": user_id, "prompt": "Send report to Slack"},
                cron_expression="0 9 * * *",
                scheduled_at=datetime.now(UTC) + timedelta(hours=1),
            )
            db.add(job)
            await db.flush()
            run = AutomationRun(
                team_id=uuid.UUID(team_id),
                job_id=job.id,
                kind="cron",
                status="running",
                started_at=datetime.now(UTC),
            )
            db.add(run)
            await db.commit()
            job_id = job.id
            run_id = run.id

        await worker._run_cron(
            {
                "team_id": team_id,
                "name": "Daily Slack Report",
                "payload": {"user_id": user_id, "prompt": "Send report to Slack"},
            },
            {
                "id": str(job_id),
                "kind": "cron",
                "name": "Daily Slack Report",
                "payload": {"user_id": user_id, "prompt": "Send report to Slack"},
            },
            run_id,
        )
        await asyncio.sleep(0.1)

        async with database.session() as db:
            msgs = await session_service.list_messages(
                db, team_id=uuid.UUID(team_id), session_id=uuid.UUID(main_id)
            )
            assert len(msgs) == 0, "cron output must not auto-post to OvO main chat"
            run_row = await db.get(AutomationRun, run_id)
            assert run_row is not None and run_row.detail is not None
            detail = run_row.detail
            assert detail["final_text"] == "我已经把报告推到 Slack 群啦"
            assert detail["no_action"] is False
            assert detail["read_at"] is None
            assert detail["thread_id"] != str(run_id)
            assert detail["session_id"] == main_id
        assert any(
            e.get("type") == "automation.run.completed" for e in received_events
        ), received_events

        # 2) NO_ACTION cron is silent in history too (no_action=True) and never
        # adds a message to OvO.
        silent_worker = AutomationsWorker(
            settings,
            database,
            bus,
            model_factory=lambda cfg: _NoActionCronModel(),
        )
        async with database.session() as db:
            silent_run = AutomationRun(
                team_id=uuid.UUID(team_id),
                job_id=job_id,
                kind="cron",
                status="running",
                started_at=datetime.now(UTC),
            )
            db.add(silent_run)
            await db.commit()
            silent_run_id = silent_run.id
        await silent_worker._run_cron(
            {
                "team_id": team_id,
                "name": "Quiet Check",
                "payload": {"user_id": user_id, "prompt": "Check health"},
            },
            {
                "id": str(job_id),
                "kind": "cron",
                "name": "Quiet Check",
                "payload": {"user_id": user_id, "prompt": "Check health"},
            },
            silent_run_id,
        )
        async with database.session() as db:
            msgs_after = await session_service.list_messages(
                db, team_id=uuid.UUID(team_id), session_id=uuid.UUID(main_id)
            )
            assert len(msgs_after) == 0, f"expected silence, got {len(msgs_after)} messages"
            silent_row = await db.get(AutomationRun, silent_run_id)
            assert silent_row is not None and silent_row.detail is not None
            assert silent_row.detail["no_action"] is True
    finally:
        await sub.unsubscribe()
