"""QA P2-10: the lightweight /model-config/test connectivity probe.

The probe builds the model through the SAME construction path a chat turn
uses (factory slot first) and issues one tiny prompt under a hard timeout.
The plaintext API key is never echoed.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from ovo_server.agent.model_router import ModelBuildError, set_model_factory
from tests.conftest import auth_header, register_user, unique_name
from tests.fake_model import ScriptedModel, final_message


def _pong_factory(config: Any) -> Any:
    return ScriptedModel(responses=[final_message("pong")])


@pytest.fixture()
def clean_factory() -> Any:
    yield set_model_factory
    set_model_factory(None)


async def test_probe_reports_success_without_echoing_the_key(
    api_client: httpx.AsyncClient, clean_factory: Any
) -> None:
    token, _ = await register_user(api_client, display_name="Prober")
    set_model_factory(_pong_factory)

    response = await api_client.post(
        "/api/v2/model-config/test",
        headers=auth_header(token),
        json={
            "provider": "gemini",
            "model_name": "gemini-flash-latest",
            "api_key": "sk-super-secret-value",
            "base_url": None,
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    assert body["provider"] == "gemini"
    assert body["model_name"] == "gemini-flash-latest"
    assert body["latency_ms"] is not None
    assert body["reply_preview"] == "pong"
    # The plaintext key never appears anywhere in the response.
    assert "sk-super-secret-value" not in response.text


async def test_probe_build_failure_is_user_facing(
    api_client: httpx.AsyncClient, clean_factory: Any
) -> None:
    token, _ = await register_user(api_client, display_name="ProberFail")

    def exploding(config: Any) -> Any:
        raise ModelBuildError(
            "provider 'google_vertexai' is not installed on this server. "
            "Install the matching langchain integration package."
        )

    set_model_factory(exploding)
    response = await api_client.post(
        "/api/v2/model-config/test",
        headers=auth_header(token),
        json={"provider": "google_vertexai", "model_name": "x", "api_key": "sk-x"},
    )
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["error"] == "model_build_failed"
    assert "google_vertexai" in detail["message"]


async def test_probe_provider_error_is_survaced(
    api_client: httpx.AsyncClient, clean_factory: Any
) -> None:
    token, _ = await register_user(api_client, display_name="ProberErr")

    class _RejectingModel(ScriptedModel):
        def _generate(
            self,
            messages: Any,
            stop: Any = None,
            run_manager: Any = None,
            **kw: Any,
        ) -> Any:
            raise RuntimeError("401 invalid API key")

    set_model_factory(lambda config: _RejectingModel(responses=[final_message("pong")]))
    response = await api_client.post(
        "/api/v2/model-config/test",
        headers=auth_header(token),
        json={"provider": "openai", "model_name": "gpt-4o", "api_key": "sk-bad"},
    )
    assert response.status_code == 502, response.text
    assert response.json()["detail"]["error"] == "provider_error"
    assert "invalid API key" in response.json()["detail"]["message"]


async def test_probe_falls_back_to_team_config_without_inline_key(
    api_client: httpx.AsyncClient, clean_factory: Any
) -> None:
    token, _ = await register_user(api_client, display_name="ProberTeam")
    team_response = await api_client.post(
        "/api/v2/teams", headers=auth_header(token), json={"name": unique_name("Probe Corp")}
    )
    assert team_response.status_code == 201
    team_id = team_response.json()["id"]

    upsert = await api_client.post(
        f"/api/v2/teams/{team_id}/model-connections",
        headers=auth_header(token),
        json={
            "name": "team-openai",
            "provider": "openai",
            "default_model": "gpt-4o",
            "api_key": "sk-team-key",
            "is_default": True,
        },
    )
    assert upsert.status_code == 201, upsert.text

    set_model_factory(_pong_factory)
    response = await api_client.post(
        "/api/v2/model-config/test",
        headers=auth_header(token),
        json={"provider": "openai", "model_name": "gpt-4o", "team_id": team_id},
    )
    assert response.status_code == 200, response.text
    assert response.json()["ok"] is True
    assert "sk-team-key" not in response.text


async def test_probe_without_inline_key_does_not_crash(
    api_client: httpx.AsyncClient, clean_factory: Any
) -> None:
    """An empty API-key field simply probes with no key (no 500)."""
    token, _ = await register_user(api_client, display_name="ProberEmpty")
    set_model_factory(_pong_factory)

    response = await api_client.post(
        "/api/v2/model-config/test",
        headers=auth_header(token),
        json={"provider": "openai", "model_name": "gpt-4o"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["ok"] is True
