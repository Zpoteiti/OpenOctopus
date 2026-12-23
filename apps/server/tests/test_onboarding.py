"""Main-chat onboarding tests: localized greetings, SOUL.md write, LLM turn,
and the 0-model capabilities/integrations fallback.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import httpx

from ovo_server.agent.runtime import AgentRuntime
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.embeddings import get_embedder
from ovo_server.services import memory_service
from tests.conftest import auth_header, register_user
from tests.fake_model import ScriptedModel, final_message


async def _setup_main(
    client: httpx.AsyncClient, display_name: str
) -> tuple[str, dict[str, Any], str, str]:
    token, user = await register_user(client, display_name=display_name)
    headers = auth_header(token)
    space = await client.get("/api/v2/teams/me/space", headers=headers)
    assert space.status_code == 200, space.text
    personal_team_id = str(space.json()["id"])
    conversations = await client.get("/api/v2/conversations", headers=headers)
    assert conversations.status_code == 200, conversations.text
    main = next(item for item in conversations.json() if item["kind"] == "main")
    return token, user, personal_team_id, str(main["id"])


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


async def test_onboarding_start_greetings_are_localized_idempotent_and_synced(
    api_client: httpx.AsyncClient, monkeypatch: Any
) -> None:
    calls: list[tuple[uuid.UUID, list[tuple[str, str]]]] = []

    async def fake_append(
        self: AgentRuntime, *, thread_id: uuid.UUID, items: list[tuple[str, str]]
    ) -> None:
        calls.append((thread_id, items))

    monkeypatch.setattr(AgentRuntime, "append_history_messages", fake_append)

    token, _, team_id, session_id = await _setup_main(api_client, "小明")
    headers = auth_header(token)
    url = f"/api/v2/teams/{team_id}/sessions/{session_id}/onboarding/start"

    first = await api_client.post(url, headers=headers, json={"locale": "zh"})
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["started"] is True
    assert body["awaiting_soul"] is True
    messages = body["messages"]
    assert len(messages) == 2
    assert all(message["role"] == "assistant" for message in messages)
    assert "小明" in messages[0]["content"]
    assert messages[0]["detail"] == {"onboarding": True, "stage": "greeting_1"}
    assert messages[1]["detail"]["stage"] == "greeting_2"
    assert messages[1]["detail"]["awaiting_soul"] is True
    assert "SOUL.md" in messages[1]["content"]
    assert len(calls) == 1
    assert calls[0][1] == [
        ("assistant", messages[0]["content"]),
        ("assistant", messages[1]["content"]),
    ]

    # Repeat call is idempotent: no new messages and no second checkpoint sync.
    second = await api_client.post(url, headers=headers, json={"locale": "zh"})
    assert second.status_code == 200, second.text
    assert second.json() == {
        "started": False,
        "awaiting_soul": True,
        "messages": [],
    }
    assert len(calls) == 1

    # Non-main sessions are rejected with 400.
    created = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions",
        headers=headers,
        json={"title": "Regular session"},
    )
    assert created.status_code == 201, created.text
    rejected = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{created.json()['id']}/onboarding/start",
        headers=headers,
        json={"locale": "en"},
    )
    assert rejected.status_code == 400
    assert rejected.json()["detail"] == "onboarding is only supported on the main personal session"

    # English locale also personalizes the greeting with display_name.
    token_en, _, team_en, session_en = await _setup_main(api_client, "Alice")
    en_resp = await api_client.post(
        f"/api/v2/teams/{team_en}/sessions/{session_en}/onboarding/start",
        headers=auth_header(token_en),
        json={"locale": "en"},
    )
    assert en_resp.status_code == 200, en_resp.text
    en_messages = en_resp.json()["messages"]
    assert "Hey Alice!" in en_messages[0]["content"]
    assert "What would you like to call me?" in en_messages[1]["content"]


async def test_onboarding_complete_with_model_writes_soul_and_triggers_llm(
    api_client: httpx.AsyncClient,
    database: Database,
    scripted_factory: Any,
) -> None:
    scripted_factory(
        lambda cfg: ScriptedModel(responses=[final_message("hello from onboarding")])
    )
    token, user, team_id, session_id = await _setup_main(api_client, "Model User")
    headers = auth_header(token)

    connection = await api_client.post(
        "/api/v2/me/model-connections",
        headers=headers,
        json={
            "name": f"Personal-{uuid.uuid4().hex[:6]}",
            "provider": "openai",
            "api_key": "sk-test-dummy-key",
            "default_model": "gpt-4o-mini",
            "is_default": True,
        },
    )
    assert connection.status_code == 201, connection.text

    start = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/onboarding/start",
        headers=headers,
        json={"locale": "zh"},
    )
    assert start.status_code == 200, start.text

    complete = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/onboarding/complete",
        headers=headers,
        json={
            "assistant_name": "小章",
            "persona_notes": "简洁直接",
            "locale": "zh",
        },
    )
    assert complete.status_code == 200, complete.text
    body = complete.json()
    assert body["completed"] is True
    assert body["soul_updated"] is True
    assert body["llm_triggered"] is True
    assert body["has_model"] is True
    assert len(body["messages"]) == 1
    user_message = body["messages"][0]
    assert user_message["role"] == "user"
    assert "小章" in user_message["content"]
    assert "简洁直接" in user_message["content"]
    assert user_message["detail"]["stage"] == "soul_completed"

    history = await api_client.get(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/messages",
        headers=headers,
    )
    assert history.status_code == 200
    greeting_2 = next(
        message
        for message in history.json()
        if isinstance(message["detail"], dict)
        and message["detail"].get("stage") == "greeting_2"
    )
    assert greeting_2["detail"]["awaiting_soul"] is False

    user_id = uuid.UUID(str(user["id"]))
    async with database.session() as db:
        soul = await memory_service.get_personal_document(
            db, user_id=user_id, document_key="SOUL.md"
        )
        assert soul is not None
        assert "小章" in soul.content
        assert "简洁直接" in soul.content
        await db.commit()

    async def _assistant_reply_present() -> bool:
        response = await api_client.get(
            f"/api/v2/teams/{team_id}/sessions/{session_id}/messages",
            headers=headers,
        )
        return any(
            message["role"] == "assistant"
            and message["content"] == "hello from onboarding"
            for message in response.json()
        )

    await _wait_for(_assistant_reply_present)


async def test_onboarding_complete_without_model_persists_and_syncs_fallback(
    api_client: httpx.AsyncClient,
    database: Database,
    monkeypatch: Any,
) -> None:
    calls: list[tuple[uuid.UUID, list[tuple[str, str]]]] = []

    async def fake_append(
        self: AgentRuntime, *, thread_id: uuid.UUID, items: list[tuple[str, str]]
    ) -> None:
        calls.append((thread_id, items))

    monkeypatch.setattr(AgentRuntime, "append_history_messages", fake_append)

    token, user, team_id, session_id = await _setup_main(api_client, "No Model User")
    headers = auth_header(token)

    start = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/onboarding/start",
        headers=headers,
        json={"locale": "en"},
    )
    assert start.status_code == 200, start.text
    calls.clear()

    complete = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/onboarding/complete",
        headers=headers,
        json={
            "assistant_name": "Aria",
            "persona_notes": "Warm and concise",
            "locale": "en",
        },
    )
    assert complete.status_code == 200, complete.text
    body = complete.json()
    assert body["completed"] is True
    assert body["soul_updated"] is True
    assert body["llm_triggered"] is False
    assert body["has_model"] is False
    assert [message["role"] for message in body["messages"]] == [
        "user",
        "assistant",
        "assistant",
    ]
    assert "Aria" in body["messages"][0]["content"]
    assert "cloud computer" in body["messages"][1]["content"]
    assert "Composio" in body["messages"][2]["content"]
    assert body["messages"][1]["detail"]["stage"] == "capabilities_intro"
    assert body["messages"][2]["detail"]["stage"] == "integrations_prompt"
    assert body["messages"][2]["detail"]["needs_model"] is True

    assert len(calls) == 1
    assert calls[0][1] == [
        ("user", body["messages"][0]["content"]),
        ("assistant", body["messages"][1]["content"]),
        ("assistant", body["messages"][2]["content"]),
    ]

    user_id = uuid.UUID(str(user["id"]))
    async with database.session() as db:
        soul = await memory_service.get_personal_document(
            db, user_id=user_id, document_key="SOUL.md"
        )
        assert soul is not None
        assert "Aria" in soul.content
        assert "Warm and concise" in soul.content
        await db.commit()

    history = await api_client.get(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/messages",
        headers=headers,
    )
    assert history.status_code == 200
    stages = [
        message["detail"].get("stage")
        for message in history.json()
        if isinstance(message["detail"], dict)
    ]
    assert "capabilities_intro" in stages
    assert "integrations_prompt" in stages

    # A second complete call is idempotent and returns no new messages.
    again = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/onboarding/complete",
        headers=headers,
        json={"locale": "en"},
    )
    assert again.status_code == 200, again.text
    assert again.json()["completed"] is True
    assert again.json()["soul_updated"] is False
    assert again.json()["llm_triggered"] is False
    assert again.json()["has_model"] is False
    assert again.json()["messages"] == []


async def test_onboarding_complete_skipped_does_not_overwrite_soul(
    api_client: httpx.AsyncClient,
    database: Database,
    settings: Settings,
) -> None:
    token, user, team_id, session_id = await _setup_main(api_client, "Skipper")
    headers = auth_header(token)
    user_id = uuid.UUID(str(user["id"]))

    async with database.session() as db:
        await memory_service.put_personal_document(
            db,
            get_embedder(settings),
            user_id=user_id,
            document_key="SOUL.md",
            content="EXISTING SOUL",
        )
        await db.commit()

    start = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/onboarding/start",
        headers=headers,
        json={"locale": "zh"},
    )
    assert start.status_code == 200, start.text

    complete = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/onboarding/complete",
        headers=headers,
        json={
            "assistant_name": "Ignored",
            "persona_notes": "Ignored",
            "skipped": True,
            "locale": "zh",
        },
    )
    assert complete.status_code == 200, complete.text
    body = complete.json()
    assert body["completed"] is True
    assert body["soul_updated"] is False
    assert body["messages"][0]["content"] == "就按默认名字 OvO 和默认人设开始吧！"

    async with database.session() as db:
        soul = await memory_service.get_personal_document(
            db, user_id=user_id, document_key="SOUL.md"
        )
        assert soul is not None
        assert soul.content == "EXISTING SOUL"
        assert soul.version == 1
        await db.commit()


def test_default_empty_memory_prompt_covers_capabilities_and_integrations() -> None:
    prompt = memory_service.DEFAULT_EMPTY_MEMORY_PROMPT
    lower = prompt.lower()
    assert "cloud computer" in lower
    assert "sandbox" in lower
    assert "permission" in lower
    assert "local computer" in lower
    assert "browser" in lower
    assert "composio" in lower
    assert "gmail" in lower
    assert "calendar" in lower
    assert "onboarding-integrations" in prompt
    assert "heartbeat" in lower and "cron" in lower
    assert "history" in lower and "repeat" in lower
    assert "memory tools" in lower
