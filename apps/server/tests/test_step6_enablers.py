"""Step 6 backend enabler tests against the real server + real PostgreSQL.

Covers: the self-service audit API (``/me/audit`` + ``/teams/{id}/audit`` with
tenant isolation and ``action_prefix`` filtering), the built-in skills read API
(all six skills with descriptions and content), the ``/install.sh`` +
``/install.ps1`` pairing installers (``Cache-Control: no-store`` and forwarded
host safety), and JSON-body support for channel connection PATCH.
"""

from __future__ import annotations

import uuid

import httpx

from ovo_server.api.install import _resolve_origin, _sanitize_host
from tests.conftest import auth_header, register_user, unique_name

EXPECTED_SKILLS = {
    "connect-channel",
    "connect-mcp",
    "create-skill",
    "manage-cron",
    "manage-heartbeat",
    "pair-client",
}


# -- audit API ----------------------------------------------------------------------


async def test_me_audit_lists_own_actions_with_prefix_filter(
    api_client: httpx.AsyncClient,
) -> None:
    token, user = await register_user(api_client, display_name="Audit Self")
    login = await api_client.post(
        "/api/v2/auth/login",
        json={"email": user["email"], "password": "TestPass123!"},
    )
    assert login.status_code == 200

    response = await api_client.get("/api/v2/me/audit", headers=auth_header(token))
    assert response.status_code == 200
    rows = response.json()
    assert rows, "expected audit rows for a registered user"
    actions = [row["action"] for row in rows]
    assert "auth.register" in actions
    assert "auth.login" in actions
    for row in rows:
        assert row["user_id"] == user["id"]
        assert row["action"]
        assert row["resource"]
        assert "id" in row and "created_at" in row

    # action_prefix narrows the trail.
    filtered = await api_client.get(
        "/api/v2/me/audit", headers=auth_header(token), params={"action_prefix": "auth.login"}
    )
    assert filtered.status_code == 200
    filtered_rows = filtered.json()
    assert filtered_rows
    for row in filtered_rows:
        assert row["action"] == "auth.login"

    # limit is enforced.
    limited = await api_client.get(
        "/api/v2/me/audit", headers=auth_header(token), params={"limit": 1}
    )
    assert limited.status_code == 200
    assert len(limited.json()) == 1

    # out-of-range limit -> 422.
    bad = await api_client.get(
        "/api/v2/me/audit", headers=auth_header(token), params={"limit": 0}
    )
    assert bad.status_code == 422


async def test_me_audit_tenant_isolation(api_client: httpx.AsyncClient) -> None:
    token_a, user_a = await register_user(api_client, display_name="Audit A")
    token_b, _ = await register_user(api_client, display_name="Audit B")

    audit_a = await api_client.get("/api/v2/me/audit", headers=auth_header(token_a))
    audit_b = await api_client.get("/api/v2/me/audit", headers=auth_header(token_b))
    assert audit_a.status_code == 200
    assert audit_b.status_code == 200
    ids_a = {row["id"] for row in audit_a.json()}
    ids_b = {row["id"] for row in audit_b.json()}
    assert ids_a and ids_b
    assert ids_a.isdisjoint(ids_b)
    for row in audit_a.json():
        assert row["user_id"] == user_a["id"]


async def test_team_audit_is_member_scoped(api_client: httpx.AsyncClient) -> None:
    owner_token, _ = await register_user(api_client, display_name="Team Audit Owner")
    team = await api_client.post(
        "/api/v2/teams",
        headers=auth_header(owner_token),
        json={"name": unique_name("Audit Team")},
    )
    assert team.status_code == 201, team.text
    team_id = team.json()["id"]

    # The team's own trail (teams.create was recorded).
    audit = await api_client.get(f"/api/v2/teams/{team_id}/audit", headers=auth_header(owner_token))
    assert audit.status_code == 200
    own_rows = audit.json()
    assert any(row["action"] == "teams.create" for row in own_rows)
    for row in own_rows:
        assert row["team_id"] == team_id

    # Prefix filtering works on the team trail too.
    filtered = await api_client.get(
        f"/api/v2/teams/{team_id}/audit",
        headers=auth_header(owner_token),
        params={"action_prefix": "teams.create"},
    )
    assert filtered.status_code == 200
    assert all(row["action"] == "teams.create" for row in filtered.json())

    # Non-member -> 403 (tenant isolation).
    outsider_token, _ = await register_user(api_client, display_name="Team Audit Outsider")
    forbidden = await api_client.get(
        f"/api/v2/teams/{team_id}/audit", headers=auth_header(outsider_token)
    )
    assert forbidden.status_code == 403

    # Another team's rows never leak into this team's trail.
    other_team = await api_client.post(
        "/api/v2/teams",
        headers=auth_header(outsider_token),
        json={"name": unique_name("Other Audit Team")},
    )
    assert other_team.status_code == 201
    other_audit = await api_client.get(
        f"/api/v2/teams/{other_team.json()['id']}/audit", headers=auth_header(outsider_token)
    )
    assert other_audit.status_code == 200
    assert {row["id"] for row in other_audit.json()}.isdisjoint({row["id"] for row in own_rows})


# -- built-in skills API ----------------------------------------------------------------


async def test_builtin_skills_api(api_client: httpx.AsyncClient) -> None:
    token, _ = await register_user(api_client, display_name="Skills Reader")

    response = await api_client.get("/api/v2/skills", headers=auth_header(token))
    assert response.status_code == 200
    skills = response.json()
    assert {skill["name"] for skill in skills} == EXPECTED_SKILLS

    for skill in skills:
        assert skill["read_only"] is True
        assert skill["path"].endswith("SKILL.md")
        assert skill["description"], f"{skill['name']} has no description"
        assert skill["content"], f"{skill['name']} has no content"
        assert "---" in skill["content"]  # raw SKILL.md frontmatter is served verbatim

    # Authentication required.
    anon = await api_client.get("/api/v2/skills")
    assert anon.status_code == 401


# -- pairing installer scripts -------------------------------------------------------------


async def test_install_scripts_served_with_no_store(api_client: httpx.AsyncClient) -> None:
    sh = await api_client.get("/install.sh")
    assert sh.status_code == 200
    assert sh.headers["cache-control"] == "no-store"
    assert sh.headers["content-type"].startswith("text/x-shellscript")
    assert "#!/usr/bin/env bash" in sh.text
    assert "--code" in sh.text
    assert "@openoctopus/agent-cli" in sh.text
    assert "node" in sh.text.lower()

    ps1 = await api_client.get("/install.ps1")
    assert ps1.status_code == 200
    assert ps1.headers["cache-control"] == "no-store"
    assert ps1.headers["content-type"].startswith("text/plain")
    assert "-Code" in ps1.text
    assert "@openoctopus/agent-cli" in ps1.text


async def test_install_origin_respects_forwarded_headers_safely(
    api_client: httpx.AsyncClient,
) -> None:
    # Valid forwarded headers win.
    sh = await api_client.get(
        "/install.sh",
        headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "ovo.example.com"},
    )
    assert sh.status_code == 200
    assert "https://ovo.example.com" in sh.text

    # Invalid scheme -> falls back to the configured public_base_url.
    bad_proto = await api_client.get(
        "/install.sh",
        headers={"X-Forwarded-Proto": "javascript", "X-Forwarded-Host": "ovo.example.com"},
    )
    assert "javascript://ovo.example.com" not in bad_proto.text

    # Shell-metacharacter host -> rejected, falls back (no injection).
    evil = await api_client.get(
        "/install.sh",
        headers={"X-Forwarded-Host": "ovo.example.com; rm -rf /", "X-Forwarded-Proto": "https"},
    )
    assert "rm -rf" not in evil.text

    # Host with CR/LF injection is rejected by the sanitizer itself.
    assert _sanitize_host("ovo.example\r\nX-Injected: yes") is None
    assert _sanitize_host("ovo.example.com") == "ovo.example.com"
    assert _sanitize_host("ovo.example.com:8443") == "ovo.example.com:8443"
    assert _sanitize_host("`whoami`") is None
    assert _sanitize_host("a$(b)c") is None


def test_resolve_origin_falls_back_to_base_url_without_app_state() -> None:
    from starlette.requests import Request

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/install.sh",
        "headers": [
            (b"x-forwarded-proto", b"https"),
            (b"x-forwarded-host", b"ovo.example\r\nX-Injected: yes"),
        ],
        "scheme": "http",
        "server": ("testserver", 80),
    }
    origin = _resolve_origin(Request(scope))
    assert "\r" not in origin and "\n" not in origin
    assert origin == "http://testserver"

    # Valid forwarded host still wins over base_url when headers are clean.
    scope["headers"] = [
        (b"x-forwarded-proto", b"https"),
        (b"x-forwarded-host", b"ovo.example.com"),
    ]
    assert _resolve_origin(Request(scope)) == "https://ovo.example.com"


# -- channel connection PATCH: JSON body + legacy query params -----------------------------


async def test_channel_connection_patch_accepts_json_body_and_query_params(
    api_client: httpx.AsyncClient,
) -> None:
    token, _ = await register_user(api_client, display_name="Channel Patcher")
    team = await api_client.post(
        "/api/v2/teams",
        headers=auth_header(token),
        json={"name": unique_name("Patch Team")},
    )
    assert team.status_code == 201
    team_id = team.json()["id"]

    created = await api_client.post(
        f"/api/v2/teams/{team_id}/channels/connections",
        headers=auth_header(token),
        json={
            "kind": "telegram",
            "name": "patch-test",
            "credentials": {"bot_token": "secret"},
            "group_policy": "mention",
        },
    )
    assert created.status_code == 201, created.text
    connection_id = created.json()["id"]

    # JSON body (new REST clients).
    patched = await api_client.patch(
        f"/api/v2/teams/{team_id}/channels/connections/{connection_id}",
        headers=auth_header(token),
        json={"enabled": False, "group_policy": "all"},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["enabled"] is False
    assert patched.json()["group_policy"] == "all"

    # Legacy query parameters still work (old callers unchanged).
    patched_query = await api_client.patch(
        f"/api/v2/teams/{team_id}/channels/connections/{connection_id}"
        f"?enabled=true&group_policy=mention",
        headers=auth_header(token),
    )
    assert patched_query.status_code == 200, patched_query.text
    assert patched_query.json()["enabled"] is True
    assert patched_query.json()["group_policy"] == "mention"

    # Unknown provider identity remains 404 for a missing connection.
    missing = await api_client.patch(
        f"/api/v2/teams/{team_id}/channels/connections/{uuid.uuid4()}",
        headers=auth_header(token),
        json={"enabled": True},
    )
    assert missing.status_code == 404
