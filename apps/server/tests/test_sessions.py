"""Session/conversation API tests: CRUD, isolation, unread LEFT JOIN, reads,
HTTP-level HITL flow and the permission-mode decision matrix.

The HTTP-level HITL tests install a scripted model factory process-wide, so
the background turn engine runs deterministically without any network.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import httpx
import pytest
from langchain_core.tools import tool

from ovo_server.agent.model_router import set_model_factory
from tests.conftest import auth_header, register_user, unique_name
from tests.fake_model import ScriptedModel, final_message, tool_call_message


@tool
def execute(command: str) -> str:
    """Run a shell command (gated sensitive tool)."""
    return f"ran:{command}"


async def _make_team(client: httpx.AsyncClient, token: str, name: str, **kwargs: Any) -> dict:
    response = await client.post(
        "/api/v2/teams", headers=auth_header(token), json={"name": name, **kwargs}
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _make_session(client: httpx.AsyncClient, token: str, team_id: str) -> dict:
    response = await client.post(
        f"/api/v2/teams/{team_id}/sessions",
        headers=auth_header(token),
        json={"title": "Test session"},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _set_team_model(client: httpx.AsyncClient, token: str, team_id: str) -> None:
    response = await client.post(
        f"/api/v2/teams/{team_id}/model-connections",
        headers=auth_header(token),
        json={
            "name": "test-openai",
            "provider": "openai",
            "default_model": "gpt-4o",
            "api_key": "sk-test-dummy",
            "is_default": True,
        },
    )
    assert response.status_code == 201, response.text


async def _wait_for(predicate: Any, timeout: float = 20.0, interval: float = 0.25) -> None:
    """Poll ``predicate`` (sync or async) until truthy or timeout."""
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


@pytest.fixture()
def scripted_factory() -> Any:
    """Install/clear the process-wide scripted model factory around a test."""
    yield set_model_factory
    set_model_factory(None)


async def test_session_crud_and_isolation(api_client: httpx.AsyncClient) -> None:
    owner_token, _ = await register_user(api_client, display_name="Owner")
    outsider_token, _ = await register_user(api_client, display_name="Outsider")

    team = await _make_team(api_client, owner_token, unique_name("Sess Corp"))
    team_id = team["id"]

    session = await _make_session(api_client, owner_token, team_id)
    session_id = session["id"]

    # Creator sees it.
    listed = await api_client.get(
        f"/api/v2/teams/{team_id}/sessions", headers=auth_header(owner_token)
    )
    assert listed.status_code == 200
    assert session_id in [s["id"] for s in listed.json()]

    # Outsider: known team, not a member -> 403.
    forbidden = await api_client.get(
        f"/api/v2/teams/{team_id}/sessions/{session_id}", headers=auth_header(outsider_token)
    )
    assert forbidden.status_code == 403

    # Unknown team -> 404.
    missing = await api_client.get(
        f"/api/v2/teams/{uuid.uuid4()}/sessions/{session_id}",
        headers=auth_header(owner_token),
    )
    assert missing.status_code == 404

    # Rename.
    renamed = await api_client.patch(
        f"/api/v2/teams/{team_id}/sessions/{session_id}",
        headers=auth_header(owner_token),
        json={"title": "Renamed session"},
    )
    assert renamed.status_code == 200
    assert renamed.json()["title"] == "Renamed session"

    # Delete.
    deleted = await api_client.delete(
        f"/api/v2/teams/{team_id}/sessions/{session_id}", headers=auth_header(owner_token)
    )
    assert deleted.status_code == 204


async def test_unread_counts_use_explicit_left_join(
    api_client: httpx.AsyncClient, database: object
) -> None:
    """Unread counting: explicit LEFT JOIN, multi-session sequential reads."""
    from ovo_server.models import MessageKind, MessageRole
    from ovo_server.services import session_service

    token, user_json = await register_user(api_client, display_name="Reader")
    user_id = uuid.UUID(str(user_json["id"]))

    team = await _make_team(api_client, token, unique_name("Unread Corp"))
    team_id = team["id"]
    s1 = await _make_session(api_client, token, team_id)
    s2 = await _make_session(api_client, token, team_id)

    # Seed messages directly: 2 in s1, 1 in s2 (assistant turns, author NULL).
    async with database.session_factory() as db:  # type: ignore[attr-defined]
        for _ in range(2):
            await session_service.store_message(
                db,
                team_id=uuid.UUID(team_id),
                session_id=uuid.UUID(s1["id"]),
                author_id=None,
                role=MessageRole.ASSISTANT,
                kind=MessageKind.MESSAGE,
                content="assistant reply",
            )
        await session_service.store_message(
            db,
            team_id=uuid.UUID(team_id),
            session_id=uuid.UUID(s2["id"]),
            author_id=None,
            role=MessageRole.ASSISTANT,
            kind=MessageKind.MESSAGE,
            content="assistant reply s2",
        )
        # A user-authored message must NOT count as unread for its author.
        await session_service.store_message(
            db,
            team_id=uuid.UUID(team_id),
            session_id=uuid.UUID(s1["id"]),
            author_id=user_id,
            role=MessageRole.USER,
            kind=MessageKind.MESSAGE,
            content="my own message",
        )
        await db.commit()

    listed = await api_client.get(
        f"/api/v2/teams/{team_id}/sessions", headers=auth_header(token)
    )
    assert listed.status_code == 200
    unread = {s["id"]: s["unread_count"] for s in listed.json()}
    assert unread[s1["id"]] == 2, "s1 should have 2 unread assistant messages"
    assert unread[s2["id"]] == 1, "s2 should have 1 unread assistant message"

    # Mark s1 read -> unread drops to 0; s2 untouched (sequential reads).
    marked = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{s1['id']}/read", headers=auth_header(token)
    )
    assert marked.status_code == 204

    listed_after = await api_client.get(
        f"/api/v2/teams/{team_id}/sessions", headers=auth_header(token)
    )
    unread_after = {s["id"]: s["unread_count"] for s in listed_after.json()}
    assert unread_after[s1["id"]] == 0
    assert unread_after[s2["id"]] == 1

    # Mark s2 read too.
    await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{s2['id']}/read", headers=auth_header(token)
    )
    listed_final = await api_client.get(
        f"/api/v2/teams/{team_id}/sessions", headers=auth_header(token)
    )
    assert all(s["unread_count"] == 0 for s in listed_final.json())


async def test_post_message_persists_and_returns_user_turn(
    api_client: httpx.AsyncClient, scripted_factory: Any
) -> None:
    """POST message persists the user turn immediately (201) and runs async."""
    scripted_factory(
        lambda cfg: ScriptedModel(responses=[final_message("hello back")])
    )

    token, _ = await register_user(api_client, display_name="Chatter")
    team = await _make_team(api_client, token, unique_name("Chat Corp"))
    team_id = team["id"]
    await _set_team_model(api_client, token, team_id)
    session = await _make_session(api_client, token, team_id)

    posted = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{session['id']}/messages",
        headers=auth_header(token),
        json={"content": "hi there"},
    )
    assert posted.status_code == 201, posted.text
    body = posted.json()
    assert body["role"] == "user"
    assert body["content"] == "hi there"

    # The assistant turn materializes asynchronously.
    async def _assistant_present() -> bool:
        response = await api_client.get(
            f"/api/v2/teams/{team_id}/sessions/{session['id']}/messages",
            headers=auth_header(token),
        )
        messages = response.json()
        return any(m["role"] == "assistant" for m in messages)

    await _wait_for(_assistant_present)

    history = await api_client.get(
        f"/api/v2/teams/{team_id}/sessions/{session['id']}/messages",
        headers=auth_header(token),
    )
    roles = [m["role"] for m in history.json()]
    assert "user" in roles and "assistant" in roles


async def test_http_hitl_interrupt_and_cross_runtime_resolve(
    api_client: httpx.AsyncClient, scripted_factory: Any
) -> None:
    """Full HTTP HITL: message -> interrupt -> approvals API -> resolve -> done."""
    scripted_factory(
        lambda cfg: ScriptedModel(
            responses=[
                tool_call_message("execute", {"command": "ls"}, call_id="http-1"),
                final_message("http finished"),
            ]
        )
    )

    token, _ = await register_user(api_client, display_name="Approver")
    team = await _make_team(api_client, token, unique_name("Hitl Corp"))
    team_id = team["id"]
    await _set_team_model(api_client, token, team_id)
    session = await _make_session(api_client, token, team_id)
    session_id = session["id"]

    await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/messages",
        headers=auth_header(token),
        json={"content": "run something sensitive"},
    )

    # Poll the approvals endpoint until the background turn suspends.
    async def _pending() -> bool:
        response = await api_client.get(
            f"/api/v2/teams/{team_id}/sessions/{session_id}/approvals",
            headers=auth_header(token),
        )
        return response.status_code == 200 and response.json()["pending"] is True

    await _wait_for(_pending)

    approvals = await api_client.get(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/approvals",
        headers=auth_header(token),
    )
    body = approvals.json()
    assert body["pending"] is True
    assert body["actions"][0]["name"] == "execute"
    assert "approve" in body["allowed_decisions"]

    # Resolve with approve.
    resolved = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/approvals/resolve",
        headers=auth_header(token),
        json={"decision": "approve"},
    )
    assert resolved.status_code == 200
    assert resolved.json()["pending"] is False

    # The resumed turn completes and persists the assistant message.
    async def _assistant_present() -> bool:
        response = await api_client.get(
            f"/api/v2/teams/{team_id}/sessions/{session_id}/messages",
            headers=auth_header(token),
        )
        return any(m["role"] == "assistant" and m["kind"] == "message" for m in response.json())

    await _wait_for(_assistant_present)

    # No pending approval remains.
    after = await api_client.get(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/approvals",
        headers=auth_header(token),
    )
    assert after.json()["pending"] is False

    # Resolving twice -> 409.
    again = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/approvals/resolve",
        headers=auth_header(token),
        json={"decision": "approve"},
    )
    assert again.status_code == 409


async def test_read_only_matrix_rejects_respond_decision(
    api_client: httpx.AsyncClient, scripted_factory: Any
) -> None:
    """read_only teams allow only approve/reject — 'respond' is 422."""
    scripted_factory(
        lambda cfg: ScriptedModel(
            responses=[
                tool_call_message("execute", {"command": "ls"}, call_id="ro-1"),
                final_message("ro finished"),
            ]
        )
    )

    token, _ = await register_user(api_client, display_name="Strict")
    await api_client.patch(
        "/api/v2/auth/me/preferences",
        headers=auth_header(token),
        json={"default_permission_mode": "read_only"},
    )
    team = await _make_team(api_client, token, unique_name("ReadOnly Corp"))
    team_id = team["id"]
    await _set_team_model(api_client, token, team_id)
    session = await _make_session(api_client, token, team_id)
    session_id = session["id"]

    await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/messages",
        headers=auth_header(token),
        json={"content": "sensitive please"},
    )

    async def _pending() -> bool:
        response = await api_client.get(
            f"/api/v2/teams/{team_id}/sessions/{session_id}/approvals",
            headers=auth_header(token),
        )
        return response.status_code == 200 and response.json()["pending"] is True

    await _wait_for(_pending)

    approvals = await api_client.get(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/approvals",
        headers=auth_header(token),
    )
    assert approvals.json()["allowed_decisions"] == ["approve", "reject"]

    bad = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/approvals/resolve",
        headers=auth_header(token),
        json={"decision": "respond", "message": "let me answer"},
    )
    assert bad.status_code == 422

    # approve works.
    good = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/approvals/resolve",
        headers=auth_header(token),
        json={"decision": "approve"},
    )
    assert good.status_code == 200


async def test_no_model_configured_yields_422(
    api_client: httpx.AsyncClient, database: object
) -> None:
    """Without any model tier, posting a message fails fast with 422."""
    from sqlalchemy import select

    from ovo_server.models import InstanceTrialPolicy

    token, _ = await register_user(api_client, display_name="Configless")
    team = await _make_team(api_client, token, unique_name("NoModel Corp"))
    session = await _make_session(api_client, token, team["id"])

    # Disable the trial tier directly so no resolver tier applies.
    async with database.session_factory() as db:  # type: ignore[attr-defined]
        policy = (
            await db.execute(select(InstanceTrialPolicy).limit(1))
        ).scalar_one_or_none()
        if policy is None:
            db.add(
                InstanceTrialPolicy(
                    enabled=False,
                    max_rounds_per_user_per_day=20,
                    max_cost_usd_per_user_per_day=1,
                    provider="openai",
                    model_name="gpt-4o-mini",
                )
            )
        else:
            policy.enabled = False
        await db.commit()

    posted = await api_client.post(
        f"/api/v2/teams/{team['id']}/sessions/{session['id']}/messages",
        headers=auth_header(token),
        json={"content": "any text"},
    )
    assert posted.status_code == 422
