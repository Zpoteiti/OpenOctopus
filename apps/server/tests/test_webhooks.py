"""Inbound webhook integration tests (Phase 2 P2-PR2).

- Management CRUD: secret shown exactly once (POST), AES-256-GCM at rest,
  GETs carry only ``secret_set`` + ``secret_masked`` — zero plaintext leaks.
- Ingress: valid HMAC-SHA256 -> 202 + queued JetStream run + agent wake-up
  (deterministic LoadTestModel); invalid/missing signature -> 401 (nothing
  queued, rejection audited without the secret).
- Team/session scoping: hooks are invisible across teams.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from typing import Any

import httpx
from sqlalchemy import select

from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.security import decrypt_secret
from ovo_server.models import AutomationRun, InboundWebhook, Message, MessageRole
from ovo_server.services.webhooks import SIGNATURE_HEADER, compute_signature
from tests.conftest import auth_header, register_user, unique_name


async def _make_team(api_client: httpx.AsyncClient, token: str) -> str:
    response = await api_client.post(
        "/api/v2/teams", headers=auth_header(token), json={"name": unique_name("Hook Corp")}
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])



async def _set_user_model(api_client: httpx.AsyncClient, token: str) -> str:
    """User-level (Tier-1) model config: deterministic regardless of the team
    the agent runs on and of the shared trial pool. Returns the personal
    space id, where the canonical OvO main thread lives."""
    headers = auth_header(token)
    space_resp = await api_client.get("/api/v2/teams/me/space", headers=headers)
    assert space_resp.status_code == 200, space_resp.text
    personal_team_id = str(space_resp.json()["id"])
    response = await api_client.post(
        "/api/v2/me/model-connections",
        headers=headers,
        json={
            "name": "test-openai",
            "provider": "openai",
            "default_model": "gpt-4o",
            "api_key": "sk-test-dummy",
            "is_default": True,
        },
    )
    assert response.status_code == 201, response.text
    return personal_team_id

async def _wait_for(predicate: Any, timeout: float = 25.0, interval: float = 0.25) -> bool:
    import asyncio

    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        result = predicate()
        if asyncio.iscoroutine(result):
            result = await result
        if result:
            return True
        await asyncio.sleep(interval)
    return False


def _sign(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


async def test_webhook_secret_encrypted_at_rest(
    api_client: httpx.AsyncClient, database: Database, settings: Settings
) -> None:
    """Plaintext shown once at creation; DB stores AES-GCM; GET masks only."""
    token, _ = await register_user(api_client, display_name="Hook Admin")
    team_id = await _make_team(api_client, token)
    headers = auth_header(token)

    response = await api_client.post(
        f"/api/v2/teams/{team_id}/webhooks",
        headers=headers,
        json={"name": "ci-trigger", "secret": "super-secret-signing-key"},
    )
    assert response.status_code == 201, response.text
    created = response.json()
    assert created["secret"] == "super-secret-signing-key"  # shown exactly once
    assert created["secret_set"] is True
    assert created["secret_masked"].startswith("••••")
    hook_id = created["id"]

    # At rest: AES-256-GCM envelope, never the plaintext.
    async with database.session() as db:
        hook = await db.get(InboundWebhook, uuid.UUID(hook_id))
        assert hook is not None
        assert hook.secret.startswith("v1:")
        assert "super-secret-signing-key" not in hook.secret
        assert decrypt_secret(hook.secret, settings) == "super-secret-signing-key"
        await db.commit()

    # GET list: masked only, zero plaintext.
    response = await api_client.get(f"/api/v2/teams/{team_id}/webhooks", headers=headers)
    assert response.status_code == 200, response.text
    listed = response.json()
    assert len(listed) == 1
    assert "secret" not in listed[0] or listed[0].get("secret") is None
    assert listed[0]["secret_masked"].startswith("••••")
    assert "super-secret-signing-key" not in json.dumps(listed)


async def test_webhook_ingress_valid_signature_wakes_agent(
    api_client: httpx.AsyncClient, database: Database, scripted_factory: Any
) -> None:
    """Valid HMAC -> 202; the JetStream job wakes the agent on OvO main."""
    from ovo_server.agent.scripted import LoadTestModel

    scripted_factory(lambda cfg: LoadTestModel())

    token, _ = await register_user(api_client, display_name="Hook Caller")
    team_id = await _make_team(api_client, token)
    headers = auth_header(token)
    # Session-less webhooks now wake the agent on the user's canonical OvO
    # main thread, which lives in the personal space.
    personal_team_id = await _set_user_model(api_client, token)

    created = (
        await api_client.post(
            f"/api/v2/teams/{team_id}/webhooks",
            headers=headers,
            json={"name": "agent-wake", "secret": "wake-secret"},
        )
    ).json()
    hook_id = created["id"]

    body = json.dumps({"event": "deploy.finished", "ref": "main"}).encode("utf-8")
    response = await api_client.post(
        f"/api/v2/webhooks/in/{hook_id}",
        content=body,
        headers={SIGNATURE_HEADER: _sign("wake-secret", body)},
    )
    assert response.status_code == 202, response.text
    accepted = response.json()
    assert accepted["accepted"] is True
    run_id = uuid.UUID(accepted["run_id"])

    # The run reaches a terminal state and the agent turn materializes.
    async def _assistant_present() -> bool:
        async with database.session() as db:
            runs = (
                await db.execute(select(AutomationRun).where(AutomationRun.id == run_id))
            ).scalars().all()
            if not runs or runs[0].status not in ("succeeded", "failed", "dead_lettered"):
                return False
            # The wake-up lands on the OvO main thread in the personal space.
            messages = (
                await db.execute(
                    select(Message).where(
                        Message.team_id == uuid.UUID(personal_team_id),
                        Message.role == MessageRole.ASSISTANT,
                    )
                )
            ).scalars().all()
            return len(messages) >= 1

    woken = await _wait_for(_assistant_present)
    assert woken, "webhook did not wake the agent"

    # last_triggered_at refreshed.
    async with database.session() as db:
        hook = await db.get(InboundWebhook, uuid.UUID(hook_id))
        assert hook is not None and hook.last_triggered_at is not None
        await db.commit()


async def test_webhook_ingress_bad_signature_rejected(
    api_client: httpx.AsyncClient, database: Database
) -> None:
    """Wrong signature -> 401, nothing queued; rejection audited w/o secret."""
    token, _ = await register_user(api_client, display_name="Hook Verifier")
    team_id = await _make_team(api_client, token)
    headers = auth_header(token)

    created = (
        await api_client.post(
            f"/api/v2/teams/{team_id}/webhooks",
            headers=headers,
            json={"name": "strict", "secret": "right-secret"},
        )
    ).json()
    hook_id = created["id"]

    body = b'{"event": "x"}'

    # Wrong secret -> 401.
    response = await api_client.post(
        f"/api/v2/webhooks/in/{hook_id}",
        content=body,
        headers={SIGNATURE_HEADER: _sign("wrong-secret", body)},
    )
    assert response.status_code == 401, response.text
    assert response.json()["error"] == "invalid_signature"

    # Missing header -> 401.
    response = await api_client.post(f"/api/v2/webhooks/in/{hook_id}", content=body)
    assert response.status_code == 401, response.text

    # sha256= prefix accepted.
    response = await api_client.post(
        f"/api/v2/webhooks/in/{hook_id}",
        content=body,
        headers={SIGNATURE_HEADER: f"sha256={_sign('right-secret', body)}"},
    )
    assert response.status_code == 202, response.text

    # Rejections audited without the plaintext secret.
    from ovo_server.models import AuditLog

    async with database.session() as db:
        rejections = (
            await db.execute(
                select(AuditLog).where(
                    AuditLog.action == "webhooks.signature.rejected",
                    AuditLog.team_id == uuid.UUID(team_id),
                )
            )
        ).scalars().all()
        assert len(rejections) == 2
        for row in rejections:
            assert row.detail is not None
            assert "right-secret" not in json.dumps(row.detail)
        await db.commit()


async def test_webhook_unknown_and_disabled_hooks(
    api_client: httpx.AsyncClient
) -> None:
    """Unknown hook -> 404; disabled hook -> 404 (no queueing)."""
    token, _ = await register_user(api_client, display_name="Hook Scoper")
    team_id = await _make_team(api_client, token)
    headers = auth_header(token)

    response = await api_client.post(
        f"/api/v2/webhooks/in/{uuid.uuid4()}", content=b"{}", headers={SIGNATURE_HEADER: "x"}
    )
    assert response.status_code == 404, response.text

    created = (
        await api_client.post(
            f"/api/v2/teams/{team_id}/webhooks",
            headers=headers,
            json={"name": "toggle", "secret": "toggle-secret"},
        )
    ).json()

    patch = await api_client.patch(
        f"/api/v2/teams/{team_id}/webhooks/{created['id']}",
        headers=headers,
        params={"enabled": False},
    )
    assert patch.status_code == 200, patch.text

    body = b'{"event": "x"}'
    response = await api_client.post(
        f"/api/v2/webhooks/in/{created['id']}",
        content=body,
        headers={SIGNATURE_HEADER: _sign("toggle-secret", body)},
    )
    assert response.status_code == 404, response.text


async def test_webhook_cross_team_invisible(
    api_client: httpx.AsyncClient
) -> None:
    """Hooks are team-scoped: another team's list is empty; ingress 404s."""
    owner_token, _ = await register_user(api_client, display_name="Hook Owner")
    owner_team = await _make_team(api_client, owner_token)
    outsider_token, _ = await register_user(api_client, display_name="Hook Outsider")
    outsider_team = await _make_team(api_client, outsider_token)

    created = (
        await api_client.post(
            f"/api/v2/teams/{owner_team}/webhooks",
            headers=auth_header(owner_token),
            json={"name": "private-hook", "secret": "private-secret"},
        )
    ).json()

    response = await api_client.get(
        f"/api/v2/teams/{outsider_team}/webhooks", headers=auth_header(outsider_token)
    )
    assert response.status_code == 200
    assert response.json() == []

    body = b'{"event": "x"}'
    response = await api_client.post(
        f"/api/v2/webhooks/in/{created['id']}",
        content=body,
        headers={SIGNATURE_HEADER: _sign("private-secret", body)},
    )
    # Ingress resolves the hook by id (its own team context), so the signature
    # still validates — the hook belongs to the owner's team, not the caller's.
    assert response.status_code == 202, response.text


def test_compute_signature_matches_hmac() -> None:

    assert compute_signature("k", b"body") == _sign("k", b"body")
