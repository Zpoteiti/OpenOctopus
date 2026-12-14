from __future__ import annotations

import json
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx2
import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.automations.heartbeat import (
    HEARTBEAT_MAX_BYTES,
    HEARTBEAT_MAX_CODEPOINTS,
    HeartbeatEvaluation,
    HeartbeatPhaseTwoRequest,
    HeartbeatPulse,
    build_heartbeat_phase_two_text,
    extract_active_tasks,
    load_heartbeat_document,
    parse_heartbeat_tasks,
)
from openctopus_server.chat.runner import ChatRuntime
from openctopus_server.db.models import (
    Message,
    PendingMessage,
    Session,
    SystemConfig,
    TurnRun,
    User,
)
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import WorkspaceError
from openctopus_server.provider.models import build_model
from openctopus_server.provider.policy import PolicyModel
from openctopus_server.services.heartbeat import publish_heartbeat_phase_two


@pytest.mark.parametrize(
    ("document", "expected"),
    [
        ("", None),
        ("# Heartbeat\n\n## Notes\nhello\n", None),
        ("# Heartbeat\n\n## Active tasks\n- wrong case\n", None),
        (
            "# Heartbeat\n\n<!--\n## Active Tasks\n- hidden\n-->\n",
            None,
        ),
        (
            "# Heartbeat\n\n```markdown\n## Active Tasks\n- hidden\n```\n",
            None,
        ),
        (
            "# Heartbeat\n\n## Active Tasks\n\n<!-- comment only -->\n\n## Notes\nignored\n",
            None,
        ),
        (
            "# Heartbeat\n\n## Active Tasks\n- inspect blockers\n\n"
            "### Detail\nkeep this\n\n## Notes\nignored\n",
            "- inspect blockers\n\n### Detail\nkeep this",
        ),
        (
            "# Heartbeat\n\n~~~text\n## Active Tasks\n- hidden\n~~~\n"
            "## Active Tasks\n- visible\n",
            "- visible",
        ),
    ],
)
def test_extract_active_tasks_is_deterministic(document: str, expected: str | None) -> None:
    assert extract_active_tasks(document) == expected


class _Workspace:
    def __init__(
        self,
        *,
        size: int = 0,
        data: bytes = b"",
        stat_error: Exception | None = None,
        read_error: Exception | None = None,
    ) -> None:
        self.size = size
        self.data = data
        self.stat_error = stat_error
        self.read_error = read_error
        self.stat_calls = 0
        self.read_calls = 0
        self.read_length: int | None = None

    async def stat(self, db: object, *, user_id: object, path: str) -> object:
        del db, user_id
        self.stat_calls += 1
        assert path == "HEARTBEAT.md"
        if self.stat_error is not None:
            raise self.stat_error
        return SimpleNamespace(size=self.size)

    async def read(
        self,
        db: object,
        *,
        user_id: object,
        path: str,
        offset: int,
        length: int,
    ) -> bytes:
        del db, user_id, offset
        self.read_calls += 1
        self.read_length = length
        assert path == "HEARTBEAT.md"
        if self.read_error is not None:
            raise self.read_error
        return self.data[:length]


async def test_heartbeat_read_stats_before_get_and_uses_one_extra_byte() -> None:
    workspace = _Workspace(
        size=HEARTBEAT_MAX_BYTES,
        data=b"# Heartbeat\n\n## Active Tasks\n- inspect\n",
    )

    result = await load_heartbeat_document(
        object(),  # type: ignore[arg-type]
        workspace,  # type: ignore[arg-type]
        user_id=uuid4(),
    )

    assert result.content is not None
    assert result.reason == "ready"
    assert workspace.stat_calls == 1
    assert workspace.read_calls == 1
    assert workspace.read_length == HEARTBEAT_MAX_BYTES + 1


async def test_heartbeat_read_skips_oversize_without_get() -> None:
    workspace = _Workspace(size=HEARTBEAT_MAX_BYTES + 1)

    result = await load_heartbeat_document(
        object(),  # type: ignore[arg-type]
        workspace,  # type: ignore[arg-type]
        user_id=uuid4(),
    )

    assert result.content is None
    assert result.reason == "too_large"
    assert workspace.read_calls == 0


@pytest.mark.parametrize(
    ("workspace", "reason"),
    [
        (
            _Workspace(
                stat_error=WorkspaceError(
                    ErrorCode.WORKSPACE_NOT_FOUND,
                    "missing",
                )
            ),
            "unavailable",
        ),
        (
            _Workspace(
                size=1,
                read_error=WorkspaceError(
                    ErrorCode.WORKSPACE_STORAGE_UNAVAILABLE,
                    "failed",
                ),
            ),
            "unavailable",
        ),
        (_Workspace(size=1, data=b"\xff"), "invalid_utf8"),
        (
            _Workspace(
                size=HEARTBEAT_MAX_BYTES,
                data=b"x" * (HEARTBEAT_MAX_BYTES + 1),
            ),
            "too_large",
        ),
        (_Workspace(size=1, data=b"xy"), "changed_during_read"),
        (
            _Workspace(
                size=HEARTBEAT_MAX_CODEPOINTS + 1,
                data=b"x" * (HEARTBEAT_MAX_CODEPOINTS + 1),
            ),
            "too_many_codepoints",
        ),
    ],
)
async def test_heartbeat_read_failures_are_closed(
    workspace: _Workspace,
    reason: str,
) -> None:
    result = await load_heartbeat_document(
        object(),  # type: ignore[arg-type]
        workspace,  # type: ignore[arg-type]
        user_id=uuid4(),
    )

    assert result.content is None
    assert result.reason == reason


@pytest.mark.parametrize(
    ("section", "expected"),
    [
        ("", ()),
        ("- inspect blockers\n- review jobs", ("inspect blockers", "review jobs")),
        ("1. preserve text!\n   Keep this detail.\n2. second", ("preserve text!\n   Keep this detail.", "second")),
        ("- [x] completed\n- [ ] pending", ("pending",)),
        ("<!-- - hidden -->\n- visible", ("visible",)),
        ("### Checks\n- inspect", ("inspect",)),
    ],
)
def test_parse_heartbeat_tasks_preserves_original_bodies(section: str, expected: tuple[str, ...]) -> None:
    assert parse_heartbeat_tasks("## Active Tasks\n" + section) == expected


@pytest.mark.parametrize("section", [
    "- " + "x" * 501,
    "\n".join("- " + str(index) for index in range(9)),
    "\n".join("- " + str(index) + "x" * 499 for index in range(5)),
])
def test_parse_heartbeat_tasks_rejects_unbounded_task_sets(section: str) -> None:
    with pytest.raises(ValueError):
        parse_heartbeat_tasks("## Active Tasks\n" + section)






def test_heartbeat_phase_two_message_contains_only_selected_tasks_and_times() -> None:
    request = HeartbeatPhaseTwoRequest(
        user_id=uuid4(),
        now_utc=datetime(2026, 9, 1, 1, 30, tzinfo=UTC),
        local_time=datetime.fromisoformat("2026-09-01T09:30:00+08:00"),
        timezone="Asia/Shanghai",
        tasks=("inspect blockers", "summarize status"),
    )

    text = build_heartbeat_phase_two_text(request)

    assert "2026-09-01T01:30:00Z" in text
    assert "2026-09-01T09:30:00+08:00" in text
    assert "1. inspect blockers" in text
    assert "2. summarize status" in text
    assert "HEARTBEAT.md" not in text












async def test_heartbeat_phase_one_logs_bounded_diagnostics(
    pg_engine: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    user = User(
        id=uuid4(),
        email="heartbeat-diagnostics@test.example",
        password_hash="hash",
        name="Diagnostics",
        timezone="UTC",
    )
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        db.add(user)
        await db.commit()

    workspace = _Workspace(
        size=42,
        data=b"# Heartbeat\n\n## Active Tasks\n- inspect\n",
    )
    runtime = AsyncMock(
        evaluate_heartbeat_decision=AsyncMock(
            return_value=HeartbeatEvaluation(decision=None, reason="invalid_response")
        )
    )
    caplog.set_level("INFO", logger="openctopus_server.automations.heartbeat")
    pulse = HeartbeatPulse(
        engine=pg_engine,
        runtime=runtime,
        workspace_service=workspace,
        publish_phase_two=AsyncMock(),
    )

    from openctopus_server.automations.heartbeat import _HeartbeatUser
    await pulse._process_user(_HeartbeatUser(user.id, user.created_at, user.timezone))

    record = next(
        record for record in caplog.records
        if record.getMessage().startswith("heartbeat phase1 completed")
    )
    assert record.reason_code == "invalid_response"
    assert record.outcome == "skip"
    assert isinstance(record.latency_ms, int)
    assert record.latency_ms >= 0
    assert record.user_id == str(user.id)


class _PublishingRuntime:
    def __init__(self) -> None:
        self.runner_instance_id = uuid4()
        self.scheduled: list[Any] = []
        self.operations: list[Any] = []

    @asynccontextmanager
    async def session_operation(self, session_id: Any):
        self.operations.append(session_id)
        yield

    async def schedule(self, accepted: Any) -> None:
        self.scheduled.append(accepted)


async def test_heartbeat_phase_two_publishes_durably_to_stable_session(
    pg_engine: Any,
) -> None:
    user = User(
        id=uuid4(),
        email="heartbeat-owner@test.example",
        password_hash="hash",
        name="Owner",
        timezone="Asia/Shanghai",
    )
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        db.add(user)
        await db.commit()
    runtime = _PublishingRuntime()
    request = HeartbeatPhaseTwoRequest(
        user_id=user.id,
        now_utc=datetime(2026, 9, 1, 1, 30, tzinfo=UTC),
        local_time=datetime.fromisoformat("2026-09-01T09:30:00+08:00"),
        timezone="Asia/Shanghai",
        tasks=("inspect blockers",),
    )

    accepted = await publish_heartbeat_phase_two(
        pg_engine,
        runtime,  # type: ignore[arg-type]
        request,
    )

    assert accepted
    assert runtime.operations == [user.id]
    assert len(runtime.scheduled) == 1
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        session = await db.get(Session, user.id)
        assert session is not None
        assert session.session_key == f"heartbeat:{user.id}"
        assert session.channel == "heartbeat"
        assert session.chat_id == str(user.id)
        pending = (await db.execute(select(PendingMessage))).scalar_one()
        assert pending.session_id == user.id
        assert pending.content[-1]["type"] == "text"
        assert "inspect blockers" in pending.content[-1]["text"]
        assert "HEARTBEAT.md" not in pending.content[-1]["text"]
        turn = (await db.execute(select(TurnRun))).scalar_one()
        assert turn.session_id == user.id

        await db.execute(delete(Session).where(Session.id == user.id))
        await db.commit()

    recreated = await publish_heartbeat_phase_two(
        pg_engine,
        runtime,  # type: ignore[arg-type]
        request,
    )
    assert recreated
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        session = await db.get(Session, user.id)
        assert session is not None
        assert session.id == user.id


async def test_heartbeat_phase_two_rechecks_busy_and_missing_owner(pg_engine: Any) -> None:
    user = User(
        id=uuid4(),
        email="heartbeat-busy@test.example",
        password_hash="hash",
        name="Owner",
        timezone="UTC",
    )
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        db.add(user)
        await db.commit()
    runtime = _PublishingRuntime()
    request = HeartbeatPhaseTwoRequest(
        user_id=user.id,
        now_utc=datetime(2026, 9, 1, 1, 30, tzinfo=UTC),
        local_time=datetime(2026, 9, 1, 1, 30, tzinfo=UTC),
        timezone="UTC",
        tasks=("inspect",),
    )

    assert await publish_heartbeat_phase_two(
        pg_engine,
        runtime,  # type: ignore[arg-type]
        request,
    )
    assert await publish_heartbeat_phase_two(pg_engine, runtime, request)
    assert not await publish_heartbeat_phase_two(
        pg_engine, runtime, replace(request, now_utc=request.now_utc + timedelta(minutes=30)),
    )
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        await db.execute(delete(User).where(User.id == user.id))
        await db.commit()
    assert not await publish_heartbeat_phase_two(
        pg_engine,
        runtime,  # type: ignore[arg-type]
        request,
    )


async def _configure_llm(engine: Any, protocol: str = "openai") -> None:
    async with AsyncSession(engine, expire_on_commit=False) as db:
        db.add_all([
            SystemConfig(key="llm_protocol", value=protocol),
            SystemConfig(key="llm_endpoint", value="https://provider.test"),
            SystemConfig(key="llm_api_key", value="provider-secret"),
            SystemConfig(key="llm_model", value="test-model"),
        ])
        await db.commit()


def _openai_decision_response(choices: dict[str, bool], *, reasoning: str | None = None) -> dict[str, Any]:
    message: dict[str, Any] = {
        "role": "assistant",
        "content": json.dumps(choices),
    }
    if reasoning is not None:
        message["reasoning_content"] = reasoning
    return {
        "id": "chatcmpl-hb",
        "object": "chat.completion",
        "created": 1,
        "model": "test-model",
        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
    }


def _mock_provider_factory(handler: Any):
    class _Provider:
        def __init__(self, config: Any) -> None:
            self.client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
            self.model = PolicyModel(build_model(config, http_client=self.client))

        def native_model(self, config: Any) -> Any:
            del config
            return self.model

        async def close(self) -> None:
            await self.client.aclose()

    return _Provider


async def test_chat_runtime_heartbeat_uses_primary_llm_and_original_task_order(pg_engine: Any) -> None:
    await _configure_llm(pg_engine)
    calls: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        calls.append(body)
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer provider-secret"
        return httpx2.Response(
            200,
            json=_openai_decision_response(
                {"task_3": True, "task_2": False, "task_1": True},
                reasoning="Checking schedule...",
            ),
        )

    runtime = ChatRuntime(pg_engine, provider_factory=_mock_provider_factory(handler))
    document = "## Active Tasks\n- Original first!\n- second\n- Original third.\n"
    result = await runtime.evaluate_heartbeat_decision(
        document=document,
        now_utc=datetime(2026, 9, 1, 1, 30, tzinfo=UTC),
        timezone="Asia/Shanghai",
    )
    assert result.decision is not None
    assert result.decision.tasks == ("Original first!", "Original third.")
    assert result.reason == "decision_run"
    assert "reasoning_effort" not in calls[0]
    assert calls[0]["response_format"]["type"] == "json_schema"
    payload = json.loads(calls[0]["messages"][-1]["content"])
    assert payload["state"] == {
        "utc_time": "2026-09-01T01:30:00Z", "local_time": "2026-09-01T09:30:00+08:00",
        "timezone": "Asia/Shanghai", "document": document,
        "tasks": {"task_1": "Original first!", "task_2": "second", "task_3": "Original third."},
    }
    assert all(question["type"] == "choice" and set(question["criteria"]) == {"run", "skip"}
               for question in payload["questions"].values())
    await runtime.close()


@pytest.mark.parametrize("response,reason", [
    (httpx2.Response(401, text="provider-secret rejected"), "provider_unavailable"),
    (httpx2.Response(529, text="overloaded"), "provider_unavailable"),
    (httpx2.Response(200, json=_openai_decision_response({"wrong_id": True})), "provider_invalid_response"),
])
async def test_heartbeat_provider_failure_has_no_chat_side_effects(
    pg_engine: Any, response: httpx2.Response, reason: str,
) -> None:
    await _configure_llm(pg_engine)
    runtime = ChatRuntime(pg_engine, provider_factory=_mock_provider_factory(lambda _request: response))
    result = await runtime.evaluate_heartbeat_decision(
        document="## Active Tasks\n- inspect\n", now_utc=datetime(2026, 9, 1, tzinfo=UTC), timezone="UTC",
    )
    assert result.decision is None
    assert result.reason == reason
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        for model in (Session, Message, PendingMessage, TurnRun):
            assert await db.scalar(select(func.count()).select_from(model)) == 0
    await runtime.close()


async def test_heartbeat_requires_llm_configuration(pg_engine: Any) -> None:
    runtime = ChatRuntime(pg_engine, provider_factory=AsyncMock(side_effect=AssertionError("unconfigured")))
    result = await runtime.evaluate_heartbeat_decision(
        document="## Active Tasks\n- inspect\n", now_utc=datetime(2026, 9, 1, tzinfo=UTC), timezone="UTC",
    )
    assert result.decision is None
    assert result.reason == "provider_not_configured"
    await runtime.close()


@pytest.mark.parametrize("document", ["## Active Tasks\n<!-- empty -->", "## Active Tasks\n- " + "x" * 501])
async def test_heartbeat_empty_or_oversize_tasks_do_not_call_llm(pg_engine: Any, document: str) -> None:
    factory = AsyncMock(side_effect=AssertionError("preflight must stop"))
    runtime = ChatRuntime(pg_engine, provider_factory=factory)
    await runtime.evaluate_heartbeat_decision(
        document=document, now_utc=datetime(2026, 9, 1, tzinfo=UTC), timezone="UTC",
    )
    factory.assert_not_called()
    await runtime.close()
