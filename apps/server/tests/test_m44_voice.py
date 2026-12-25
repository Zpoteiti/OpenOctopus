"""M4.4 voice backend tests: capabilities CRUD, STT/TTS, realtime tokens, cancel.

All upstream provider calls are mocked through the injectable
``ovo_server.api.v2.voice._new_http_client`` factory (an ``httpx.AsyncClient``
backed by ``httpx.MockTransport``), so tests exercise the real HTTP/auth/ACL
stack against the running server with zero external network.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult

from ovo_server.agent.model_router import set_model_factory
from ovo_server.api.v2 import voice as voice_module
from ovo_server.api.v2.sessions import _active_turns, register_active_turn
from ovo_server.models import effective_model_capabilities
from tests.conftest import auth_header, register_user, unique_name


def _install_mock_http(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], httpx.Response],
) -> list[httpx.Request]:
    requests: list[httpx.Request] = []

    def _transport_handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    def _factory(timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(_transport_handler),
            timeout=timeout,
        )

    monkeypatch.setattr(voice_module, "_new_http_client", _factory)
    return requests


async def _create_connection(
    api_client: httpx.AsyncClient,
    token: str,
    *,
    name: str,
    provider: str = "openai",
    api_key: str | None = "sk-test-secret",
    base_url: str | None = None,
    default_model: str | None = None,
    model_capabilities: list[str] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": name,
        "provider": provider,
        "api_key": api_key,
        "base_url": base_url,
        "default_model": default_model,
    }
    if model_capabilities is not None:
        payload["model_capabilities"] = model_capabilities
    response = await api_client.post(
        "/api/v2/me/model-connections",
        headers=auth_header(token),
        json=payload,
    )
    assert response.status_code == 201, response.text
    return response.json()


# ---------------------------------------------------------------------------
# model_capabilities CRUD + validation + default
# ---------------------------------------------------------------------------


async def test_model_capabilities_crud_validation_and_default(
    api_client: httpx.AsyncClient,
) -> None:
    token, _ = await register_user(api_client, display_name="Capabilities User")

    created = await _create_connection(
        api_client,
        token,
        name="cap-conn",
        model_capabilities=["stt", "tts", "stt", "bogus", "vision"],
    )
    # Canonical order + dedup + unknown tag dropped.
    assert created["model_capabilities"] == ["vision", "stt", "tts"]

    patched = await api_client.patch(
        f"/api/v2/me/model-connections/{created['id']}",
        headers=auth_header(token),
        json={"model_capabilities": ["tts", "not-a-capability", "tts"]},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["model_capabilities"] == ["tts"]

    defaulted = await _create_connection(api_client, token, name="default-cap-conn")
    assert defaulted["model_capabilities"] is None
    # Consumers treat None/empty as ["chat"].
    assert effective_model_capabilities(None) == ["chat"]
    assert effective_model_capabilities([]) == ["chat"]
    assert effective_model_capabilities(defaulted["model_capabilities"]) == ["chat"]

    listed = await api_client.get(
        "/api/v2/me/model-connections", headers=auth_header(token)
    )
    assert listed.status_code == 200
    by_id = {item["id"]: item for item in listed.json()}
    assert by_id[created["id"]]["model_capabilities"] == ["tts"]
    assert by_id[defaulted["id"]]["model_capabilities"] is None


# ---------------------------------------------------------------------------
# STT
# ---------------------------------------------------------------------------


async def test_voice_stt_mocked_httpx_and_acl(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("ovo_server.services.ssrf._default_resolver", lambda _h: ["93.184.216.34"])
    token_a, _ = await register_user(api_client, display_name="STT User A")
    token_b, _ = await register_user(api_client, display_name="STT User B")

    conn = await _create_connection(
        api_client,
        token_a,
        name="stt-conn",
        api_key="sk-real-stt-key",
        base_url="https://api.example/v1",
        default_model="whisper-1",
        model_capabilities=["stt"],
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/audio/transcriptions")
        assert request.headers["authorization"] == "Bearer sk-real-stt-key"
        return httpx.Response(
            200,
            json={"text": "hello world", "language": "en", "duration": 1.5},
        )

    requests = _install_mock_http(monkeypatch, _handler)

    response = await api_client.post(
        "/api/v2/voice/stt",
        headers=auth_header(token_a),
        files={"file": ("clip.webm", b"audio-bytes", "audio/webm")},
        data={"language": "en"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body == {"text": "hello world", "language": "en", "duration_seconds": 1.5}
    assert "sk-real-stt-key" not in response.text
    assert len(requests) == 1
    sent = requests[0]
    assert str(sent.url) == "https://api.example/v1/audio/transcriptions"
    assert sent.headers["content-type"].startswith("multipart/form-data")
    assert b"whisper-1" in sent.content

    # Explicit connection belonging to another user -> ACL rejected.
    forbidden = await api_client.post(
        "/api/v2/voice/stt",
        headers=auth_header(token_b),
        files={"file": ("clip.webm", b"audio-bytes", "audio/webm")},
        data={"model_connection_id": conn["id"]},
    )
    assert forbidden.status_code == 403, forbidden.text

    # Unauthenticated -> 401.
    anon = await api_client.post(
        "/api/v2/voice/stt",
        files={"file": ("clip.webm", b"audio-bytes", "audio/webm")},
    )
    assert anon.status_code == 401

    # Auto-select skips connections that do not declare "stt".
    token_c, _ = await register_user(api_client, display_name="STT User C")
    await _create_connection(
        api_client, token_c, name="chat-only", model_capabilities=["chat"]
    )
    no_cap = await api_client.post(
        "/api/v2/voice/stt",
        headers=auth_header(token_c),
        files={"file": ("clip.webm", b"audio-bytes", "audio/webm")},
    )
    assert no_cap.status_code == 422, no_cap.text
    assert no_cap.json()["detail"]["error"] == "no_voice_model_configured"


async def test_voice_stt_upload_size_guard(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    token, _ = await register_user(api_client, display_name="STT Size User")
    await _create_connection(
        api_client, token, name="stt-size", model_capabilities=["stt"]
    )
    monkeypatch.setattr(voice_module, "_MAX_STT_UPLOAD_BYTES", 4)
    called = _install_mock_http(
        monkeypatch,
        lambda _req: httpx.Response(200, json={"text": "should not run"}),
    )
    response = await api_client.post(
        "/api/v2/voice/stt",
        headers=auth_header(token),
        files={"file": ("clip.webm", b"12345", "audio/webm")},
    )
    assert response.status_code == 413, response.text
    assert response.json()["detail"]["error"] == "file_too_large"
    assert called == []


# ---------------------------------------------------------------------------
# TTS
# ---------------------------------------------------------------------------


async def test_voice_tts_mocked_httpx_auth_and_size_guard(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("ovo_server.services.ssrf._default_resolver", lambda _h: ["93.184.216.34"])
    token_a, _ = await register_user(api_client, display_name="TTS User A")
    token_b, _ = await register_user(api_client, display_name="TTS User B")

    conn = await _create_connection(
        api_client,
        token_a,
        name="tts-conn",
        api_key="sk-real-tts-key",
        base_url="https://api.example/v1",
        default_model="tts-1",
        model_capabilities=["tts"],
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/audio/speech")
        assert request.headers["authorization"] == "Bearer sk-real-tts-key"
        payload = json.loads(request.content)
        assert payload["model"] == "tts-1"
        assert payload["input"] == "hello there"
        assert payload["voice"] == "alloy"
        assert payload["response_format"] == "mp3"
        return httpx.Response(
            200,
            content=b"MP3-AUDIO-BYTES",
            headers={"content-type": "audio/mpeg"},
        )

    requests = _install_mock_http(monkeypatch, _handler)
    response = await api_client.post(
        "/api/v2/voice/tts",
        headers=auth_header(token_a),
        json={"text": "hello there", "voice": "alloy", "format": "mp3"},
    )
    assert response.status_code == 200, response.text
    assert response.content == b"MP3-AUDIO-BYTES"
    assert response.headers["content-type"].startswith("audio/mpeg")
    assert "sk-real-tts-key" not in response.text
    assert len(requests) == 1

    # Size guard: > 4096 chars rejected by validation before any HTTP call.
    requests.clear()
    too_long = await api_client.post(
        "/api/v2/voice/tts",
        headers=auth_header(token_a),
        json={"text": "x" * 4097},
    )
    assert too_long.status_code == 422, too_long.text
    assert requests == []

    # ACL rejected for another user's connection.
    forbidden = await api_client.post(
        "/api/v2/voice/tts",
        headers=auth_header(token_b),
        json={"text": "hi", "model_connection_id": conn["id"]},
    )
    assert forbidden.status_code == 403, forbidden.text

    # Auto-select requires the "tts" capability.
    token_c, _ = await register_user(api_client, display_name="TTS User C")
    await _create_connection(
        api_client, token_c, name="tts-chat-only", model_capabilities=["chat"]
    )
    no_cap = await api_client.post(
        "/api/v2/voice/tts",
        headers=auth_header(token_c),
        json={"text": "hi"},
    )
    assert no_cap.status_code == 422, no_cap.text
    assert no_cap.json()["detail"]["error"] == "no_voice_model_configured"


# ---------------------------------------------------------------------------
# Realtime ephemeral tokens
# ---------------------------------------------------------------------------


async def test_realtime_token_openai_and_gemini_mocked_never_leak_api_key(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    token_a, _ = await register_user(api_client, display_name="Realtime User A")
    token_b, _ = await register_user(api_client, display_name="Realtime User B")

    openai_conn = await _create_connection(
        api_client,
        token_a,
        name="openai-realtime",
        provider="openai",
        api_key="sk-real-openai-key",
        base_url="https://api.openai.com/v1",
        default_model="gpt-4o-realtime-preview",
        model_capabilities=["voice_realtime"],
    )
    gemini_conn = await _create_connection(
        api_client,
        token_a,
        name="gemini-live",
        provider="google_genai",
        api_key="gm-real-gemini-key",
        base_url="https://generativelanguage.googleapis.com",
        default_model="gemini-2.0-flash-live-001",
        model_capabilities=["voice_realtime"],
    )
    chat_conn = await _create_connection(
        api_client, token_a, name="chat-only-rt", model_capabilities=["chat"]
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/realtime/sessions"):
            assert request.headers["authorization"] == "Bearer sk-real-openai-key"
            body = json.loads(request.content)
            assert body["model"] == "gpt-4o-realtime-preview"
            assert {tool["name"] for tool in body["tools"]} == {
                "check_device_status",
                "ask_ovo_brain",
            }
            return httpx.Response(
                200,
                json={
                    "id": "sess_123",
                    "client_secret": {
                        "value": "ek_ephemeral_openai",
                        "expires_at": 1893456000,
                    },
                },
            )
        if path.endswith("/v1alpha/auth_tokens"):
            assert request.headers["x-goog-api-key"] == "gm-real-gemini-key"
            return httpx.Response(
                200,
                json={
                    "name": "auth_tokens/ephemeral_gemini",
                    "expire_time": "2026-12-23T12:30:00Z",
                },
            )
        raise AssertionError(f"unexpected provider path: {path}")

    requests = _install_mock_http(monkeypatch, _handler)

    # OpenAI Realtime.
    openai_resp = await api_client.post(
        "/api/v2/voice/realtime-token",
        headers=auth_header(token_a),
        json={
            "model_connection_id": openai_conn["id"],
            "model": "gpt-4o-realtime-preview",
            "voice": "alloy",
        },
    )
    assert openai_resp.status_code == 200, openai_resp.text
    openai_body = openai_resp.json()
    assert openai_body["provider"] == "openai_realtime"
    assert openai_body["client_secret"] == "ek_ephemeral_openai"
    assert openai_body["expires_at"] == 1893456000
    assert openai_body["model"] == "gpt-4o-realtime-preview"
    assert openai_body["endpoint_url"].startswith("wss://api.openai.com/v1/realtime")
    assert "gpt-4o-realtime-preview" in openai_body["endpoint_url"]
    assert {tool["name"] for tool in openai_body["tools_schema"]} == {
        "check_device_status",
        "ask_ovo_brain",
    }
    assert "sk-real-openai-key" not in openai_resp.text
    assert "ek_ephemeral_openai" in openai_resp.text

    # Gemini Live.
    gemini_resp = await api_client.post(
        "/api/v2/voice/realtime-token",
        headers=auth_header(token_a),
        json={
            "model_connection_id": gemini_conn["id"],
            "model": "gemini-2.0-flash-live-001",
        },
    )
    assert gemini_resp.status_code == 200, gemini_resp.text
    gemini_body = gemini_resp.json()
    assert gemini_body["provider"] == "gemini_live"
    assert gemini_body["client_secret"] == "auth_tokens/ephemeral_gemini"
    assert gemini_body["expires_at"] == "2026-12-23T12:30:00Z"
    assert gemini_body["model"] == "gemini-2.0-flash-live-001"
    assert "generativelanguage.googleapis.com" in gemini_body["endpoint_url"]
    assert {tool["name"] for tool in gemini_body["tools_schema"]} == {
        "check_device_status",
        "ask_ovo_brain",
    }
    assert "gm-real-gemini-key" not in gemini_resp.text
    assert len(requests) == 2

    # Capability gate: connection without voice_realtime -> 422.
    no_cap = await api_client.post(
        "/api/v2/voice/realtime-token",
        headers=auth_header(token_a),
        json={"model_connection_id": chat_conn["id"], "model": "gpt-4o-realtime"},
    )
    assert no_cap.status_code == 422, no_cap.text
    assert no_cap.json()["detail"]["error"] == "capability_not_supported"

    # ACL: another user cannot mint against someone else's connection.
    forbidden = await api_client.post(
        "/api/v2/voice/realtime-token",
        headers=auth_header(token_b),
        json={
            "model_connection_id": openai_conn["id"],
            "model": "gpt-4o-realtime-preview",
        },
    )
    assert forbidden.status_code == 403, forbidden.text
    assert len(requests) == 2


async def test_realtime_token_openai_client_secrets_fallback(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    token, _ = await register_user(api_client, display_name="Realtime Fallback")
    conn = await _create_connection(
        api_client,
        token,
        name="openai-fallback",
        provider="openai",
        api_key="sk-real-fallback-key",
        base_url="https://api.openai.com/v1",
        model_capabilities=["voice_realtime"],
    )
    seen_paths: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        if request.url.path.endswith("/realtime/sessions"):
            return httpx.Response(404, json={"error": "not found"})
        if request.url.path.endswith("/realtime/client_secrets"):
            return httpx.Response(
                200,
                json={"value": "ek_fallback_secret", "expires_at": 1893457000},
            )
        raise AssertionError(request.url.path)

    _install_mock_http(monkeypatch, _handler)
    response = await api_client.post(
        "/api/v2/voice/realtime-token",
        headers=auth_header(token),
        json={"model_connection_id": conn["id"], "model": "gpt-4o-realtime-preview"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["client_secret"] == "ek_fallback_secret"
    assert body["expires_at"] == 1893457000
    assert seen_paths == [
        "/v1/realtime/sessions",
        "/v1/realtime/client_secrets",
    ]
    assert "sk-real-fallback-key" not in response.text


# ---------------------------------------------------------------------------
# Session cancel endpoint
# ---------------------------------------------------------------------------


async def test_session_cancel_aborts_active_task_and_is_idempotent(
    api_client: httpx.AsyncClient,
) -> None:
    token, _ = await register_user(api_client, display_name="Cancel User")
    team = await api_client.post(
        "/api/v2/teams",
        headers=auth_header(token),
        json={"name": unique_name("Cancel Corp")},
    )
    assert team.status_code == 201, team.text
    team_id = team.json()["id"]
    session = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions",
        headers=auth_header(token),
        json={"title": "Cancel session"},
    )
    assert session.status_code == 201, session.text
    session_id = uuid.UUID(session.json()["id"])

    event = asyncio.Event()
    task = asyncio.create_task(asyncio.sleep(60))
    register_active_turn(session_id, task=task, interrupt_event=event)
    try:
        response = await api_client.post(
            f"/api/v2/teams/{team_id}/sessions/{session_id}/cancel",
            headers=auth_header(token),
        )
        assert response.status_code == 200, response.text
        assert response.json() == {
            "cancelled": True,
            "session_id": str(session_id),
        }
        assert event.is_set()
        for _ in range(20):
            if task.done():
                break
            await asyncio.sleep(0.05)
        assert task.done()

        # Idempotent when idle (task done -> registry cleaned).
        _active_turns.pop(session_id, None)
        again = await api_client.post(
            f"/api/v2/teams/{team_id}/sessions/{session_id}/cancel",
            headers=auth_header(token),
        )
        assert again.status_code == 200, again.text
        assert again.json() == {
            "cancelled": False,
            "session_id": str(session_id),
        }
    finally:
        if not task.done():
            task.cancel()
        _active_turns.pop(session_id, None)

    # Non-member cannot cancel someone else's session.
    outsider_token, _ = await register_user(api_client, display_name="Cancel Outsider")
    forbidden = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/cancel",
        headers=auth_header(outsider_token),
    )
    assert forbidden.status_code in (403, 404), forbidden.text


class _BlockingModel(BaseChatModel):
    """Blocks inside the model call until cancelled/released."""

    started: Any
    release: Any

    @property
    def _llm_type(self) -> str:
        return "blocking-test-model"

    def bind_tools(self, tools: Any, *args: Any, **kwargs: Any) -> Any:
        return self

    async def bind_tools_async(self, tools: Any, *args: Any, **kwargs: Any) -> Any:
        return self

    @staticmethod
    def _is_target_turn(messages: list[BaseMessage]) -> bool:
        return any("do something slow" in str(m.content) for m in messages)

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        return ChatResult(
            generations=[ChatGeneration(message=AIMessage(content="ok"))]
        )

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        if not self._is_target_turn(messages):
            return ChatResult(
                generations=[ChatGeneration(message=AIMessage(content="ok"))]
            )
        self.started.set()
        await self.release.wait()
        return ChatResult(
            generations=[ChatGeneration(message=AIMessage(content="late"))]
        )

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Any:
        if not self._is_target_turn(messages):
            yield ChatGenerationChunk(message=AIMessageChunk(content="ok"))
            return
        self.started.set()
        await self.release.wait()
        yield ChatGenerationChunk(message=AIMessageChunk(content="late"))


async def test_session_cancel_aborts_inflight_turn_execution(
    api_client: httpx.AsyncClient,
) -> None:
    token, _ = await register_user(api_client, display_name="Inflight Cancel")
    team = await api_client.post(
        "/api/v2/teams",
        headers=auth_header(token),
        json={"name": unique_name("Inflight Corp")},
    )
    assert team.status_code == 201, team.text
    team_id = team.json()["id"]
    conn_resp = await api_client.post(
        f"/api/v2/teams/{team_id}/model-connections",
        headers=auth_header(token),
        json={
            "name": "cancel-model",
            "provider": "openai",
            "default_model": "gpt-4o",
            "api_key": "sk-test-dummy",
            "is_default": True,
        },
    )
    assert conn_resp.status_code == 201, conn_resp.text
    session = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions",
        headers=auth_header(token),
        json={"title": "Inflight session"},
    )
    assert session.status_code == 201, session.text
    session_id = session.json()["id"]

    started = asyncio.Event()
    release = asyncio.Event()
    set_model_factory(lambda _cfg: _BlockingModel(started=started, release=release))
    try:
        posted = await api_client.post(
            f"/api/v2/teams/{team_id}/sessions/{session_id}/messages",
            headers=auth_header(token),
            json={"content": "do something slow", "permission_mode": "turbo"},
        )
        assert posted.status_code == 201, posted.text
        await asyncio.wait_for(started.wait(), timeout=15.0)

        cancelled = await api_client.post(
            f"/api/v2/teams/{team_id}/sessions/{session_id}/cancel",
            headers=auth_header(token),
        )
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["cancelled"] is True

        # Wait until the registry clears (turn unwound cleanly).
        for _ in range(60):
            if not _active_turns.get(uuid.UUID(session_id)):
                break
            await asyncio.sleep(0.05)
        idle = await api_client.post(
            f"/api/v2/teams/{team_id}/sessions/{session_id}/cancel",
            headers=auth_header(token),
        )
        assert idle.status_code == 200, idle.text
        assert idle.json()["cancelled"] is False
    finally:
        release.set()
        set_model_factory(None)
        _active_turns.pop(uuid.UUID(session_id), None)
