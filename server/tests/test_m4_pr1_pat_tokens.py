"""M4-PR1: Personal Access Tokens (PAT) scope auth and self-management audit API."""

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text


@pytest_asyncio.fixture
async def bare_client(test_app):
    """A client without any cookie jar so Bearer PATs are the only credential."""
    transport = ASGITransport(app=test_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


async def test_create_token_returns_raw_token_once_and_masks_list(async_client, register_user_fn):
    await register_user_fn(email="pat@test.com")
    response = await async_client.post(
        "/api/tokens",
        json={"name": "My CLI", "scopes": ["read", "chat"]},
    )
    assert response.status_code == 201
    body = response.json()
    raw = body["raw_token"]
    assert raw.startswith("ovo_pat_")
    assert body["token_prefix"] == raw[:12]
    assert body["status"] == "active"
    assert body["scopes"] == ["read", "chat"]
    assert body["name"] == "My CLI"

    listed = await async_client.get("/api/tokens")
    assert listed.status_code == 200
    items = listed.json()["items"]
    assert len(items) == 1
    item = items[0]
    assert item["id"] == body["id"]
    assert item["token_prefix"] == raw[:12]
    assert item["scopes"] == ["read", "chat"]
    assert item["status"] == "active"
    assert "raw_token" not in item
    assert "token_hash" not in item


async def test_create_token_deduplicates_scopes_and_trims_name(async_client, register_user_fn):
    await register_user_fn(email="dedupe@test.com")
    response = await async_client.post(
        "/api/tokens",
        json={"name": "  Trimmed  ", "scopes": ["read", "read", "chat"]},
    )
    assert response.status_code == 201
    assert response.json()["scopes"] == ["read", "chat"]
    assert response.json()["name"] == "Trimmed"


async def test_admin_scope_requires_admin_account(
    async_client, register_user_fn, register_admin_fn
):
    await register_user_fn(email="plain-pat@test.com")
    denied = await async_client.post(
        "/api/tokens", json={"name": "Admin attempt", "scopes": ["admin"]}
    )
    assert denied.status_code == 403
    assert denied.json()["code"] == "auth_forbidden"

    await register_admin_fn(email="boss-pat@test.com")
    granted = await async_client.post("/api/tokens", json={"name": "Admin ok", "scopes": ["admin"]})
    assert granted.status_code == 201
    assert granted.json()["scopes"] == ["admin"]


async def test_token_request_validation(async_client, register_user_fn):
    await register_user_fn(email="validate-pat@test.com")
    blank_name = await async_client.post("/api/tokens", json={"name": "   ", "scopes": ["read"]})
    assert blank_name.status_code == 400

    bad_scope = await async_client.post("/api/tokens", json={"name": "X", "scopes": ["nope"]})
    assert bad_scope.status_code == 400

    zero_expiry = await async_client.post(
        "/api/tokens",
        json={"name": "X", "scopes": ["read"], "expires_in_days": 0},
    )
    assert zero_expiry.status_code == 400

    unknown_field = await async_client.post(
        "/api/tokens", json={"name": "X", "scopes": ["read"], "bogus": 1}
    )
    assert unknown_field.status_code == 400


async def test_pat_authenticates_and_enforces_scopes(async_client, bare_client, register_user_fn):
    registered = await register_user_fn(email="scope-pat@test.com")
    created = await async_client.post("/api/tokens", json={"name": "Reader", "scopes": ["read"]})
    headers = {"Authorization": f"Bearer {created.json()['raw_token']}"}

    me = await bare_client.get("/api/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["email"] == "scope-pat@test.com"
    assert me.json()["id"] == registered["user"]["id"]

    denied = await bare_client.get("/api/tokens", headers=headers)
    assert denied.status_code == 403
    assert denied.json()["code"] == "auth_forbidden"

    manager = await async_client.post(
        "/api/tokens", json={"name": "Manager", "scopes": ["manage_personal"]}
    )
    allowed = await bare_client.get(
        "/api/tokens",
        headers={"Authorization": f"Bearer {manager.json()['raw_token']}"},
    )
    assert allowed.status_code == 200


async def test_jwt_bearer_still_works(bare_client, register_user_fn):
    registered = await register_user_fn(email="jwt-bearer@test.com")
    me = await bare_client.get("/api/me", headers={"Authorization": f"Bearer {registered['jwt']}"})
    assert me.status_code == 200
    assert me.json()["email"] == "jwt-bearer@test.com"


async def test_pat_lifecycle_revoke_and_expiry(
    async_client, bare_client, pg_engine, register_user_fn
):
    await register_user_fn(email="lifecycle-pat@test.com")
    created = await async_client.post("/api/tokens", json={"name": "Live", "scopes": ["read"]})
    raw = created.json()["raw_token"]
    token_id = created.json()["id"]

    bogus = await bare_client.get(
        "/api/me", headers={"Authorization": "Bearer ovo_pat_definitely_unknown"}
    )
    assert bogus.status_code == 401

    revoked = await async_client.delete(f"/api/tokens/{token_id}")
    assert revoked.status_code == 204
    after_revoke = await bare_client.get("/api/me", headers={"Authorization": f"Bearer {raw}"})
    assert after_revoke.status_code == 401

    expiring = await async_client.post(
        "/api/tokens", json={"name": "Soon", "scopes": ["read"], "expires_in_days": 30}
    )
    assert expiring.status_code == 201
    async with pg_engine.begin() as conn:
        await conn.execute(text("UPDATE user_api_tokens SET expires_at = NOW() - INTERVAL '1 day'"))
    expired = await bare_client.get(
        "/api/me", headers={"Authorization": f"Bearer {expiring.json()['raw_token']}"}
    )
    assert expired.status_code == 401

    listed = await async_client.get("/api/tokens")
    statuses = {item["name"]: item["status"] for item in listed.json()["items"]}
    assert statuses == {"Live": "revoked", "Soon": "expired"}


async def test_revoke_cross_user_token_returns_404(async_client, register_user_fn):
    await register_user_fn(email="owner-pat@test.com")
    created = await async_client.post("/api/tokens", json={"name": "Owned", "scopes": ["read"]})
    token_id = created.json()["id"]

    own = await async_client.delete(f"/api/tokens/{token_id}")
    assert own.status_code == 204

    await register_user_fn(email="stranger-pat@test.com")
    foreign = await async_client.delete(f"/api/tokens/{token_id}")
    assert foreign.status_code == 404


async def test_admin_pat_requires_admin_scope(async_client, bare_client, register_admin_fn):
    await register_admin_fn(email="root-pat@test.com")
    read_only = await async_client.post(
        "/api/tokens", json={"name": "Root read-only", "scopes": ["read"]}
    )
    denied = await bare_client.get(
        "/api/admin/config",
        headers={"Authorization": f"Bearer {read_only.json()['raw_token']}"},
    )
    assert denied.status_code == 403
    assert denied.json()["code"] == "auth_forbidden"

    full = await async_client.post("/api/tokens", json={"name": "Root admin", "scopes": ["admin"]})
    allowed = await bare_client.get(
        "/api/admin/config",
        headers={"Authorization": f"Bearer {full.json()['raw_token']}"},
    )
    assert allowed.status_code == 200


async def test_pat_last_used_at_recorded_with_throttle(async_client, bare_client, register_user_fn):
    await register_user_fn(email="usage-pat@test.com")
    created = await async_client.post("/api/tokens", json={"name": "Used", "scopes": ["read"]})
    headers = {"Authorization": f"Bearer {created.json()['raw_token']}"}

    before = await async_client.get("/api/tokens")
    assert before.json()["items"][0]["last_used_at"] is None

    first_use = await bare_client.get("/api/me", headers=headers)
    assert first_use.status_code == 200
    after = await async_client.get("/api/tokens")
    assert after.json()["items"][0]["last_used_at"] is not None


async def test_database_stores_hash_only(async_client, pg_engine, register_user_fn):
    await register_user_fn(email="hash-pat@test.com")
    created = await async_client.post("/api/tokens", json={"name": "Hashed", "scopes": ["read"]})
    raw = created.json()["raw_token"]
    async with pg_engine.connect() as conn:
        row = (
            await conn.execute(text("SELECT token_hash, token_prefix FROM user_api_tokens"))
        ).one()
    assert raw not in row.token_hash
    assert row.token_prefix == raw[:12]
    assert len(row.token_hash) == 64


async def test_audit_self_list_pagination_and_scope(
    async_client, bare_client, pg_engine, register_user_fn
):
    await register_user_fn(email="audit-owner@test.com")
    empty = await async_client.get("/api/audit/self")
    assert empty.status_code == 200
    assert empty.json() == {"items": [], "next_offset": None}

    async with pg_engine.begin() as conn:
        user_id = (
            await conn.execute(text("SELECT id FROM users WHERE email = 'audit-owner@test.com'"))
        ).scalar_one()
        await conn.execute(
            text(
                "INSERT INTO agent_self_audit_logs "
                "(user_id, actor_kind, action, target_type, target_id, summary, status) "
                "VALUES (:uid, 'agent', 'soul.update', 'soul', NULL, 'Updated SOUL persona', 'ok')"
            ),
            {"uid": user_id},
        )
        await conn.execute(
            text(
                "INSERT INTO agent_self_audit_logs "
                "(user_id, actor_kind, action, target_type, target_id, summary, status) "
                "VALUES (:uid, 'cli', 'skill.delete', 'skill', 'demo', 'Deleted skill demo', 'denied')"
            ),
            {"uid": user_id},
        )

    listed = await async_client.get("/api/audit/self")
    body = listed.json()
    assert len(body["items"]) == 2
    assert {item["action"] for item in body["items"]} == {"soul.update", "skill.delete"}
    assert all(item["user_id"] for item in body["items"])
    assert all(item["status"] in ("ok", "denied") for item in body["items"])

    page = await async_client.get("/api/audit/self?limit=1")
    assert len(page.json()["items"]) == 1
    assert page.json()["next_offset"] == 1

    reader = await async_client.post(
        "/api/tokens", json={"name": "Audit reader", "scopes": ["read"]}
    )
    reader_access = await bare_client.get(
        "/api/audit/self",
        headers={"Authorization": f"Bearer {reader.json()['raw_token']}"},
    )
    assert reader_access.status_code == 200

    manager = await async_client.post(
        "/api/tokens", json={"name": "Audit manager", "scopes": ["manage_personal"]}
    )
    manager_denied = await bare_client.get(
        "/api/audit/self",
        headers={"Authorization": f"Bearer {manager.json()['raw_token']}"},
    )
    assert manager_denied.status_code == 403


async def test_audit_all_users_requires_admin(
    async_client, bare_client, pg_engine, register_user_fn, register_admin_fn
):
    registered = await register_user_fn(email="audit-plain@test.com")
    headers = {"Authorization": f"Bearer {registered['jwt']}"}
    denied = await bare_client.get("/api/audit/self?all_users=true", headers=headers)
    assert denied.status_code == 403
    assert denied.json()["code"] == "auth_forbidden"

    await register_admin_fn(email="audit-admin@test.com")
    async with pg_engine.begin() as conn:
        plain_id = (
            await conn.execute(text("SELECT id FROM users WHERE email = 'audit-plain@test.com'"))
        ).scalar_one()
        admin_id = (
            await conn.execute(text("SELECT id FROM users WHERE email = 'audit-admin@test.com'"))
        ).scalar_one()
        await conn.execute(
            text(
                "INSERT INTO agent_self_audit_logs "
                "(user_id, actor_kind, action, target_type, target_id, summary, status) "
                "VALUES (:uid, 'agent', 'soul.update', 'soul', NULL, 'Updated SOUL persona', 'ok')"
            ),
            {"uid": plain_id},
        )
        await conn.execute(
            text(
                "INSERT INTO agent_self_audit_logs "
                "(user_id, actor_kind, action, target_type, target_id, summary, status) "
                "VALUES (:uid, 'cli', 'plugin.enable', 'plugin', 'exa', 'Enabled plugin exa', 'ok')"
            ),
            {"uid": admin_id},
        )

    all_users = await async_client.get("/api/audit/self?all_users=true")
    assert all_users.status_code == 200
    body = all_users.json()
    assert len(body["items"]) == 2
    assert {item["actor_kind"] for item in body["items"]} == {"agent", "cli"}

    scoped = await async_client.get("/api/audit/self")
    assert scoped.status_code == 200
    scoped_items = scoped.json()["items"]
    assert len(scoped_items) == 1
    assert scoped_items[0]["user_id"] == str(admin_id)
