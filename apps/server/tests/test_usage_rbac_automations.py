"""Tests for usage overview/heatmap, peer org usage, OrgGroup Option A ACLs,
and personal-only automations with per-job models."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.security import encrypt_secret
from ovo_server.models import (
    CloudWorkspace,
    Device,
    LlmUsageLedger,
    ModelConnection,
    TeamMember,
    TeamRole,
)
from ovo_server.services.model_resolver import resolve_model_config
from tests.conftest import auth_header, register_user, unique_name


async def _create_org(client: httpx.AsyncClient, token: str, name: str) -> str:
    r = await client.post(
        "/api/v2/teams", headers=auth_header(token), json={"name": unique_name(name)}
    )
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


async def _personal_id(client: httpx.AsyncClient, token: str) -> str:
    r = await client.get("/api/v2/teams/me/space", headers=auth_header(token))
    assert r.status_code == 200, r.text
    return str(r.json()["id"])


@pytest.mark.asyncio
async def test_usage_overview_heatmap_and_peer_org_visibility(
    api_client: httpx.AsyncClient,
    database: Database,
) -> None:
    owner_tok, owner_json = await register_user(api_client, display_name="Org Owner")
    member_tok, member_json = await register_user(api_client, display_name="Org Member")
    owner_uid = uuid.UUID(str(owner_json["id"]))
    member_uid = uuid.UUID(str(member_json["id"]))
    org_id = uuid.UUID(await _create_org(api_client, owner_tok, "HeatOrg"))

    async with database.session() as db:
        db.add(TeamMember(team_id=org_id, user_id=member_uid, role=TeamRole.MEMBER))
        now = datetime.now(UTC)
        # Owner personal BYOK usage (MUST NOT appear in org peer views!).
        db.add(
            LlmUsageLedger(
                billed_to=f"user:{owner_uid}",
                billed_org_id=None,
                invoker_user_id=owner_uid,
                provider="openai",
                model_name="secret-personal-model",
                input_tokens=9000,
                output_tokens=1000,
                total_tokens=10000,
                estimated_cost_usd=Decimal("1.50"),
                created_at=now - timedelta(days=1),
            )
        )
        # Owner org-billed usage (visible to peers).
        db.add(
            LlmUsageLedger(
                billed_to=f"org:{org_id}",
                billed_org_id=org_id,
                invoker_user_id=owner_uid,
                provider="openai",
                model_name="org-gpt-4o",
                input_tokens=300,
                output_tokens=200,
                total_tokens=500,
                estimated_cost_usd=Decimal("0.05"),
                created_at=now - timedelta(days=2),
            )
        )
        # Member org-billed usage older than 7d (shows in 30d/all, excluded in 7d).
        db.add(
            LlmUsageLedger(
                billed_to=f"org:{org_id}",
                billed_org_id=org_id,
                invoker_user_id=member_uid,
                provider="anthropic",
                model_name="org-claude",
                input_tokens=100,
                output_tokens=50,
                total_tokens=150,
                estimated_cost_usd=Decimal("0.01"),
                created_at=now - timedelta(days=12),
            )
        )
        await db.commit()

    # Plain member can list org members and inspect owner's org-billed usage.
    roster_r = await api_client.get(
        f"/api/v2/teams/{org_id}/members", headers=auth_header(member_tok)
    )
    assert roster_r.status_code == 200, roster_r.text
    assert {m["user_id"] for m in roster_r.json()} == {str(owner_uid), str(member_uid)}

    org_usage_r = await api_client.get(
        f"/api/v2/teams/{org_id}/usage", headers=auth_header(member_tok)
    )
    assert org_usage_r.status_code == 200, org_usage_r.text
    assert org_usage_r.json()["total"]["total_tokens"] == 650

    owner_drill = await api_client.get(
        f"/api/v2/teams/{org_id}/usage/overview?range=all&tz_offset_minutes=480&user_id={owner_uid}",
        headers=auth_header(member_tok),
    )
    assert owner_drill.status_code == 200, owner_drill.text
    data = owner_drill.json()
    assert data["total_tokens"] == 500
    assert data["favorite_model"] == "org-gpt-4o"
    assert len(data["heatmap"]) == 182
    assert all(m["model_name"] != "secret-personal-model" for m in data["models"])
    assert data["target_user"]["user_id"] == str(owner_uid)

    # 7d window excludes member's 12d-old call.
    org_7d = (
        await api_client.get(
            f"/api/v2/teams/{org_id}/usage/overview?range=7d&tz_offset_minutes=480",
            headers=auth_header(member_tok),
        )
    ).json()
    assert org_7d["total_tokens"] == 500
    assert len(org_7d["members"]) == 2

    # Owner's own personal overview includes BOTH personal BYOK and org calls.
    me_ov = (
        await api_client.get(
            "/api/v2/me/usage/overview?range=all&tz_offset_minutes=480",
            headers=auth_header(owner_tok),
        )
    ).json()
    assert me_ov["total_tokens"] == 10500
    assert me_ov["favorite_model"] == "secret-personal-model"


@pytest.mark.asyncio
async def test_org_group_option_a_enforces_devices_and_workspaces(
    api_client: httpx.AsyncClient,
    database: Database,
) -> None:
    owner_tok, owner_json = await register_user(api_client, display_name="ACL Owner")
    member_tok, member_json = await register_user(api_client, display_name="ACL Member")
    owner_uid = uuid.UUID(str(owner_json["id"]))
    member_uid = uuid.UUID(str(member_json["id"]))
    org_id = uuid.UUID(await _create_org(api_client, owner_tok, "AclOrg"))

    async with database.session() as db:
        db.add(TeamMember(team_id=org_id, user_id=member_uid, role=TeamRole.MEMBER))
        dev1 = Device(team_id=org_id, user_id=owner_uid, name="dev-allowed", platform="linux")
        dev2 = Device(team_id=org_id, user_id=owner_uid, name="dev-blocked", platform="linux")
        ws1 = CloudWorkspace(
            name="ws-allowed",
            owner_user_id=owner_uid,
            org_id=org_id,
            s3_prefix=f"ws/{uuid.uuid4()}",
        )
        ws2 = CloudWorkspace(
            name="ws-blocked",
            owner_user_id=owner_uid,
            org_id=org_id,
            s3_prefix=f"ws/{uuid.uuid4()}",
        )
        db.add_all([dev1, dev2, ws1, ws2])
        await db.commit()
        dev1_id, dev2_id = str(dev1.id), str(dev2.id)
        ws1_id, ws2_id = str(ws1.id), str(ws2.id)

    grp_r = await api_client.post(
        f"/api/v2/teams/{org_id}/groups",
        headers=auth_header(owner_tok),
        json={
            "name": "Restricted",
            "device_access": "viewer",
            "allowed_device_ids": [dev1_id],
            "workspace_access": "viewer",
            "allowed_workspace_ids": [ws1_id],
        },
    )
    assert grp_r.status_code == 201, grp_r.text
    grp_id = grp_r.json()["id"]
    assign_r = await api_client.put(
        f"/api/v2/teams/{org_id}/groups/{grp_id}/members/{member_uid}",
        headers=auth_header(owner_tok),
    )
    assert assign_r.status_code == 200

    # Member sees ONLY dev1 (as viewer) and ws1 (as viewer).
    mem_devs = (
        await api_client.get(
            f"/api/v2/teams/{org_id}/devices", headers=auth_header(member_tok)
        )
    ).json()
    assert [d["id"] for d in mem_devs] == [dev1_id]
    assert mem_devs[0]["effective_role"] == "viewer"

    mem_ws = (
        await api_client.get("/api/v2/workspaces", headers=auth_header(member_tok))
    ).json()
    org_ws_ids = {w["id"] for w in mem_ws if w["org_id"] == str(org_id)}
    assert org_ws_ids == {ws1_id}
    ws1_row = next(w for w in mem_ws if w["id"] == ws1_id)
    assert ws1_row["effective_role"] == "viewer"

    # Member cannot write to viewer-capped ws1 or read blocked ws2.
    write_denied = await api_client.post(
        f"/api/v2/workspaces/{ws1_id}/files",
        headers=auth_header(member_tok),
        json={"path": "note.md", "content": "nope"},
    )
    assert write_denied.status_code in (403, 404)

    blocked_ws = await api_client.get(
        f"/api/v2/workspaces/{ws2_id}/files",
        headers=auth_header(member_tok),
    )
    assert blocked_ws.status_code in (403, 404)

    # Admin/owner still sees all org devices and workspaces.
    owner_devs = (
        await api_client.get(
            f"/api/v2/teams/{org_id}/devices", headers=auth_header(owner_tok)
        )
    ).json()
    assert {d["id"] for d in owner_devs} == {dev1_id, dev2_id}


@pytest.mark.asyncio
async def test_personal_automations_accept_org_and_personal_models(
    api_client: httpx.AsyncClient,
    database: Database,
    settings: Settings,
) -> None:
    owner_tok, owner_json = await register_user(api_client, display_name="Auto Model User")
    owner_uid = uuid.UUID(str(owner_json["id"]))
    personal_id = await _personal_id(api_client, owner_tok)
    org_id = await _create_org(api_client, owner_tok, "AutoModelOrg")

    async with database.session() as db:
        org_conn = ModelConnection(
            owner_type="org",
            owner_id=uuid.UUID(org_id),
            name="Org-Pool",
            provider="openai_compatible",
            default_model="glm-5.3-flash",
            base_url="https://example.invalid/v1",
            api_key=encrypt_secret("sk-org", settings),
            enabled=True,
        )
        db.add(org_conn)
        await db.commit()
        org_conn_id = str(org_conn.id)

    # Org automations are forbidden.
    assert (
        await api_client.get(
            f"/api/v2/teams/{org_id}/automations", headers=auth_header(owner_tok)
        )
    ).status_code == 403

    # Personal cron/dream/heartbeat can explicitly bind an org model.
    create_r = await api_client.post(
        f"/api/v2/teams/{personal_id}/automations",
        headers=auth_header(owner_tok),
        json={
            "kind": "heartbeat",
            "name": "Morning check",
            "cron_expression": "0 9 * * *",
            "prompt": "Check inbox",
            "model_connection_id": org_conn_id,
            "model_name": "glm-5.3-flash",
            "model_variant": "high",
        },
    )
    assert create_r.status_code == 201, create_r.text
    job = create_r.json()
    assert job["model_connection_id"] == org_conn_id
    assert job["model_name"] == "glm-5.3-flash"
    assert job["model_variant"] == "high"
    assert job["prompt"] == "Check inbox"

    # Cross-space model resolution bills the org connection to the org.
    async with database.session() as db:
        resolved = await resolve_model_config(
            db,
            settings,
            team_id=uuid.UUID(personal_id),
            user_id=owner_uid,
            connection_id=uuid.UUID(org_conn_id),
            model_name="glm-5.3-flash",
            variant="high",
        )
    assert resolved.billed_to == f"org:{org_id}"
    assert resolved.billed_org_id == uuid.UUID(org_id)
    assert resolved.model_name == "glm-5.3-flash"
    assert resolved.variant == "high"

    # Clearing model via PATCH resets back to default.
    cleared = await api_client.patch(
        f"/api/v2/teams/{personal_id}/automations/{job['id']}",
        headers=auth_header(owner_tok),
        json={"model_connection_id": None},
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["model_connection_id"] is None
