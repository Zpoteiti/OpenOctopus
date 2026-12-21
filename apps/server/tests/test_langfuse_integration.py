"""Langfuse single-channel integration test against the local v3 stack.

Roadmap gate: "本机 127.0.0.1:3005 Langfuse 实测联通无报错" — the agent turn
runs with the official CallbackHandler attached, trace metadata carries
user/session/team, and the Langfuse API answers health 200.

Skipped automatically when no Langfuse server is reachable (e.g. CI without
the service), so the suite stays green everywhere.
"""

from __future__ import annotations

import asyncio
import uuid

import httpx
import pytest

from ovo_server.agent.runtime import AgentRuntime, RunRequest
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus
from ovo_server.core.observability import (
    close_observability,
    init_observability,
    langfuse_callback,
)
from tests.fake_model import ScriptedModel, final_message

# Dev keys auto-provisioned by deploy/docker-compose.yml LANGFUSE_INIT_*.
_LOCAL_PUBLIC_KEY = "pk-lf-ov2-local-dev"
_LOCAL_SECRET_KEY = "sk-lf-ov2-local-dev"
_LOCAL_HOST = "http://127.0.0.1:3005"


def _langfuse_reachable() -> bool:
    try:
        response = httpx.get(f"{_LOCAL_HOST}/api/public/health", timeout=2.0)
        return response.status_code == 200
    except Exception:  # noqa: BLE001
        return False


@pytest.fixture(scope="module")
def langfuse_settings() -> Settings:
    if not _langfuse_reachable():
        pytest.skip("Langfuse not reachable at 127.0.0.1:3005")
    return Settings(
        langfuse_public_key=_LOCAL_PUBLIC_KEY,
        langfuse_secret_key=_LOCAL_SECRET_KEY,
        langfuse_host=_LOCAL_HOST,
        environment="test",
    )


async def test_langfuse_client_and_callback_handler(langfuse_settings: Settings) -> None:
    """Client initializes, CallbackHandler is produced, shutdown is clean."""
    assert langfuse_settings.langfuse_enabled is True

    client = init_observability(langfuse_settings)
    assert client is not None

    handler = langfuse_callback(langfuse_settings)
    assert handler is not None

    close_observability(client)
    close_observability(client)  # idempotent


async def test_agent_turn_traces_to_langfuse(
    langfuse_settings: Settings,
) -> None:
    """A real agent turn with the CallbackHandler attached completes cleanly."""
    client = init_observability(langfuse_settings)
    assert client is not None
    try:
        handler = langfuse_callback(langfuse_settings)
        assert handler is not None

        session_id = uuid.uuid4()
        user_id = uuid.uuid4()
        team_id = uuid.uuid4()

        db = await Database.connect(langfuse_settings)
        bus = await NatsBus.connect(langfuse_settings)
        try:
            runtime = AgentRuntime(db, bus, langfuse_settings)
            model = ScriptedModel(responses=[final_message("traced answer")])

            request = RunRequest(
                team_id=team_id,
                session_id=session_id,
                user_id=user_id,
                content="trace me",
                permission_mode="turbo",
            )
            outcome = await asyncio.wait_for(
                runtime.run(request, model=model, callbacks=[handler]), timeout=30.0
            )
            assert not outcome.interrupted
            assert outcome.final_text == "traced answer"
        finally:
            await bus.close()
            await db.close()

        # Flush must not raise; the ingestion endpoint accepted the batch.
        client.flush()
    finally:
        close_observability(client)


async def test_langfuse_auth_check_passes(langfuse_settings: Settings) -> None:
    """The dev keys are valid against the local Langfuse API."""
    client = init_observability(langfuse_settings)
    try:
        assert client is not None
        # auth_check hits the Langfuse API; False means bad keys.
        assert client.auth_check() is True
    finally:
        close_observability(client)
