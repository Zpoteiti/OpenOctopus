"""Idle warm-cache auto-compaction: guards, scheduling, cancellation, happy path."""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from ovo_server.agent import model_router
from ovo_server.agent.runtime import RunOutcome
from ovo_server.core.config import Settings
from ovo_server.services import idle_compact
from ovo_server.services.idle_compact import (
    IdleCompactManager,
    IdleCompactTarget,
    _SessionMeta,
)


class _FakeDatabase:
    """Minimal async-session owner that tracks open sessions."""

    def __init__(self) -> None:
        self.active_sessions = 0

    @asynccontextmanager
    async def session(self) -> Any:
        self.active_sessions += 1
        try:
            yield SimpleNamespace(commit=AsyncMock())
        finally:
            self.active_sessions -= 1


class _FakeRuntime:
    def __init__(
        self,
        *,
        pending_approval: dict[str, Any] | None = None,
        info: dict[str, Any] | None = None,
        compact_result: dict[str, Any] | None = None,
    ) -> None:
        self.pending_approval = pending_approval
        self.info = info or {
            "checkpoint_id": "cp-1",
            "message_count": 8,
            "estimated_tokens": 50_000,
            "has_interrupt": False,
        }
        self.compact_result = compact_result or {
            "compacted": True,
            "reason": None,
            "messages_before": 8,
            "summary_preview": "summary",
        }
        self.compact_calls: list[dict[str, Any]] = []
        self.context_info_calls: list[uuid.UUID] = []

    async def get_pending_approval(
        self, session_id: uuid.UUID, *, thread_id: uuid.UUID | None = None
    ) -> dict[str, Any] | None:
        return self.pending_approval

    async def get_thread_context_info(self, thread_id: uuid.UUID) -> dict[str, Any]:
        self.context_info_calls.append(thread_id)
        return self.info

    async def compact_session(
        self, request: Any, model: Any, *, instructions: str | None = None
    ) -> dict[str, Any]:
        self.compact_calls.append(
            {"request": request, "model": model, "instructions": instructions}
        )
        return self.compact_result


def _target(thread_id: uuid.UUID | None = None) -> IdleCompactTarget:
    return IdleCompactTarget(
        team_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        permission_mode="request_review",
        thread_id=thread_id,
    )


def _meta(target: IdleCompactTarget, thread_id: uuid.UUID | None = None) -> _SessionMeta:
    return _SessionMeta(
        team_id=target.team_id,
        thread_id=thread_id or target.session_id,
        is_group=False,
        connection_id=uuid.uuid4(),
        model_name="gpt-4o-mini",
        variant=None,
    )


def _patch_lock(monkeypatch: pytest.MonkeyPatch, *, acquired: bool) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    @asynccontextmanager
    async def fake_lock(
        database: Any,
        lock_name: str,
        *,
        try_only: bool = False,
        ttl_seconds: float = 180.0,
        wait_timeout: float = 180.0,
    ) -> Any:
        calls.append({"lock_name": lock_name, "try_only": try_only})
        yield acquired

    monkeypatch.setattr(idle_compact.pending_queue, "advisory_lock", fake_lock)
    return calls


def _patch_runtime(monkeypatch: pytest.MonkeyPatch, runtime: _FakeRuntime) -> None:
    monkeypatch.setattr(idle_compact, "AgentRuntime", lambda *args, **kwargs: runtime)


def _patch_meta(monkeypatch: pytest.MonkeyPatch, meta: _SessionMeta) -> None:
    async def fake_load(database: Any, target: IdleCompactTarget) -> _SessionMeta:
        return meta

    monkeypatch.setattr(idle_compact, "_load_session_meta", fake_load)


def _patch_model(
    monkeypatch: pytest.MonkeyPatch, *, resolved: Any, built: Any
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def fake_resolve(db: Any, settings: Settings, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return resolved

    monkeypatch.setattr(
        "ovo_server.services.model_resolver.resolve_model_config", fake_resolve
    )
    monkeypatch.setattr(model_router, "build_chat_model", lambda cfg: built)
    return calls


async def _maybe(
    manager: IdleCompactManager,
    settings: Settings,
    target: IdleCompactTarget,
    database: _FakeDatabase | None = None,
) -> str:
    return await manager._maybe_compact(
        database or _FakeDatabase(),  # type: ignore[arg-type]
        SimpleNamespace(),  # type: ignore[arg-type]
        settings,
        target,
    )


async def test_disabled_skips_and_does_not_schedule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(idle_compact_enabled=False, idle_compact_after_seconds=240)
    manager = IdleCompactManager()
    target = _target()
    lock_calls = _patch_lock(monkeypatch, acquired=True)
    runtime = _FakeRuntime()
    _patch_runtime(monkeypatch, runtime)

    scheduled = await manager.schedule(
        database=_FakeDatabase(),  # type: ignore[arg-type]
        bus=SimpleNamespace(),  # type: ignore[arg-type]
        settings=settings,
        target=target,
    )
    assert scheduled is False
    assert not manager.is_pending(target.session_id)

    reason = await _maybe(manager, settings, target)
    assert reason == "disabled"
    assert lock_calls == []
    assert runtime.compact_calls == []


async def test_below_min_tokens_skips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(idle_compact_after_seconds=240, idle_compact_min_tokens=40_000)
    manager = IdleCompactManager()
    target = _target()
    _patch_lock(monkeypatch, acquired=True)
    _patch_meta(monkeypatch, _meta(target))
    runtime = _FakeRuntime(
        info={
            "checkpoint_id": "cp-1",
            "message_count": 4,
            "estimated_tokens": 39_999,
            "has_interrupt": False,
        }
    )
    _patch_runtime(monkeypatch, runtime)
    _patch_model(monkeypatch, resolved=object(), built=object())

    reason = await _maybe(manager, settings, target)
    assert reason == "below_min_tokens"
    assert runtime.compact_calls == []


async def test_lock_busy_skips_without_touching_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(idle_compact_after_seconds=240, idle_compact_min_tokens=40_000)
    manager = IdleCompactManager()
    target = _target()
    lock_calls = _patch_lock(monkeypatch, acquired=False)
    load_called = False

    async def fake_load(database: Any, target: IdleCompactTarget) -> _SessionMeta:
        nonlocal load_called
        load_called = True
        return _meta(target)

    monkeypatch.setattr(idle_compact, "_load_session_meta", fake_load)
    runtime = _FakeRuntime()
    _patch_runtime(monkeypatch, runtime)

    reason = await _maybe(manager, settings, target)
    assert reason == "lock_busy"
    assert lock_calls and lock_calls[0]["try_only"] is True
    assert load_called is False
    assert runtime.context_info_calls == []
    assert runtime.compact_calls == []


@pytest.mark.parametrize(
    ("pending_approval", "has_interrupt"),
    [
        ({"actions": [{"name": "execute"}]}, False),
        (None, True),
    ],
)
async def test_pending_hitl_interrupt_skips(
    monkeypatch: pytest.MonkeyPatch,
    pending_approval: dict[str, Any] | None,
    has_interrupt: bool,
) -> None:
    settings = Settings(idle_compact_after_seconds=240, idle_compact_min_tokens=40_000)
    manager = IdleCompactManager()
    target = _target()
    _patch_lock(monkeypatch, acquired=True)
    _patch_meta(monkeypatch, _meta(target))
    runtime = _FakeRuntime(
        pending_approval=pending_approval,
        info={
            "checkpoint_id": "cp-1",
            "message_count": 8,
            "estimated_tokens": 50_000,
            "has_interrupt": has_interrupt,
        },
    )
    _patch_runtime(monkeypatch, runtime)
    _patch_model(monkeypatch, resolved=object(), built=object())

    reason = await _maybe(manager, settings, target)
    assert reason == "pending_hitl"
    assert runtime.compact_calls == []


async def test_schedule_cancels_and_resets_on_new_user_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()
    never = asyncio.Event()

    async def fake_sleep(_seconds: float) -> None:
        started.set()
        await never.wait()

    manager = IdleCompactManager(sleep_fn=fake_sleep)
    settings = Settings(idle_compact_after_seconds=240)
    target = _target()
    manager._compacted_signatures[target.session_id] = "old-signature"

    scheduled = await manager.schedule(
        database=_FakeDatabase(),  # type: ignore[arg-type]
        bus=SimpleNamespace(),  # type: ignore[arg-type]
        settings=settings,
        target=target,
    )
    assert scheduled is True
    await asyncio.wait_for(started.wait(), timeout=1.0)
    assert manager.is_pending(target.session_id)
    # A new cycle clears the previous "already compacted" marker.
    assert manager.compacted_signature(target.session_id) is None

    manager._compacted_signatures[target.session_id] = "compacted-this-cycle"
    cancelled = await manager.cancel(target.session_id)
    assert cancelled is True
    assert not manager.is_pending(target.session_id)
    assert manager.compacted_signature(target.session_id) is None


async def test_runs_once_per_idle_cycle_and_resets_after_next_user_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(idle_compact_after_seconds=240, idle_compact_min_tokens=40_000)
    manager = IdleCompactManager()
    target = _target()
    _patch_lock(monkeypatch, acquired=True)
    _patch_meta(monkeypatch, _meta(target))
    runtime = _FakeRuntime(
        info={
            "checkpoint_id": "cp-1",
            "message_count": 8,
            "estimated_tokens": 50_000,
            "has_interrupt": False,
        }
    )
    _patch_runtime(monkeypatch, runtime)
    _patch_model(monkeypatch, resolved=object(), built=object())

    first = await _maybe(manager, settings, target)
    assert first == "completed"
    assert len(runtime.compact_calls) == 1
    assert manager.compacted_signature(target.session_id) is not None

    second = await _maybe(manager, settings, target)
    assert second == "already_compacted"
    assert len(runtime.compact_calls) == 1

    # New user turn: cancel/reset clears the cycle marker.
    await manager.cancel(target.session_id)
    assert manager.compacted_signature(target.session_id) is None
    runtime.info = {
        "checkpoint_id": "cp-2",
        "message_count": 10,
        "estimated_tokens": 60_000,
        "has_interrupt": False,
    }
    third = await _maybe(manager, settings, target)
    assert third == "completed"
    assert len(runtime.compact_calls) == 2


async def test_happy_path_calls_existing_compactor_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(idle_compact_after_seconds=240, idle_compact_min_tokens=40_000)
    manager = IdleCompactManager()
    target = _target()
    thread_id = target.session_id
    meta = _meta(target, thread_id=thread_id)
    _patch_lock(monkeypatch, acquired=True)
    _patch_meta(monkeypatch, meta)

    resolved = object()
    model = object()
    resolve_calls = _patch_model(monkeypatch, resolved=resolved, built=model)
    database = _FakeDatabase()

    class _AssertingRuntime(_FakeRuntime):
        async def compact_session(
            self, request: Any, model: Any, *, instructions: str | None = None
        ) -> dict[str, Any]:
            # The DB session must be closed before the LLM call.
            assert database.active_sessions == 0
            return await super().compact_session(request, model, instructions=instructions)

    runtime = _AssertingRuntime(
        info={
            "checkpoint_id": "cp-9",
            "message_count": 12,
            "estimated_tokens": 120_000,
            "has_interrupt": False,
        }
    )
    _patch_runtime(monkeypatch, runtime)

    reason = await manager._maybe_compact(
        database,  # type: ignore[arg-type]
        SimpleNamespace(),  # type: ignore[arg-type]
        settings,
        target,
    )
    assert reason == "completed"
    assert len(runtime.compact_calls) == 1
    call = runtime.compact_calls[0]
    assert call["model"] is model
    assert call["instructions"] is None
    request = call["request"]
    assert request.team_id == target.team_id
    assert request.session_id == target.session_id
    assert request.user_id == target.user_id
    assert request.thread_id == thread_id
    assert request.permission_mode == target.permission_mode
    assert resolve_calls and resolve_calls[0]["required_capability"] == "chat"
    assert resolve_calls[0]["connection_id"] == meta.connection_id
    assert resolve_calls[0]["model_name"] == meta.model_name
    assert resolve_calls[0]["fallback_on_stale_connection"] is True
    assert manager.compacted_signature(target.session_id) == f"{thread_id}:cp-9:12"


def test_should_schedule_only_for_clean_completed_runs() -> None:
    from ovo_server.api.v2.sessions import _should_schedule_idle_compact

    assert _should_schedule_idle_compact(RunOutcome(final_text="done")) is True
    assert _should_schedule_idle_compact(RunOutcome(interrupted=True)) is False
    assert _should_schedule_idle_compact(RunOutcome(steer_interrupted=True)) is False


async def test_errored_run_is_not_scheduled(
    api_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ovo_server.agent.model_router import set_model_factory
    from ovo_server.api.v2 import sessions as sessions_api
    from tests.conftest import auth_header, register_user, unique_name

    token, _ = await register_user(api_client, display_name="IdleCompactErr")
    team_resp = await api_client.post(
        "/api/v2/teams",
        headers=auth_header(token),
        json={"name": unique_name("IdleCompactErr Org")},
    )
    assert team_resp.status_code == 201, team_resp.text
    team_id = str(team_resp.json()["id"])
    conn_resp = await api_client.post(
        f"/api/v2/teams/{team_id}/model-connections",
        headers=auth_header(token),
        json={
            "name": "idle-compact-fail",
            "provider": "openai",
            "default_model": "gpt-4o-mini",
            "api_key": "sk-test-dummy",
            "is_default": True,
        },
    )
    assert conn_resp.status_code == 201, conn_resp.text
    sess_resp = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions",
        headers=auth_header(token),
        json={"title": "idle compact error"},
    )
    assert sess_resp.status_code == 201, sess_resp.text
    session_id = str(sess_resp.json()["id"])

    scheduled: list[dict[str, Any]] = []

    async def fake_schedule(*args: Any, **kwargs: Any) -> None:
        scheduled.append(kwargs)

    monkeypatch.setattr(sessions_api, "_schedule_idle_compact", fake_schedule)

    def exploding_factory(_config: Any) -> Any:
        raise RuntimeError("402 insufficient balance")

    set_model_factory(exploding_factory)
    try:
        posted = await api_client.post(
            f"/api/v2/teams/{team_id}/sessions/{session_id}/messages",
            headers=auth_header(token),
            json={"content": "trigger failure"},
        )
        assert posted.status_code == 201, posted.text

        loop = asyncio.get_running_loop()
        deadline = loop.time() + 10.0
        while loop.time() < deadline:
            msgs = await api_client.get(
                f"/api/v2/teams/{team_id}/sessions/{session_id}/messages",
                headers=auth_header(token),
            )
            assert msgs.status_code == 200
            if any(
                m["role"] == "system" and m["kind"] == "system" for m in msgs.json()
            ):
                break
            await asyncio.sleep(0.05)
        else:
            raise AssertionError("errored turn did not persist a system message")
        assert scheduled == []
    finally:
        set_model_factory(None)
