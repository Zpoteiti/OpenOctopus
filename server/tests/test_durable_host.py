from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from dbos._dbos_config import translate_dbos_config_to_config_file

import openctopus_server.chat.durable as durable
from openctopus_server.chat.agent import AgentRun
from openctopus_server.chat.durable import DBOS_MAX_EXECUTOR_THREADS, DurableHost, dbos_config
from openctopus_server.chat.types import TurnStart


def test_dbos_config_bounds_executor_threads() -> None:
    url = "postgresql+psycopg://openoctopus:secret@postgres:5432/openoctopus"
    config = dbos_config(url)

    assert config["max_executor_threads"] == DBOS_MAX_EXECUTOR_THREADS
    assert 1 <= DBOS_MAX_EXECUTOR_THREADS <= 64
    assert config["system_database_url"] == url

    translated = translate_dbos_config_to_config_file(config)
    assert translated["runtimeConfig"]["max_executor_threads"] == DBOS_MAX_EXECUTOR_THREADS


async def test_durable_host_start_passes_bounded_max_executor_threads(
    pg_engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_configs: list[dict[str, object]] = []
    registered_queues: list[tuple[str, dict[str, object]]] = []
    launched = False

    class _FakeDBOS:
        def __init__(self, *, config: dict[str, object]) -> None:
            captured_configs.append(dict(config))

        @staticmethod
        def launch() -> None:
            nonlocal launched
            launched = True

        @staticmethod
        async def register_queue_async(name: str, **kwargs: object) -> None:
            registered_queues.append((name, kwargs))

    runtime = SimpleNamespace(engine=pg_engine, _model_configurations={})
    host = DurableHost(runtime)  # type: ignore[arg-type]

    monkeypatch.setattr(durable, "DBOS", _FakeDBOS)
    monkeypatch.setattr(host, "apply_cancellations", AsyncMock())

    previous_runtime = durable._runtime
    try:
        await host._start()
    finally:
        durable._runtime = previous_runtime

    assert launched is True
    assert len(captured_configs) == 1
    assert captured_configs[0]["max_executor_threads"] == DBOS_MAX_EXECUTOR_THREADS
    assert [name for name, _ in registered_queues] == [
        "oo-conversations",
        "oo-maintenance",
        "oo-cron",
    ]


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
