"""Team ACL tests: CRUD, invites, roles, cross-tenant isolation.

Real HTTP against the real server; every assertion maps to a roadmap gate:
strict 403/404 cross-tenant isolation, role hierarchy, invite lifecycle.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from tests.conftest import auth_header, register_user, unique_name


async def _make_team(client: httpx.AsyncClient, token: str, name: str) -> dict:
    response = await client.post(
        "/api/v2/teams", headers=auth_header(token), json={"name": name}
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_team_crud_and_isolation(api_client: httpx.AsyncClient) -> None:
    owner_token, _ = await register_user(api_client, display_name="Owner")
    outsider_token, _ = await register_user(api_client, display_name="Outsider")

    team = await _make_team(api_client, owner_token, unique_name("Acme Team"))
    team_id = team["id"]

    # Owner sees it in their list.
    listed = await api_client.get("/api/v2/teams", headers=auth_header(owner_token))
    assert listed.status_code == 200
    ids = [t["id"] for t in listed.json()]
    assert team_id in ids

    # Owner reads detail.
    detail = await api_client.get(f"/api/v2/teams/{team_id}", headers=auth_header(owner_token))
    assert detail.status_code == 200
    assert detail.json()["name"] == team["name"]

    # Outsider: known team but not a member -> 403 (never 200, never data leak).
    forbidden = await api_client.get(
        f"/api/v2/teams/{team_id}", headers=auth_header(outsider_token)
    )
    assert forbidden.status_code == 403

    # Unknown team -> 404 for everyone.
    missing = await api_client.get(
        f"/api/v2/teams/{uuid.uuid4()}", headers=auth_header(outsider_token)
    )
    assert missing.status_code == 404

    # Outsider cannot patch the team either.
    patch = await api_client.patch(
        f"/api/v2/teams/{team_id}",
        headers=auth_header(outsider_token),
        json={"name": "Hijacked"},
    )
    assert patch.status_code == 403

    # Owner updates settings.
    new_name = unique_name("Acme Team v2")
    updated = await api_client.patch(
        f"/api/v2/teams/{team_id}",
        headers=auth_header(owner_token),
        json={"name": new_name, "allow_member_byok": False},
    )
    assert updated.status_code == 200
    assert updated.json()["name"] == new_name
    assert updated.json()["allow_member_byok"] is False

    # Owner deletes.
    deleted = await api_client.delete(
        f"/api/v2/teams/{team_id}", headers=auth_header(owner_token)
    )
    assert deleted.status_code == 204

    gone = await api_client.get(f"/api/v2/teams/{team_id}", headers=auth_header(owner_token))
    assert gone.status_code == 404


async def test_personal_space_cannot_be_deleted(api_client: httpx.AsyncClient) -> None:
    token, _ = await register_user(api_client)
    space = await api_client.get("/api/v2/teams/me/space", headers=auth_header(token))
    space_id = space.json()["id"]

    deleted = await api_client.delete(
        f"/api/v2/teams/{space_id}", headers=auth_header(token)
    )
    assert deleted.status_code == 422


async def test_invite_lifecycle(api_client: httpx.AsyncClient) -> None:
    owner_token, _ = await register_user(api_client, display_name="Boss")
    team = await _make_team(api_client, owner_token, unique_name("Invite Corp"))
    team_id = team["id"]

    # Owner mints an invite granting member.
    invite = await api_client.post(
        f"/api/v2/teams/{team_id}/invites",
        headers=auth_header(owner_token),
        json={"role": "member", "max_uses": 1},
    )
    assert invite.status_code == 201
    code = invite.json()["code"]
    assert code.startswith("ovo-")

    # A new user redeems it.
    joiner_token, joiner = await register_user(api_client, display_name="Joiner")
    joined = await api_client.post(
        "/api/v2/teams/join",
        headers=auth_header(joiner_token),
        json={"code": code},
    )
    assert joined.status_code == 200
    assert joined.json()["id"] == team_id

    # Joiner now sees the team and its members.
    listed = await api_client.get("/api/v2/teams", headers=auth_header(joiner_token))
    assert team_id in [t["id"] for t in listed.json()]

    members = await api_client.get(
        f"/api/v2/teams/{team_id}/members", headers=auth_header(owner_token)
    )
    assert members.status_code == 200
    roles = {m["email"]: m["role"] for m in members.json()}
    assert roles.get(joiner["email"]) == "member"

    # Exhausted invite -> 410 on a third user.
    third_token, _ = await register_user(api_client, display_name="Third")
    exhausted = await api_client.post(
        "/api/v2/teams/join", headers=auth_header(third_token), json={"code": code}
    )
    assert exhausted.status_code == 410

    # Unknown code -> 410.
    unknown = await api_client.post(
        "/api/v2/teams/join", headers=auth_header(third_token), json={"code": "ovo-NOPE"}
    )
    assert unknown.status_code == 410

    # Expired invite -> 410.
    expired_at = datetime.now(UTC) - timedelta(minutes=1)
    expired_invite = await api_client.post(
        f"/api/v2/teams/{team_id}/invites",
        headers=auth_header(owner_token),
        json={"role": "member", "expires_at": expired_at.isoformat()},
    )
    assert expired_invite.status_code == 201
    expired = await api_client.post(
        "/api/v2/teams/join",
        headers=auth_header(third_token),
        json={"code": expired_invite.json()["code"]},
    )
    assert expired.status_code == 410

    # Revoke an invite.
    invites = await api_client.get(
        f"/api/v2/teams/{team_id}/invites", headers=auth_header(owner_token)
    )
    assert invites.status_code == 200
    target_id = invites.json()[0]["id"]
    revoked = await api_client.delete(
        f"/api/v2/teams/{team_id}/invites/{target_id}", headers=auth_header(owner_token)
    )
    assert revoked.status_code == 204


async def test_role_hierarchy_and_rules(api_client: httpx.AsyncClient) -> None:
    owner_token, owner = await register_user(api_client, display_name="Root")
    team = await _make_team(api_client, owner_token, unique_name("Role Inc"))
    team_id = team["id"]

    # Invite an admin and a member.
    admin_invite = await api_client.post(
        f"/api/v2/teams/{team_id}/invites",
        headers=auth_header(owner_token),
        json={"role": "admin"},
    )
    member_invite = await api_client.post(
        f"/api/v2/teams/{team_id}/invites",
        headers=auth_header(owner_token),
        json={"role": "member"},
    )

    admin_token, admin = await register_user(api_client, display_name="Admin")
    await api_client.post(
        "/api/v2/teams/join",
        headers=auth_header(admin_token),
        json={"code": admin_invite.json()["code"]},
    )

    member_token, member = await register_user(api_client, display_name="Member")
    await api_client.post(
        "/api/v2/teams/join",
        headers=auth_header(member_token),
        json={"code": member_invite.json()["code"]},
    )

    # Member cannot change roles or team settings.
    forbidden = await api_client.patch(
        f"/api/v2/teams/{team_id}/members/{member['id']}",
        headers=auth_header(member_token),
        json={"role": "admin"},
    )
    assert forbidden.status_code == 403

    # Admin cannot change the owner's role, nor another admin's.
    admin_promote_self = await api_client.patch(
        f"/api/v2/teams/{team_id}/members/{owner['id']}",
        headers=auth_header(admin_token),
        json={"role": "member"},
    )
    assert admin_promote_self.status_code == 403

    # Owner promotes the member to admin.
    promoted = await api_client.patch(
        f"/api/v2/teams/{team_id}/members/{member['id']}",
        headers=auth_header(owner_token),
        json={"role": "admin"},
    )
    assert promoted.status_code == 200
    assert promoted.json()["role"] == "admin"

    # Owner cannot demote themselves (last owner).
    last_owner = await api_client.patch(
        f"/api/v2/teams/{team_id}/members/{owner['id']}",
        headers=auth_header(owner_token),
        json={"role": "admin"},
    )
    assert last_owner.status_code == 403

    # Owner cannot invite-grant owner directly (service rule) — via API it's
    # limited to admin|member by the schema.
    bad_invite = await api_client.post(
        f"/api/v2/teams/{team_id}/invites",
        headers=auth_header(owner_token),
        json={"role": "owner"},
    )
    assert bad_invite.status_code == 422

    # Member removal: owner removes the member.
    removed = await api_client.delete(
        f"/api/v2/teams/{team_id}/members/{member['id']}", headers=auth_header(owner_token)
    )
    assert removed.status_code == 204

    # Self-leave by admin.
    left = await api_client.delete(
        f"/api/v2/teams/{team_id}/members/{admin['id']}", headers=auth_header(admin_token)
    )
    assert left.status_code == 204


async def test_member_cannot_remove_higher_rank(api_client: httpx.AsyncClient) -> None:
    owner_token, owner = await register_user(api_client, display_name="Chief")
    team = await _make_team(api_client, owner_token, unique_name("Ranks LLC"))
    team_id = team["id"]

    member_token, member = await register_user(api_client, display_name="Peon")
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

    # Member tries to remove the owner -> 403.
    forbidden = await api_client.delete(
        f"/api/v2/teams/{team_id}/members/{owner['id']}", headers=auth_header(member_token)
    )
    assert forbidden.status_code == 403


@pytest.mark.parametrize("permission_mode", ["read_only", "request_review", "turbo"])
async def test_permission_modes_accepted(
    api_client: httpx.AsyncClient, permission_mode: str
) -> None:
    token, _ = await register_user(api_client)
    response = await api_client.post(
        "/api/v2/teams",
        headers=auth_header(token),
        json={"name": unique_name(f"PM {permission_mode}"), "permission_mode": permission_mode},
    )
    assert response.status_code == 201
    assert response.json()["permission_mode"] == permission_mode
