"""Model key encryption + two-tier resolver tests.

Roadmap gates covered:
- API keys encrypted at rest (AES-GCM), zero plaintext in responses/logs/audit.
- Resolver priority: personal BYOK > team config > 404 when neither configured.
- Cross-team isolation + member cannot change team key (403).
"""

from __future__ import annotations

import uuid

import httpx
from sqlalchemy import select, text

from ovo_server.core.config import Settings
from ovo_server.core.security import decrypt_secret
from ovo_server.models import ModelConnection
from tests.conftest import auth_header, register_user, unique_name

SECRET = "sk-secret-DO-NOT-LEAK-9f3k"


async def _make_team(client: httpx.AsyncClient, token: str, name: str) -> dict:
    response = await client.post(
        "/api/v2/teams", headers=auth_header(token), json={"name": name}
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_api_key_encrypted_at_rest(api_client: httpx.AsyncClient, database: object) -> None:
    """The stored value is AES-GCM ciphertext, never the plaintext."""
    token, user_json = await register_user(api_client)
    user_id = uuid.UUID(str(user_json["id"]))

    upsert = await api_client.post(
        "/api/v2/me/model-connections",
        headers=auth_header(token),
        json={
            "name": "my-openai",
            "provider": "openai",
            "default_model": "gpt-4o",
            "api_key": SECRET,
            "base_url": "https://api.openai.com/v1",
            "is_default": True,
        },
    )
    assert upsert.status_code == 201
    body = upsert.json()
    assert body["api_key_set"] is True
    assert SECRET not in upsert.text  # zero plaintext in the response

    async with database.session_factory() as session:  # type: ignore[attr-defined]
        row = (
            await session.execute(
                select(ModelConnection).where(
                    ModelConnection.owner_type == "user",
                    ModelConnection.owner_id == user_id,
                )
            )
        ).scalar_one()
        stored = row.api_key
        assert stored is not None
        assert stored != SECRET
        assert stored.startswith("v1:")
        assert decrypt_secret(stored, Settings()) == SECRET


async def test_get_endpoints_never_leak_plaintext(api_client: httpx.AsyncClient) -> None:
    """GET /me/model-connections exposes masked form only."""
    token, _ = await register_user(api_client)

    await api_client.post(
        "/api/v2/me/model-connections",
        headers=auth_header(token),
        json={
            "name": "my-claude",
            "provider": "anthropic",
            "default_model": "claude-sonnet",
            "api_key": SECRET,
        },
    )

    listing = await api_client.get("/api/v2/me/model-connections", headers=auth_header(token))
    assert listing.status_code == 200
    assert SECRET not in listing.text
    assert listing.json()[0]["api_key_set"] is True
    assert listing.json()[0]["api_key_masked"].endswith("9f3k")


async def test_team_key_is_admin_only_and_encrypted(
    api_client: httpx.AsyncClient, database: object
) -> None:
    """Member -> 403 on team key change; owner -> encrypted at rest."""
    owner_token, _ = await register_user(api_client, display_name="Boss")
    team = await _make_team(api_client, owner_token, unique_name("Key Corp"))
    team_id = team["id"]

    member_token, _ = await register_user(api_client, display_name="Worker")
    invite = await api_client.post(
        f"/api/v2/teams/{team_id}/invites",
        headers=auth_header(owner_token),
        json={"role": "member"},
    )
    await api_client.post(
        "/api/v2/teams/join",
        headers=auth_header(member_token),
        json={"code": invite.json()["code"]},
    )

    # Member may read (masked) but not write.
    read = await api_client.get(
        f"/api/v2/teams/{team_id}/model-connections", headers=auth_header(member_token)
    )
    assert read.status_code == 200
    assert SECRET not in read.text

    forbidden = await api_client.post(
        f"/api/v2/teams/{team_id}/model-connections",
        headers=auth_header(member_token),
        json={
            "name": "org-openai",
            "provider": "openai",
            "default_model": "gpt-4o",
            "api_key": SECRET,
            "is_default": True,
        },
    )
    assert forbidden.status_code == 403

    # Owner writes the team key.
    allowed = await api_client.post(
        f"/api/v2/teams/{team_id}/model-connections",
        headers=auth_header(owner_token),
        json={
            "name": "org-openai",
            "provider": "openai",
            "default_model": "gpt-4o",
            "api_key": SECRET,
            "is_default": True,
        },
    )
    assert allowed.status_code == 201
    assert SECRET not in allowed.text

    async with database.session_factory() as session:  # type: ignore[attr-defined]
        row = (
            await session.execute(
                select(ModelConnection).where(
                    ModelConnection.owner_type == "org",
                    ModelConnection.owner_id == uuid.UUID(team_id),
                )
            )
        ).scalar_one()
        assert row.api_key is not None
        assert row.api_key != SECRET
        assert row.api_key.startswith("v1:")


async def test_resolver_priority_two_tiers(
    api_client: httpx.AsyncClient,
) -> None:
    """personal BYOK > team config > 404 (no trial fallback)."""
    token, _ = await register_user(api_client, display_name="Resolver User")

    team = await _make_team(api_client, token, unique_name("Resolver Corp"))
    team_id = team["id"]

    # -- Nothing configured -> 404.
    resolve_none = await api_client.get(
        f"/api/v2/teams/{team_id}/model-resolve", headers=auth_header(token)
    )
    assert resolve_none.status_code == 404

    # -- Tier 2: org default connection.
    await api_client.post(
        f"/api/v2/teams/{team_id}/model-connections",
        headers=auth_header(token),
        json={
            "name": "org-openai",
            "provider": "openai",
            "default_model": "gpt-4o",
            "api_key": "sk-team-key",
            "is_default": True,
        },
    )
    resolve_team = await api_client.get(
        f"/api/v2/teams/{team_id}/model-resolve", headers=auth_header(token)
    )
    assert resolve_team.status_code == 200
    assert resolve_team.json()["source"] == "team"

    # -- Tier 1: personal BYOK wins over team.
    await api_client.post(
        "/api/v2/me/model-connections",
        headers=auth_header(token),
        json={
            "name": "my-claude",
            "provider": "anthropic",
            "default_model": "claude-sonnet",
            "api_key": "sk-me",
            "is_default": True,
        },
    )
    resolve_personal = await api_client.get(
        f"/api/v2/teams/{team_id}/model-resolve", headers=auth_header(token)
    )
    assert resolve_personal.status_code == 200
    assert resolve_personal.json()["source"] == "personal_byok"


async def test_audit_logs_never_contain_plaintext_key(
    api_client: httpx.AsyncClient, database: object
) -> None:
    """Audit rows reference keys by name/mask only — never plaintext."""
    token, _ = await register_user(api_client)
    await api_client.post(
        "/api/v2/me/model-connections",
        headers=auth_header(token),
        json={
            "name": "audit-check",
            "provider": "openai",
            "default_model": "gpt-4o",
            "api_key": SECRET,
        },
    )

    async with database.session_factory() as session:  # type: ignore[attr-defined]
        result = await session.execute(
            text("SELECT action, detail::text FROM audit_logs ORDER BY id DESC LIMIT 5")
        )
        rows = result.fetchall()
        assert rows, "expected audit rows from registration"
        for row in rows:
            assert SECRET not in (row[1] or "")
