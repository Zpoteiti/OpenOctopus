"""QA P0-1 regression: no silent dead-ends in the conversation engine.

WHENEVER a turn fails — model construction (the real-world shape: an
``ImportError`` for a provider package that is not installed), graph setup or
the stream itself — the caller MUST get:

1. exactly ONE ``run.failed`` event on the team-scoped session subject
   (the UI then leaves the "thinking" state and shows the error banner), and
2. a persisted SYSTEM message carrying the error.

Before the fix, a ``build_chat_model`` ImportError escaped the background
task entirely: no event, no message, UI stuck on "thinking" forever.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx

from ovo_server.agent.model_router import set_model_factory
from ovo_server.core.config import Settings
from ovo_server.core.nats import NatsBus, team_session_events_subject
from tests.conftest import auth_header, register_user, unique_name


async def _wait_for(predicate: Any, timeout: float = 20.0, interval: float = 0.25) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        result = predicate()
        if asyncio.iscoroutine(result):
            result = await result
        if result:
            return
        await asyncio.sleep(interval)
    raise AssertionError("condition not met within timeout")


async def test_model_build_failure_surfaces_run_failed_and_persisted_error(
    api_client: httpx.AsyncClient, bus: NatsBus, settings: Settings
) -> None:
    token, _ = await register_user(api_client, display_name="BuildFail")
    team_response = await api_client.post(
        "/api/v2/teams", headers=auth_header(token), json={"name": unique_name("BuildFail Corp")}
    )
    assert team_response.status_code == 201
    team_id = str(team_response.json()["id"])

    config_response = await api_client.post(
        f"/api/v2/teams/{team_id}/model-connections",
        headers=auth_header(token),
        json={
            "name": "test-gemini",
            "provider": "gemini",
            "default_model": "gemini-flash-latest",
            "api_key": "sk-test",
            "is_default": True,
        },
    )
    assert config_response.status_code == 201

    session_response = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions",
        headers=auth_header(token),
        json={"title": "build failure"},
    )
    assert session_response.status_code == 201
    session_id = str(session_response.json()["id"])

    # Subscribe BEFORE posting; let the registration settle (NATS async).
    subject = team_session_events_subject(team_id, session_id)
    queue: asyncio.Queue[bytes] = asyncio.Queue()

    async def _collect(msg: object) -> None:
        await queue.put(bytes(msg.data))  # type: ignore[union-attr]

    subscription = await bus.subscribe(subject, _collect)
    await asyncio.sleep(0.25)

    # The factory RAISES — exactly the real ImportError dead-end shape.
    def exploding_factory(config: Any) -> Any:
        raise ImportError(
            "Initializing ChatVertexAI requires the langchain-google-vertexai package"
        )

    set_model_factory(exploding_factory)
    try:
        posted = await api_client.post(
            f"/api/v2/teams/{team_id}/sessions/{session_id}/messages",
            headers=auth_header(token),
            json={"content": "hello"},
        )
        assert posted.status_code == 201

        # 1) The run.failed event lands on the session subject.
        run_failed_events: list[dict[str, Any]] = []
        deadline = asyncio.get_running_loop().time() + 15
        while asyncio.get_running_loop().time() < deadline and not run_failed_events:
            try:
                data = await asyncio.wait_for(queue.get(), timeout=1.0)
            except TimeoutError:
                continue
            payload = json.loads(data)
            if payload.get("type") == "run.failed":
                run_failed_events.append(payload)

        assert run_failed_events, "no run.failed event published"
        assert "langchain-google-vertexai" in str(run_failed_events[0].get("error", ""))

        # Drain briefly: the guarantee is EXACTLY ONCE (no duplicate banners).
        drain_deadline = asyncio.get_running_loop().time() + 1.5
        while asyncio.get_running_loop().time() < drain_deadline:
            try:
                data = await asyncio.wait_for(queue.get(), timeout=0.5)
            except TimeoutError:
                break
            payload = json.loads(data)
            if payload.get("type") == "run.failed":
                run_failed_events.append(payload)
        assert len(run_failed_events) == 1, f"duplicate run.failed: {run_failed_events}"

        # 2) The error is durably persisted as a SYSTEM message.
        async def _system_message_present() -> bool:
            messages = await api_client.get(
                f"/api/v2/teams/{team_id}/sessions/{session_id}/messages",
                headers=auth_header(token),
            )
            assert messages.status_code == 200
            return any(
                m["role"] == "system" and m["kind"] == "system" for m in messages.json()
            )

        await _wait_for(_system_message_present, timeout=15.0)

        messages = await api_client.get(
            f"/api/v2/teams/{team_id}/sessions/{session_id}/messages",
            headers=auth_header(token),
        )
        system_messages = [
            m for m in messages.json() if m["role"] == "system" and m["kind"] == "system"
        ]
        assert system_messages
        assert "run failed" in system_messages[0]["content"]
        assert "langchain-google-vertexai" in system_messages[0]["content"]
    finally:
        set_model_factory(None)
        await subscription.unsubscribe()


async def test_stream_failure_surfaces_run_failed_once(
    api_client: httpx.AsyncClient, bus: NatsBus
) -> None:
    """A failure INSIDE the stream still produces exactly one run.failed
    (the runtime publishes it; the session layer must not duplicate it)."""
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import BaseMessage

    token, _ = await register_user(api_client, display_name="StreamFail")
    team_response = await api_client.post(
        "/api/v2/teams", headers=auth_header(token), json={"name": unique_name("StreamFail Corp")}
    )
    team_id = str(team_response.json()["id"])
    await api_client.post(
        f"/api/v2/teams/{team_id}/model-connections",
        headers=auth_header(token),
        json={
            "name": "test-openai",
            "provider": "openai",
            "default_model": "gpt-4o",
            "api_key": "sk-x",
            "is_default": True,
        },
    )
    session_response = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions",
        headers=auth_header(token),
        json={"title": "stream failure"},
    )
    session_id = str(session_response.json()["id"])

    subject = team_session_events_subject(team_id, session_id)
    queue: asyncio.Queue[bytes] = asyncio.Queue()

    async def _collect(msg: object) -> None:
        await queue.put(bytes(msg.data))  # type: ignore[union-attr]

    subscription = await bus.subscribe(subject, _collect)
    await asyncio.sleep(0.25)

    class _ExplodingModel(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "exploding"

        def bind_tools(self, tools: Any, *args: Any, **kwargs: Any) -> Any:
            return self

        def _generate(
            self,
            messages: list[BaseMessage],
            stop: list[str] | None = None,
            run_manager: Any = None,
            **kwargs: Any,
        ) -> Any:
            raise RuntimeError("provider exploded mid-stream")

    set_model_factory(lambda config: _ExplodingModel())
    try:
        posted = await api_client.post(
            f"/api/v2/teams/{team_id}/sessions/{session_id}/messages",
            headers=auth_header(token),
            json={"content": "hello"},
        )
        assert posted.status_code == 201

        run_failed_events: list[dict[str, Any]] = []
        deadline = asyncio.get_running_loop().time() + 20
        while asyncio.get_running_loop().time() < deadline and not run_failed_events:
            try:
                data = await asyncio.wait_for(queue.get(), timeout=1.0)
            except TimeoutError:
                continue
            payload = json.loads(data)
            if payload.get("type") == "run.failed":
                run_failed_events.append(payload)

        assert run_failed_events, "no run.failed event published"
        # Drain for duplicates (the runtime already published one).
        drain_deadline = asyncio.get_running_loop().time() + 1.5
        while asyncio.get_running_loop().time() < drain_deadline:
            try:
                data = await asyncio.wait_for(queue.get(), timeout=0.5)
            except TimeoutError:
                break
            payload = json.loads(data)
            if payload.get("type") == "run.failed":
                run_failed_events.append(payload)
        assert len(run_failed_events) == 1, f"duplicate run.failed: {run_failed_events}"

        async def _system_message_present() -> bool:
            messages = await api_client.get(
                f"/api/v2/teams/{team_id}/sessions/{session_id}/messages",
                headers=auth_header(token),
            )
            return any(m["role"] == "system" for m in messages.json())

        await _wait_for(_system_message_present, timeout=15.0)
    finally:
        set_model_factory(None)
        await subscription.unsubscribe()
