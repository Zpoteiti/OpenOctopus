"""Hard backend & IM model capability isolation + Node.js >= 24 installer checks.

Covers:
- Explicit org ``voice_realtime`` connection cannot be used for chat (model
  resolver raises ``ModelAccessDeniedError`` and ``POST /messages`` returns 403).
- Implicit resolution skips non-chat-only connections across personal and org
  tiers (and picks a ``chat`` connection when one exists).
- IM ``list_callable_models_for_user`` excludes non-chat connections.
- Voice realtime-token enforces ``allowed_models`` and locks Gemini ephemeral
  tokens to the requested live model via ``live_connect_constraints``.
- Served installer scripts require Node.js >= 24.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from ovo_server.api.v2 import voice as voice_module
from ovo_server.channels.commands import list_callable_models_for_user
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.models import User
from ovo_server.services.model_resolver import (
    ModelAccessDeniedError,
    NoModelConfiguredError,
    resolve_model_config,
)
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


async def _create_team(api_client: httpx.AsyncClient, token: str, name: str) -> str:
    response = await api_client.post(
        "/api/v2/teams", headers=auth_header(token), json={"name": unique_name(name)}
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def _create_personal_connection(
    api_client: httpx.AsyncClient,
    token: str,
    *,
    name: str,
    default_model: str,
    model_capabilities: list[str] | None = None,
    provider: str = "openai",
    api_key: str = "sk-test-dummy",
    base_url: str | None = None,
    allowed_models: list[str] | None = None,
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
    if allowed_models is not None:
        payload["allowed_models"] = allowed_models
    response = await api_client.post(
        "/api/v2/me/model-connections",
        headers=auth_header(token),
        json=payload,
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _create_org_connection(
    api_client: httpx.AsyncClient,
    token: str,
    team_id: str,
    *,
    name: str,
    default_model: str,
    model_capabilities: list[str] | None = None,
    provider: str = "openai",
    api_key: str = "sk-test-dummy",
    base_url: str | None = None,
    allowed_models: list[str] | None = None,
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
    if allowed_models is not None:
        payload["allowed_models"] = allowed_models
    response = await api_client.post(
        f"/api/v2/teams/{team_id}/model-connections",
        headers=auth_header(token),
        json=payload,
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_org_voice_realtime_connection_rejected_for_chat(
    api_client: httpx.AsyncClient,
    database: Database,
    settings: Settings,
) -> None:
    token, user_json = await register_user(api_client, display_name="Iso Org Owner")
    user_id = uuid.UUID(str(user_json["id"]))
    team_id = await _create_team(api_client, token, "Iso Voice Org")

    voice_conn = await _create_org_connection(
        api_client,
        token,
        team_id,
        name="Org Realtime Key",
        provider="google_genai",
        default_model="gemini-2.0-flash-live-001",
        model_capabilities=["voice_realtime"],
    )
    voice_conn_id = uuid.UUID(str(voice_conn["id"]))

    # Explicit resolver call for chat must reject the voice-only connection.
    async with database.session() as db:
        with pytest.raises(ModelAccessDeniedError):
            await resolve_model_config(
                db,
                settings,
                team_id=uuid.UUID(team_id),
                user_id=user_id,
                connection_id=voice_conn_id,
                model_name="gemini-2.0-flash-live-001",
            )
        # Stale-fallback mode falls through to implicit tiers and finds nothing.
        with pytest.raises(NoModelConfiguredError):
            await resolve_model_config(
                db,
                settings,
                team_id=uuid.UUID(team_id),
                user_id=user_id,
                connection_id=voice_conn_id,
                model_name="gemini-2.0-flash-live-001",
                fallback_on_stale_connection=True,
            )

    # Explicit chat request through POST /messages is rejected with 403.
    session_resp = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions",
        headers=auth_header(token),
        json={"title": "Iso chat session"},
    )
    assert session_resp.status_code == 201, session_resp.text
    session_id = session_resp.json()["id"]

    posted = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/messages",
        headers=auth_header(token),
        json={
            "content": "hello",
            "connection_id": str(voice_conn_id),
            "model_name": "gemini-2.0-flash-live-001",
        },
    )
    assert posted.status_code == 403, posted.text
    assert "chat" in posted.text


@pytest.mark.parametrize(
    "capability", ["voice_realtime", "stt", "tts", "fast_decision"]
)
async def test_implicit_resolver_skips_non_chat_connections(
    api_client: httpx.AsyncClient,
    database: Database,
    settings: Settings,
    capability: str,
) -> None:
    token, user_json = await register_user(
        api_client, display_name=f"Iso Implicit {capability}"
    )
    user_id = uuid.UUID(str(user_json["id"]))
    team_id = await _create_team(api_client, token, f"Iso {capability} Org")
    team_uuid = uuid.UUID(team_id)

    # Personal + active-org connections that only support the non-chat capability.
    await _create_personal_connection(
        api_client,
        token,
        name=f"Personal {capability}",
        default_model="gpt-4o",
        model_capabilities=[capability],
    )
    await _create_org_connection(
        api_client,
        token,
        team_id,
        name=f"Org {capability}",
        default_model="gpt-4o",
        model_capabilities=[capability],
    )

    async with database.session() as db:
        with pytest.raises(NoModelConfiguredError):
            await resolve_model_config(
                db, settings, team_id=team_uuid, user_id=user_id
            )

    # Tier 3: another joined org with a chat connection is skipped over only
    # non-chat connections and resolves the chat model.
    other_token, _ = await register_user(
        api_client, display_name=f"Iso Other Org {capability}"
    )
    other_team_id = await _create_team(
        api_client, other_token, f"Iso Other {capability} Org"
    )
    other_chat = await _create_org_connection(
        api_client,
        other_token,
        other_team_id,
        name="Other Org Chat",
        default_model="gpt-4o-mini",
        model_capabilities=["chat"],
    )
    invite = await api_client.post(
        f"/api/v2/teams/{other_team_id}/invites",
        headers=auth_header(other_token),
        json={"role": "member"},
    )
    assert invite.status_code == 201, invite.text
    joined = await api_client.post(
        "/api/v2/teams/join",
        headers=auth_header(token),
        json={"code": invite.json()["code"]},
    )
    assert joined.status_code == 200, joined.text

    async with database.session() as db:
        tier3 = await resolve_model_config(
            db, settings, team_id=team_uuid, user_id=user_id
        )
    assert tier3.connection_id == uuid.UUID(str(other_chat["id"]))
    assert tier3.billed_to == f"org:{other_team_id}"

    # Tier 2: adding a chat connection to the active org takes precedence.
    active_chat = await _create_org_connection(
        api_client,
        token,
        team_id,
        name="Active Org Chat",
        default_model="gpt-4o-mini",
        model_capabilities=["chat"],
    )
    async with database.session() as db:
        tier2 = await resolve_model_config(
            db, settings, team_id=team_uuid, user_id=user_id
        )
    assert tier2.connection_id == uuid.UUID(str(active_chat["id"]))
    assert tier2.billed_to == f"org:{team_id}"

    # Tier 1: a personal chat connection wins over all org pools.
    personal_chat = await _create_personal_connection(
        api_client,
        token,
        name="Personal Chat",
        default_model="gpt-4o-mini",
        model_capabilities=["chat"],
    )
    async with database.session() as db:
        tier1 = await resolve_model_config(
            db, settings, team_id=team_uuid, user_id=user_id
        )
    assert tier1.connection_id == uuid.UUID(str(personal_chat["id"]))
    assert tier1.billed_to == f"user:{user_id}"


async def test_list_callable_models_excludes_voice_realtime_connections(
    api_client: httpx.AsyncClient,
    database: Database,
) -> None:
    token, user_json = await register_user(api_client, display_name="Iso Callable")
    user_id = uuid.UUID(str(user_json["id"]))
    team_id = await _create_team(api_client, token, "Iso Callable Org")

    personal_voice = await _create_personal_connection(
        api_client,
        token,
        name="Personal Voice",
        provider="google_genai",
        default_model="gemini-2.0-flash-live-001",
        model_capabilities=["voice_realtime"],
    )
    personal_chat = await _create_personal_connection(
        api_client,
        token,
        name="Personal Chat",
        default_model="gpt-4o-mini",
        model_capabilities=["chat"],
    )
    org_voice = await _create_org_connection(
        api_client,
        token,
        team_id,
        name="Org Voice",
        provider="google_genai",
        default_model="gemini-2.0-flash-live-001",
        model_capabilities=["voice_realtime"],
    )
    org_chat = await _create_org_connection(
        api_client,
        token,
        team_id,
        name="Org Chat",
        default_model="gpt-4o-mini",
        model_capabilities=["chat"],
    )

    async with database.session() as db:
        user = await db.get(User, user_id)
        assert user is not None
        candidates = await list_callable_models_for_user(
            db, team_id=uuid.UUID(team_id), user=user
        )

    connection_ids = {candidate.connection_id for candidate in candidates}
    assert str(personal_chat["id"]) in connection_ids
    assert str(org_chat["id"]) in connection_ids
    assert str(personal_voice["id"]) not in connection_ids
    assert str(org_voice["id"]) not in connection_ids


async def test_realtime_token_enforces_allowed_models_and_gemini_constraints(
    api_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token, _ = await register_user(api_client, display_name="Iso Realtime")
    allowed_model = "gemini-2.0-flash-live-001"
    conn = await _create_personal_connection(
        api_client,
        token,
        name="Gemini Live Key",
        provider="google_genai",
        api_key="gm-real-gemini-key",
        base_url="https://generativelanguage.googleapis.com",
        default_model=allowed_model,
        model_capabilities=["voice_realtime"],
        allowed_models=[allowed_model],
    )

    seen_bodies: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/v1alpha/auth_tokens")
        assert request.headers["x-goog-api-key"] == "gm-real-gemini-key"
        seen_bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "name": "auth_tokens/ephemeral_gemini_iso",
                "expire_time": "2026-12-23T12:30:00Z",
            },
        )

    requests = _install_mock_http(monkeypatch, _handler)

    # Model outside allowed_models -> 403 and no upstream call.
    rejected = await api_client.post(
        "/api/v2/voice/realtime-token",
        headers=auth_header(token),
        json={
            "model_connection_id": conn["id"],
            "model": "gemini-2.0-flash-live-999",
        },
    )
    assert rejected.status_code == 403, rejected.text
    assert rejected.json()["detail"]["error"] == "model_not_allowed"
    assert requests == []
    assert seen_bodies == []

    # Allowed model -> 200 with model-locked live connection constraints.
    accepted = await api_client.post(
        "/api/v2/voice/realtime-token",
        headers=auth_header(token),
        json={"model_connection_id": conn["id"], "model": allowed_model},
    )
    assert accepted.status_code == 200, accepted.text
    body = accepted.json()
    assert body["provider"] == "gemini_live"
    assert body["model"] == allowed_model
    assert body["client_secret"] == "auth_tokens/ephemeral_gemini_iso"
    assert "gm-real-gemini-key" not in accepted.text
    assert len(requests) == 1
    assert seen_bodies[0]["live_connect_constraints"] == {
        "model": f"models/{allowed_model}"
    }


async def test_voice_stt_and_tts_enforce_allowed_models_and_capability(
    api_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token, _ = await register_user(api_client, display_name="Iso Voice Models")
    stt_conn = await _create_personal_connection(
        api_client,
        token,
        name="STT Allowed",
        provider="openai",
        api_key="sk-stt",
        default_model="whisper-1",
        model_capabilities=["stt"],
        allowed_models=["whisper-1"],
    )
    tts_conn = await _create_personal_connection(
        api_client,
        token,
        name="TTS Allowed",
        provider="openai",
        api_key="sk-tts",
        default_model="tts-1",
        model_capabilities=["tts"],
        allowed_models=["tts-1"],
    )
    chat_conn = await _create_personal_connection(
        api_client,
        token,
        name="Chat Only",
        default_model="gpt-4o",
        model_capabilities=["chat"],
    )

    requests = _install_mock_http(
        monkeypatch,
        lambda _req: httpx.Response(200, json={"text": "ok"}),
    )

    stt_denied = await api_client.post(
        "/api/v2/voice/stt",
        headers=auth_header(token),
        files={"file": ("clip.webm", b"audio-bytes", "audio/webm")},
        data={
            "model_connection_id": stt_conn["id"],
            "model": "whisper-other",
        },
    )
    assert stt_denied.status_code == 403, stt_denied.text
    assert stt_denied.json()["detail"]["error"] == "model_not_allowed"

    tts_denied = await api_client.post(
        "/api/v2/voice/tts",
        headers=auth_header(token),
        json={
            "text": "hi",
            "model_connection_id": tts_conn["id"],
            "model": "tts-other",
        },
    )
    assert tts_denied.status_code == 403, tts_denied.text
    assert tts_denied.json()["detail"]["error"] == "model_not_allowed"

    # Explicit chat-only connection rejected with capability_not_supported.
    wrong_cap = await api_client.post(
        "/api/v2/voice/tts",
        headers=auth_header(token),
        json={"text": "hi", "model_connection_id": chat_conn["id"]},
    )
    assert wrong_cap.status_code == 422, wrong_cap.text
    assert wrong_cap.json()["detail"]["error"] == "capability_not_supported"
    assert wrong_cap.json()["detail"]["capability"] == "tts"
    assert requests == []


async def test_install_scripts_require_node_24(api_client: httpx.AsyncClient) -> None:
    sh = await api_client.get("/install.sh")
    assert sh.status_code == 200
    assert "Node.js >= 24" in sh.text
    assert "-lt 24" in sh.text
    assert ">= 20" not in sh.text
    assert "-lt 20" not in sh.text

    ps1 = await api_client.get("/install.ps1")
    assert ps1.status_code == 200
    assert "Node.js >= 24" in ps1.text
    assert "-lt 24" in ps1.text
    assert ">= 20" not in ps1.text
    assert "-lt 20" not in ps1.text
