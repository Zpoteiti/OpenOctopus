"""Tests that failed-run exceptions preserve partial work trace metadata and
``_fail_turn`` persists it alongside ``error: True`` + ``message.created``.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from ovo_server.agent.runtime import (
    attach_partial_run_detail,
    extract_partial_run_detail,
)
from ovo_server.api.v2.sessions import _fail_turn
from ovo_server.models import MessageKind, MessageRole


def test_partial_run_detail_round_trip() -> None:
    exc = RuntimeError("402 Insufficient balance")
    assert extract_partial_run_detail(exc) is None

    payload: dict[str, Any] = {
        "work_trace": [{"kind": "reasoning", "text": "Checking benchmarks"}],
        "timeline": [
            {"kind": "reasoning", "text": "Checking benchmarks"},
            {
                "kind": "tool_call",
                "id": "tc-1",
                "name": "web_search",
                "args": {"query": "kimi k3.2"},
                "status": "done",
            },
        ],
        "images": [{"dataUrl": "data:image/png;base64,AAAA"}],
    }
    attach_partial_run_detail(exc, payload)
    assert extract_partial_run_detail(exc) == payload


def test_partial_run_detail_handles_slotted_exception() -> None:
    class ImmutableError(Exception):
        def __setattr__(self, _name: str, _value: object) -> None:
            raise AttributeError("immutable")

    exc = ImmutableError("boom")
    attach_partial_run_detail(exc, {"work_trace": [{"kind": "reasoning", "text": "hi"}]})
    assert extract_partial_run_detail(exc) is None


@pytest.mark.asyncio
async def test_fail_turn_persists_partial_trace_and_publishes_message_created() -> None:
    team_id = uuid.uuid4()
    session_id = uuid.uuid4()
    subject = f"ovo.team.{team_id}.session.{session_id}"
    exc = RuntimeError("Error code: 402 - Insufficient balance")
    attach_partial_run_detail(
        exc,
        {
            "work_trace": [
                {"kind": "reasoning", "text": "Searching model rankings"},
                {"kind": "tool_call", "id": "tc-1", "name": "web_search", "status": "done"},
            ],
            "timeline": [
                {"kind": "reasoning", "text": "Searching model rankings"},
                {"kind": "tool_call", "id": "tc-1", "name": "web_search", "status": "done"},
            ],
            "images": [{"dataUrl": "data:image/png;base64,BBBB"}],
        },
    )

    events: list[tuple[str, dict[str, Any]]] = []
    commit = AsyncMock()
    db = SimpleNamespace(commit=commit)

    class _SessionCM:
        async def __aenter__(self) -> SimpleNamespace:
            return db

        async def __aexit__(self, *_args: object) -> None:
            return None

    async def publish_event(subj: str, payload: dict[str, Any]) -> None:
        events.append((subj, payload))

    ctx = SimpleNamespace(
        bus=SimpleNamespace(publish_event=publish_event),
        database=SimpleNamespace(session=lambda: _SessionCM()),
    )

    stored: dict[str, Any] = {}

    async def fake_store_message(*args: Any, **kwargs: Any) -> None:
        stored["args"] = args
        stored["kwargs"] = kwargs

    with patch(
        "ovo_server.api.v2.sessions.session_service.store_message",
        side_effect=fake_store_message,
    ):
        await _fail_turn(ctx, subject, team_id, session_id, exc)  # type: ignore[arg-type]

    assert commit.await_count == 1
    assert stored["kwargs"]["role"] == MessageRole.SYSTEM
    assert stored["kwargs"]["kind"] == MessageKind.SYSTEM
    assert "402" in stored["kwargs"]["content"]
    assert stored["kwargs"]["detail"] == {
        "error": True,
        "work_trace": [
            {"kind": "reasoning", "text": "Searching model rankings"},
            {"kind": "tool_call", "id": "tc-1", "name": "web_search", "status": "done"},
        ],
        "timeline": [
            {"kind": "reasoning", "text": "Searching model rankings"},
            {"kind": "tool_call", "id": "tc-1", "name": "web_search", "status": "done"},
        ],
        "images": [{"dataUrl": "data:image/png;base64,BBBB"}],
    }
    assert events == [
        (
            subject,
            {
                "type": "run.failed",
                "team_id": str(team_id),
                "session_id": str(session_id),
                "error": str(exc),
            },
        ),
        (
            subject,
            {
                "type": "message.created",
                "team_id": str(team_id),
                "session_id": str(session_id),
                "role": "system",
            },
        ),
    ]
