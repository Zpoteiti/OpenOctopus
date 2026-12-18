"""M3.5-PR2 regression: queued follow-up survives an explicit stop.

A running turn plus a queued follow-up plus `POST /cancel` must end with the
queued message automatically resumed as the next turn — no lost message and
no stuck stream. This is the backend contract the decoupled chat composer
relies on for its queue-follow-up and interrupt-and-send actions.
"""

from __future__ import annotations

import asyncio
import json
from uuid import uuid4

from test_messages_api import (
    FakeProvider,
    FakeStep,
    _configure_provider,
    _events,
    _install_fake_runtime,
    _post_text,
    _wait_for_pending,
)

from openctopus_server.chat.runner import ChatRuntime


async def test_queued_followup_then_cancel_resumes_pending_message(
    user_client, test_app, pg_engine,
) -> None:
    await _configure_provider(pg_engine)
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    provider = FakeProvider([
        FakeStep(
            content=[{"type": "text", "text": "first answer"}],
            started=first_started,
            release=release_first,
        ),
        FakeStep(content=[{"type": "text", "text": "second answer"}]),
    ])
    runtime: ChatRuntime = _install_fake_runtime(test_app, pg_engine, provider)
    session_id = uuid4()

    first = asyncio.create_task(_post_text(user_client, session_id, "first task"))
    await asyncio.wait_for(first_started.wait(), timeout=4)

    second = asyncio.create_task(_post_text(user_client, session_id, "follow up"))
    await _wait_for_pending(user_client, str(session_id), 1)

    # Stop the running turn; the queued follow-up must run next, not be lost.
    cancel = await user_client.post(f"/api/sessions/{session_id}/cancel")
    assert cancel.status_code == 202, cancel.text
    assert cancel.json()["cancel_requested"] is True

    release_first.set()
    first_response, second_response = await asyncio.wait_for(
        asyncio.gather(first, second), timeout=8,
    )
    assert first_response.status_code == 200
    assert second_response.status_code == 200

    first_events = _events(first_response)
    assert first_events[0]["type"] == "message_accepted"
    assert first_events[0]["disposition"] == "started"
    assert first_events[-1]["type"] == "turn_finished"
    assert first_events[-1]["status"] == "cancelled"

    second_events = _events(second_response)
    assert second_events[0]["type"] == "message_accepted"
    assert second_events[0]["disposition"] == "queued"
    assert second_events[-1]["type"] == "turn_finished"
    assert second_events[-1]["status"] == "completed"
    assert {"turn_started", "turn_finished"} <= {
        event["type"] for event in second_events
    }

    # Both provider turns actually ran: the queued message became Turn 2.
    assert len(provider.calls) == 2
    assert "follow up" in json.dumps(provider.calls[1]["messages"])

    # No message loss: both human inputs are persisted and the queue drained.
    history = await user_client.get(f"/api/sessions/{session_id}/messages")
    assert history.status_code == 200
    body = history.json()
    assert body["status"] == "idle"
    assert body["pending_count"] == 0
    human_texts = [
        block.get("text")
        for message in body["messages"]
        if message["message_kind"] == "human"
        for block in message["content"]
        if block.get("type") == "text"
    ]
    assert "first task" in human_texts
    assert "follow up" in human_texts
    assistant_texts = [
        block.get("text")
        for message in body["messages"]
        if message["message_kind"] == "assistant"
        for block in message["content"]
        if block.get("type") == "text"
    ]
    assert "second answer" in assistant_texts

    await runtime.close()
