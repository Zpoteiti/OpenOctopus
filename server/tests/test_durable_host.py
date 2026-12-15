from __future__ import annotations

import asyncio
import logging
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.chat.agent import AgentRun
from openctopus_server.chat.durable import DurableHost, enqueue_turn
from openctopus_server.chat.runner import ChatRuntime
from openctopus_server.chat.types import TurnStart
from openctopus_server.db.models import Session, TurnRun, User, WorkflowCancellation


async def test_pure_async_durable_host_adds_zero_os_threads(pg_engine) -> None:
    runtime = ChatRuntime(pg_engine)
    before_threads = threading.active_count()
    await runtime.durable.start()
    try:
        after_threads = threading.active_count()
        assert after_threads == before_threads
        assert runtime.durable.started is True
    finally:
        await runtime.close()


async def test_enqueue_turn_wakes_only_on_commit_not_rollback(pg_engine) -> None:
    runtime = ChatRuntime(pg_engine)
    started_turns: list[TurnStart] = []

    def _capture(turn: TurnStart) -> asyncio.Task[None]:
        started_turns.append(turn)
        return asyncio.create_task(asyncio.sleep(0))

    runtime.durable._ensure_session_task = _capture  # type: ignore[method-assign]
    await runtime.durable.start()
    try:
        async with AsyncSession(pg_engine, expire_on_commit=False) as db:
            user = User(email="commit@test.com", name="Commit", password_hash="x")
            db.add(user)
            await db.flush()
            session = Session(
                user_id=user.id,
                session_key=f"web:{uuid4()}",
                channel="web",
                chat_id="c1",
            )
            db.add(session)
            await db.flush()
            await db.commit()

        # Rolled-back turn must NOT wake the coordinator.
        async with AsyncSession(pg_engine, expire_on_commit=False) as db:
            rolled_turn_id = uuid4()
            db.add(
                TurnRun(
                    id=rolled_turn_id,
                    session_id=session.id,
                    invoker_user_id=user.id,
                    runner_instance_id=runtime.runner_instance_id,
                    status="running",
                    tool_profile="owner_full",
                )
            )
            await db.flush()
            await enqueue_turn(
                db, TurnStart(session.id, rolled_turn_id, (), None, invoker_user_id=user.id)
            )
            await db.rollback()
        await asyncio.sleep(0.02)
        assert started_turns == []

        # Committed turn MUST wake the coordinator immediately.
        async with AsyncSession(pg_engine, expire_on_commit=False) as db:
            ok_turn_id = uuid4()
            db.add(
                TurnRun(
                    id=ok_turn_id,
                    session_id=session.id,
                    invoker_user_id=user.id,
                    runner_instance_id=runtime.runner_instance_id,
                    status="running",
                    tool_profile="owner_full",
                )
            )
            await db.flush()
            await enqueue_turn(
                db, TurnStart(session.id, ok_turn_id, (), None, invoker_user_id=user.id)
            )
            await db.commit()
        await asyncio.sleep(0.02)
        assert [t.turn_id for t in started_turns] == [ok_turn_id]
    finally:
        await runtime.close()


async def test_apply_cancellations_marks_applied_and_scopes_to_session(pg_engine) -> None:
    runtime = ChatRuntime(pg_engine)
    await runtime.durable.start()
    try:
        sid1, sid2 = uuid4(), uuid4()
        async with AsyncSession(pg_engine, expire_on_commit=False) as db:
            db.add_all(
                [
                    WorkflowCancellation(workflow_id="wf-1", session_id=sid1, applied_at=None),
                    WorkflowCancellation(workflow_id="wf-2", session_id=sid2, applied_at=None),
                ]
            )
            await db.commit()

        await runtime.durable.apply_cancellations(sid1)
        async with AsyncSession(pg_engine, expire_on_commit=False) as db:
            c1 = await db.get(WorkflowCancellation, "wf-1")
            c2 = await db.get(WorkflowCancellation, "wf-2")
            assert c1 is not None and c1.applied_at is not None
            assert c2 is not None and c2.applied_at is None
    finally:
        await runtime.close()


async def test_agent_run_logs_exception_on_failure(caplog: pytest.LogCaptureFixture) -> None:
    session_id = uuid4()
    turn_id = uuid4()
    turn = TurnStart(
        session_id=session_id,
        turn_id=turn_id,
        message_ids=(uuid4(),),
        effort=None,
    )
    runtime = SimpleNamespace(
        runner_instance_id=uuid4(),
        engine=Mock(),
        _agent_runs={},
        _session_invoker_id=AsyncMock(side_effect=RuntimeError("can't start new thread")),
        _fail_preflight=AsyncMock(),
        _fail_unexpected_chain=AsyncMock(),
    )
    state = SimpleNamespace()
    agent_run = AgentRun(
        runtime=runtime,  # type: ignore[arg-type]
        state=state,  # type: ignore[arg-type]
        turn=turn,
        model_revision="rev-test",
    )

    with caplog.at_level(logging.ERROR, logger="openctopus_server.chat.agent"):
        result = await agent_run.run()

    assert result is None
    runtime._fail_preflight.assert_awaited_once()
    assert str(turn_id) not in runtime._agent_runs
    assert any(
        "Agent run failed" in record.getMessage()
        and str(session_id) in record.getMessage()
        and str(turn_id) in record.getMessage()
        and "RuntimeError: can't start new thread" in (record.exc_text or "")
        for record in caplog.records
    )
