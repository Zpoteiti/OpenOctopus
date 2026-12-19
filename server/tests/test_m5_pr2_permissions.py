"""M5-PR2: conversation permission modes, durable HITL interactions, and parsers."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.chat.command_prefix import (
    matches_approved_prefix,
    suggest_prefix,
)
from openctopus_server.chat.interactions import (
    adjudicate_tool_call,
    load_policy_fields,
    parse_channel_decision,
)
from openctopus_server.chat.runner import (
    ChatRuntime,
    _CompletedProviderTurn,
    _SessionState,
    wake_interaction,
)
from openctopus_server.chat.types import TurnStart
from openctopus_server.db.models import Message, Session, TurnInteraction, TurnRun, User
from openctopus_server.devices.mcp_routes import OwnerMcpSnapshot
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.services import interactions as interaction_store

# --- command prefix parser ---------------------------------------------------


@pytest.mark.parametrize(
    ("command", "expected_kind", "expected_prefix"),
    [
        ("git status", "safe", "git status"),
        ("git status --short", "safe", "git status"),
        ("docker ps", "safe", "docker ps"),
        ("ls -la", "safe", "ls"),
        ("ls", "safe", "ls"),
        ("cat file.txt | grep x", "opaque", None),
        ("cat a && cat b", "opaque", None),
        ("cat a || echo b", "opaque", None),
        ("echo hi > out.txt", "opaque", None),
        ("echo hi 2> err.txt", "opaque", None),
        ("echo $(whoami)", "opaque", None),
        ("echo `whoami`", "opaque", None),
        ("cat f1; cat f2", "opaque", None),
        ("python -c 'import os; print(os.listdir())'", "opaque", None),
        ("python3 -c print(1)", "opaque", None),
        ("node -e 'process.exit(0)'", "opaque", None),
        ("bash -c 'rm -rf /tmp/x'", "opaque", None),
        ("sh -c 'ls'", "opaque", None),
        ("zsh -c 'ls'", "opaque", None),
        ("pwsh -c 'Get-Process'", "opaque", None),
        ("eval '$CMD'", "opaque", None),
        ("sudo python -c 'print(1)'", "opaque", None),
        ("xargs bash -c 'ls'", "opaque", None),
        ("python script.py", "safe", "python script.py"),
        ("git commit -m 'msg'", "safe", "git commit"),
        ("systemctl restart nginx", "safe", "systemctl restart"),
        ("docker compose up -d", "safe", "docker compose"),
        ("rm -rf /tmp/x", "safe", "rm"),
        ("cat <<EOF\nbody\nEOF", "opaque", None),
        ("nohup long-job &", "opaque", None),
        ("", "opaque", None),
        ("  ", "opaque", None),
        ("git status 'unclosed", "opaque", None),
    ],
)
def test_suggest_prefix_lexical_rules(
    command: str, expected_kind: str, expected_prefix: str | None
) -> None:
    suggestion = suggest_prefix(command)
    assert suggestion.kind == expected_kind
    assert suggestion.prefix == expected_prefix


def test_matches_approved_prefix_requires_token_prefix() -> None:
    assert matches_approved_prefix("git status --short", ("git", "status")) is True
    assert matches_approved_prefix("git status", ("git", "status")) is True
    assert matches_approved_prefix("git diff", ("git", "status")) is False
    assert matches_approved_prefix("status", ("git", "status")) is False
    assert matches_approved_prefix("ls -la", ("ls",)) is True
    assert matches_approved_prefix("git status | grep x", ("git", "status")) is False


# --- adjudication ------------------------------------------------------------


def _policy(mode: str = "request_review", prefixes: list[list[str]] | None = None) -> Any:
    return load_policy_fields(mode, prefixes)


def test_read_only_blocks_exec_and_file_mutations() -> None:
    adjudication = adjudicate_tool_call(
        policy=_policy("read_only"),
        tool_name="exec",
        tool_args={"command": "ls"},
        unattended=False,
    )
    assert adjudication.verdict == "denied_read_only"
    write = adjudicate_tool_call(
        policy=_policy("read_only"),
        tool_name="write_file",
        tool_args={"path": "a.txt"},
        unattended=False,
    )
    assert write.verdict == "denied_read_only"
    read = adjudicate_tool_call(
        policy=_policy("read_only"),
        tool_name="read_file",
        tool_args={"path": "a.txt"},
        unattended=False,
    )
    assert read.verdict == "auto_allowed"


def test_turbo_allows_without_approval() -> None:
    adjudication = adjudicate_tool_call(
        policy=_policy("turbo"),
        tool_name="exec",
        tool_args={"command": "ls"},
        unattended=False,
    )
    assert adjudication.verdict == "auto_allowed"


def test_request_review_suspends_and_offers_prefix_for_safe_commands() -> None:
    adjudication = adjudicate_tool_call(
        policy=_policy("request_review"),
        tool_name="exec",
        tool_args={"command": "git status"},
        unattended=False,
    )
    assert adjudication.verdict == "needs_approval"
    assert adjudication.suggestion is not None
    assert adjudication.suggestion.kind == "safe"
    assert adjudication.suggestion.prefix == "git status"


def test_request_review_never_offers_prefix_for_opaque_commands() -> None:
    adjudication = adjudicate_tool_call(
        policy=_policy("request_review"),
        tool_name="exec",
        tool_args={"command": "python -c 'print(1)'"},
        unattended=False,
    )
    assert adjudication.verdict == "needs_approval"
    assert adjudication.suggestion is not None
    assert adjudication.suggestion.kind == "opaque"


def test_session_approved_prefix_auto_allows_matching_commands() -> None:
    adjudication = adjudicate_tool_call(
        policy=_policy("request_review", prefixes=[["git", "status"]]),
        tool_name="exec",
        tool_args={"command": "git status --short"},
        unattended=False,
    )
    assert adjudication.verdict == "approved_prefix"


def test_unattended_downgrades_ask_to_deny() -> None:
    adjudication = adjudicate_tool_call(
        policy=_policy("request_review"),
        tool_name="exec",
        tool_args={"command": "ls"},
        unattended=True,
    )
    assert adjudication.verdict == "denied_unattended"


def test_judge_escalation_forces_approval_even_in_turbo() -> None:
    adjudication = adjudicate_tool_call(
        policy=_policy("turbo"),
        tool_name="exec",
        tool_args={"command": "ls"},
        unattended=False,
        judge_escalation=True,
    )
    assert adjudication.verdict == "needs_approval"


def test_l1_device_deny_skips_the_card() -> None:
    adjudication = adjudicate_tool_call(
        policy=_policy("request_review"),
        tool_name="exec",
        tool_args={"command": "ls"},
        unattended=False,
        device_exec_allowed=False,
    )
    assert adjudication.verdict == "auto_allowed"


# --- IM channel decision parsing ----------------------------------------------


def test_parse_channel_decision_for_tool_approval() -> None:
    payload = {"tool_name": "exec", "command": "ls"}
    assert parse_channel_decision("approve", kind="tool_approval", payload=payload) == {
        "decision": "approve"
    }
    assert parse_channel_decision("DENY", kind="tool_approval", payload=payload) == {
        "decision": "deny"
    }
    assert parse_channel_decision("maybe later", kind="tool_approval", payload=payload) is None


def test_parse_channel_decision_for_ask_user() -> None:
    payload = {
        "questions": [
            {
                "header": "color",
                "question": "Pick one",
                "multi_select": False,
                "options": [{"label": "Red"}, {"label": "Blue"}],
            },
            {
                "header": "size",
                "question": "Pick sizes",
                "multi_select": True,
                "options": [{"label": "S"}, {"label": "M"}, {"label": "L"}],
            },
        ]
    }
    parsed = parse_channel_decision("1, 3, 4, 5", kind="ask_user", payload=payload)
    assert parsed == {
        "answers": [
            {"header": "color", "selected": ["Red"], "custom_answer": None},
            {"header": "size", "selected": ["S", "M", "L"], "custom_answer": None},
        ]
    }
    assert parse_channel_decision("skip", kind="ask_user", payload=payload) == {
        "cancelled": True
    }
    assert parse_channel_decision("hello", kind="ask_user", payload=payload) is None


# --- runtime gates ------------------------------------------------------------


def _completed_provider_turn(
    turn: TurnStart,
    user_id: UUID,
    current_channel: str = "web",
) -> _CompletedProviderTurn:
    assistant = Message(
        id=uuid4(),
        session_id=turn.session_id,
        message_kind="assistant",
        content=[{"type": "text", "text": "working"}],
    )
    return _CompletedProviderTurn(
        turn,
        assistant,
        user_id,
        {},
        OwnerMcpSnapshot(schemas=(), routes=(), shape_key=""),
        current_channel,  # type: ignore[arg-type]
        str(turn.session_id),
        None,
        None,
        "personal",
        None,
        None,
        None,
        True,
        (),
        (),
    )


async def _seed_session(
    pg_engine: Any,
    *,
    permission_mode: str = "request_review",
    channel: str = "web",
) -> tuple[UUID, UUID, UUID]:
    user_id = uuid4()
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        db.add(
            User(
                id=user_id,
                email=f"m5pr2-{uuid4()}@test.com",
                password_hash="h",
                name="M5",
            )
        )
        await db.flush()
        session = Session(
            id=uuid4(),
            user_id=user_id,
            session_key=f"{channel}:{uuid4()}",
            channel=channel,
            chat_id=f"chat-{uuid4()}",
            title="M5",
            permission_mode=permission_mode,
        )
        db.add(session)
        await db.flush()
        turn = TurnRun(
            id=uuid4(),
            session_id=session.id,
            invoker_user_id=user_id,
            runner_instance_id=uuid4(),
            status="running",
            tool_profile="owner_full",
        )
        db.add(turn)
        await db.commit()
        return user_id, session.id, turn.id


def _turn_start(session_id: UUID, turn_id: UUID, user_id: UUID) -> TurnStart:
    return TurnStart(
        session_id=session_id,
        turn_id=turn_id,
        message_ids=(),
        effort=None,
        tool_profile="owner_full",
        invoker_user_id=user_id,
    )


async def test_read_only_gate_denies_exec_without_a_card(pg_engine: Any) -> None:
    user_id, session_id, turn_id = await _seed_session(pg_engine, permission_mode="read_only")
    runtime = ChatRuntime(pg_engine)
    turn = _turn_start(session_id, turn_id, user_id)
    completed = _completed_provider_turn(turn, user_id)
    state = runtime._states.setdefault(session_id, _SessionState(session_id=session_id))

    denial, verdict = await runtime._gate_tool_call(
        state=state,
        completed=completed,
        turn=turn,
        tool_id="tool-1",
        tool_name="exec",
        tool_input={"command": "ls", "openoctopus_device": "laptop"},
    )
    assert denial is not None
    assert denial.code is ErrorCode.PERMISSION_MODE_READ_ONLY
    assert verdict == "auto_allowed"
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        rows = await interaction_store.list_pending_for_session(db, session_id=session_id)
    assert rows == []


async def test_unattended_gate_denies_without_a_card(pg_engine: Any) -> None:
    user_id, session_id, turn_id = await _seed_session(pg_engine, channel="cron")
    runtime = ChatRuntime(pg_engine)
    turn = _turn_start(session_id, turn_id, user_id)
    completed = _completed_provider_turn(turn, user_id, current_channel="cron")
    state = runtime._states.setdefault(session_id, _SessionState(session_id=session_id))

    denial, verdict = await runtime._gate_tool_call(
        state=state,
        completed=completed,
        turn=turn,
        tool_id="tool-1",
        tool_name="exec",
        tool_input={"command": "ls", "openoctopus_device": "laptop"},
    )
    assert denial is not None
    assert denial.code is ErrorCode.PERMISSION_DENIED_UNATTENDED
    assert verdict == "auto_allowed"
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        rows = await interaction_store.list_pending_for_session(db, session_id=session_id)
    assert rows == []


async def test_request_review_gate_suspends_and_wakes(pg_engine: Any) -> None:
    user_id, session_id, turn_id = await _seed_session(pg_engine)
    runtime = ChatRuntime(pg_engine)
    turn = _turn_start(session_id, turn_id, user_id)
    completed = _completed_provider_turn(turn, user_id)
    state = runtime._states.setdefault(session_id, _SessionState(session_id=session_id))

    gate_task = asyncio.create_task(
        runtime._gate_tool_call(
            state=state,
            completed=completed,
            turn=turn,
            tool_id="tool-1",
            tool_name="exec",
            tool_input={"command": "ls", "openoctopus_device": "laptop"},
        )
    )
    for _ in range(100):
        async with AsyncSession(pg_engine, expire_on_commit=False) as db:
            rows = await interaction_store.list_pending_for_session(db, session_id=session_id)
        if rows:
            break
        await asyncio.sleep(0.05)
    assert rows, "the gate must persist a pending approval interaction"
    interaction = rows[0]
    assert interaction.kind == "tool_approval"
    assert interaction.payload["tool_name"] == "exec"
    assert interaction.payload["command"] == "ls"
    assert interaction.payload["device"] == "laptop"
    assert interaction.payload["prefix"]["kind"] == "safe"

    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        fresh = await interaction_store.get(db, interaction_id=interaction.id)
        assert fresh is not None
        await interaction_store.resolve(
            db, interaction=fresh, response={"decision": "approve"}
        )
    assert wake_interaction(interaction.id) is True

    denial, verdict = await asyncio.wait_for(gate_task, timeout=5)
    assert denial is None
    assert verdict == "approved_once"


async def test_request_review_gate_records_user_denial(pg_engine: Any) -> None:
    user_id, session_id, turn_id = await _seed_session(pg_engine)
    runtime = ChatRuntime(pg_engine)
    turn = _turn_start(session_id, turn_id, user_id)
    completed = _completed_provider_turn(turn, user_id)
    state = runtime._states.setdefault(session_id, _SessionState(session_id=session_id))

    gate_task = asyncio.create_task(
        runtime._gate_tool_call(
            state=state,
            completed=completed,
            turn=turn,
            tool_id="tool-1",
            tool_name="exec",
            tool_input={"command": "rm -rf build", "openoctopus_device": "laptop"},
        )
    )
    for _ in range(100):
        async with AsyncSession(pg_engine, expire_on_commit=False) as db:
            rows = await interaction_store.list_pending_for_session(db, session_id=session_id)
        if rows:
            break
        await asyncio.sleep(0.05)
    assert rows
    interaction = rows[0]
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        fresh = await interaction_store.get(db, interaction_id=interaction.id)
        assert fresh is not None
        await interaction_store.resolve(db, interaction=fresh, response={"decision": "deny"})
    wake_interaction(interaction.id)

    denial, verdict = await asyncio.wait_for(gate_task, timeout=5)
    assert denial is not None
    assert denial.code is ErrorCode.PERMISSION_DENIED_BY_USER
    assert verdict == "auto_allowed"

    from sqlalchemy import select

    from openctopus_server.db.models import AgentSelfAuditLog

    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        audits = (
            (
                await db.execute(
                    select(AgentSelfAuditLog).where(
                        AgentSelfAuditLog.session_id == session_id
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(audits) == 1
    assert audits[0].action == "device.exec"
    assert audits[0].status == "denied"
    assert "verdict=denied_by_user" in audits[0].summary


# --- API contract --------------------------------------------------------------


async def _register(client: Any, email: str) -> dict[str, Any]:
    response = await client.post(
        "/api/auth/register",
        json={"email": email, "password": "testpassword", "name": email.split("@")[0]},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_session_permission_mode_patch_and_response(
    user_client: Any, pg_engine: Any
) -> None:
    identity = await _register(user_client, "perm@test.com")
    headers = {"Authorization": f"Bearer {identity['jwt']}"}
    user_id = UUID(identity["user"]["id"])

    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        session = Session(
            id=uuid4(),
            user_id=user_id,
            session_key=f"web:{uuid4()}",
            channel="web",
            chat_id=f"chat-{uuid4()}",
            title="Perm",
        )
        db.add(session)
        await db.commit()
        session_id = session.id

    patched = await user_client.patch(
        f"/api/sessions/{session_id}",
        headers=headers,
        json={"permission_mode": "turbo"},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["permission_mode"] == "turbo"
    assert patched.json()["session_approved_prefixes"] == []

    listed = await user_client.get("/api/sessions", headers=headers)
    assert listed.status_code == 200
    assert listed.json()[0]["permission_mode"] == "turbo"


async def test_interaction_respond_endpoint_resolves_pending_row(
    user_client: Any, pg_engine: Any
) -> None:
    identity = await _register(user_client, "interact@test.com")
    headers = {"Authorization": f"Bearer {identity['jwt']}"}
    user_id = UUID(identity["user"]["id"])

    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        session = Session(
            id=uuid4(),
            user_id=user_id,
            session_key=f"web:{uuid4()}",
            channel="web",
            chat_id=f"chat-{uuid4()}",
            title="Interact",
        )
        db.add(session)
        await db.flush()
        turn = TurnRun(
            id=uuid4(),
            session_id=session.id,
            invoker_user_id=user_id,
            runner_instance_id=uuid4(),
            status="running",
            tool_profile="owner_full",
        )
        db.add(turn)
        await db.flush()
        interaction = TurnInteraction(
            session_id=session.id,
            turn_id=turn.id,
            user_id=user_id,
            kind="tool_approval",
            status="pending",
            payload={"tool_use_id": "t1", "tool_name": "exec", "command": "ls"},
            expires_at=datetime.now(UTC) + timedelta(minutes=30),
        )
        db.add(interaction)
        await db.commit()
        interaction_id = interaction.id
        session_id = session.id

    pending = await user_client.get(
        f"/api/sessions/{session_id}/interactions/pending", headers=headers
    )
    assert pending.status_code == 200
    assert len(pending.json()) == 1
    assert pending.json()[0]["id"] == str(interaction_id)

    responded = await user_client.post(
        f"/api/sessions/{session_id}/interactions/{interaction_id}/respond",
        headers=headers,
        json={"decision": "approve"},
    )
    assert responded.status_code == 200, responded.text
    body = responded.json()
    assert body["status"] == "resolved"
    assert body["response"] == {"decision": "approve"}

    again = await user_client.post(
        f"/api/sessions/{session_id}/interactions/{interaction_id}/respond",
        headers=headers,
        json={"decision": "deny"},
    )
    assert again.status_code == 200
    assert again.json()["response"] == {"decision": "approve"}

# --- AskUser answerer + IM ingress consumption ---------------------------------


async def test_ask_user_answerer_cancels_for_unattended_triggers(pg_engine: Any) -> None:
    from openctopus_server.chat.agent import AgentRun

    user_id, session_id, turn_id = await _seed_session(pg_engine, channel="heartbeat")
    runtime = ChatRuntime(pg_engine)
    turn = _turn_start(session_id, turn_id, user_id)
    completed = _completed_provider_turn(turn, user_id, current_channel="heartbeat")
    run = AgentRun(runtime=runtime, state=_SessionState(session_id=session_id), turn=turn)
    run.user_id = user_id
    run.completed = completed

    request = _ask_user_request()
    response = await runtime._answer_ask_user(run=run, request=request)
    assert response.cancelled is True
    assert response.answers == ()


async def test_ingress_consumes_pending_interaction_decision(pg_engine: Any) -> None:
    """The channel ingress resolves a pending interaction from an IM reply."""

    from openctopus_server.channels.ingress import _consume_pending_interaction_decision
    from openctopus_server.db.models import TurnRun

    user_id = uuid4()
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        db.add(User(id=user_id, email=f"ing-{uuid4()}@test.com", password_hash="h", name="ING"))
        await db.flush()
        session = Session(
            id=uuid4(),
            user_id=user_id,
            session_key=f"discord:{uuid4()}",
            channel="discord",
            chat_id=f"chat-{uuid4()}",
            title="ING",
        )
        db.add(session)
        await db.flush()
        turn = TurnRun(
            id=uuid4(),
            session_id=session.id,
            invoker_user_id=user_id,
            runner_instance_id=uuid4(),
            status="running",
            tool_profile="owner_full",
        )
        db.add(turn)
        await db.flush()
        interaction = TurnInteraction(
            session_id=session.id,
            turn_id=turn.id,
            user_id=user_id,
            kind="tool_approval",
            status="pending",
            payload={"tool_use_id": "t1", "tool_name": "exec", "command": "ls"},
            expires_at=datetime.now(UTC) + timedelta(minutes=30),
        )
        db.add(interaction)
        await db.commit()
        session_id = session.id
        interaction_id = interaction.id

    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        outcome = await _consume_pending_interaction_decision(
            db=db,
            session_id=session_id,
            text="approve",
            message_id=uuid4(),
        )
    assert outcome is not None
    assert outcome.result.disposition == "ignored"
    assert outcome.result.reason == "interaction_decision_consumed"

    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        row = await interaction_store.get(db, interaction_id=interaction_id)
    assert row is not None
    assert row.status == "resolved"
    assert row.response == {"decision": "approve"}

    # An unparseable reply leaves the interaction pending for the normal flow.
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        fresh = await db.get(TurnInteraction, interaction_id)
        assert fresh is not None
        fresh.status = "pending"
        fresh.response = None
        fresh.resolved_at = None
        await db.commit()
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        outcome = await _consume_pending_interaction_decision(
            db=db,
            session_id=session_id,
            text="hello there",
            message_id=uuid4(),
        )
    assert outcome is None


def _ask_user_request() -> Any:
    from pydantic_ai_harness.ask_user import AskUserRequest, Question, QuestionOption

    return AskUserRequest(
        questions=(
            Question(
                header="color",
                question="Pick one",
                options=(QuestionOption(label="Red"), QuestionOption(label="Blue")),
            ),
        ),
        id="ask-1",
    )
