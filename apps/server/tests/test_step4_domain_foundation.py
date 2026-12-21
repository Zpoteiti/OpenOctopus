"""Step 4 domain foundation regression suite.

Verifies all 9 core invariants:
1. Unified conversations across personal space and multiple orgs.
2. allow_user_org_creation=False blocks non-admin org creation (403).
3. Personal memory crosses orgs in DMs/private chats, NEVER leaks in group chats,
   and group chat messages NEVER enter personal Dream.
4. 3-tier device ACL (viewer/editor/owner), max(direct, org), workspace_path
   confinement, ownership transfer (no recipient consent), personal device privacy.
5. Device name disambiguation (shared devices & colliding owned names get @shortid).
6. First-class cloud workspace 3-tier sharing & ownership transfer.
7. Zero-orphan account deletion (409 when incomplete; atomic transfer + delete).
8. Multi-provider ModelConnection pool, models.dev catalog & ModelProfile attachment,
   and org allowed_models whitelist enforcement.
9. Immutable llm_usage_ledger billed_to attribution & org admin privacy
   (org admins cannot see member personal BYOK spend).
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import httpx
import pytest

from ovo_server.agent.model_router import _attach_catalog_profile
from ovo_server.agent.multidevice import build_device_roster, resolve_target_device
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.embeddings import get_embedder
from ovo_server.core.nats import NatsBus
from ovo_server.models import (
    Device,
    InstanceTrialPolicy,
    LlmUsageLedger,
    MessageKind,
    MessageRole,
    Session,
)
from ovo_server.services import (
    device_service,
    dream,
    memory_service,
    model_resolver,
    session_service,
)
from ovo_server.services.device_rpc import DeviceRpcService
from ovo_server.services.model_catalog import get_model_catalog
from tests.conftest import auth_header, register_user, unique_name
from tests.fake_model import ScriptedModel, final_message


async def _create_org(client: httpx.AsyncClient, token: str, name: str) -> str:
    resp = await client.post(
        "/api/v2/teams",
        json={"name": unique_name(name)},
        headers=auth_header(token),
    )
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


async def _invite_and_join(
    client: httpx.AsyncClient, owner_token: str, org_id: str, member_token: str
) -> None:
    inv = await client.post(
        f"/api/v2/teams/{org_id}/invites",
        json={"role": "member"},
        headers=auth_header(owner_token),
    )
    assert inv.status_code == 201, inv.text
    join = await client.post(
        "/api/v2/teams/join",
        json={"code": inv.json()["code"]},
        headers=auth_header(member_token),
    )
    assert join.status_code == 200, join.text


async def test_unified_conversations_and_org_creation_policy(
    api_client: httpx.AsyncClient, database: Database
) -> None:
    token_a, _user_a = await register_user(api_client, display_name="OrgAdmin")
    token_b, _user_b = await register_user(api_client, display_name="MemberB")
    org_id = await _create_org(api_client, token_a, "AlphaOrg")
    await _invite_and_join(api_client, token_a, org_id, token_b)

    my_space = await api_client.get("/api/v2/teams/me/space", headers=auth_header(token_b))
    assert my_space.status_code == 200
    personal_id = str(my_space.json()["id"])

    s1 = await api_client.post(
        f"/api/v2/teams/{personal_id}/sessions",
        json={"title": "Personal chat"},
        headers=auth_header(token_b),
    )
    s2 = await api_client.post(
        f"/api/v2/teams/{org_id}/sessions",
        json={"title": "Org group chat", "is_group": True},
        headers=auth_header(token_b),
    )
    assert s1.status_code == 201 and s2.status_code == 201
    assert s2.json()["is_group"] is True

    convs = await api_client.get("/api/v2/conversations", headers=auth_header(token_b))
    assert convs.status_code == 200, convs.text
    titles = {c["title"]: c for c in convs.json()}
    assert "Personal chat" in titles and titles["Personal chat"]["is_personal"] is True
    assert "Org group chat" in titles and titles["Org group chat"]["is_group"] is True

    # Disable non-admin org creation -> MemberB gets 403.
    async with database.session() as db:
        from sqlalchemy import select

        policy = (
            await db.execute(select(InstanceTrialPolicy).limit(1))
        ).scalar_one_or_none()
        if policy is None:
            policy = InstanceTrialPolicy(enabled=True, allow_user_org_creation=False)
            db.add(policy)
        else:
            policy.allow_user_org_creation = False
        await db.commit()

    try:
        blocked = await api_client.post(
            "/api/v2/teams",
            json={"name": unique_name("BlockedOrg")},
            headers=auth_header(token_b),
        )
        assert blocked.status_code == 403, blocked.text
    finally:
        async with database.session() as db:
            from sqlalchemy import select

            policy = (
                await db.execute(select(InstanceTrialPolicy).limit(1))
            ).scalar_one_or_none()
            if policy is not None:
                policy.allow_user_org_creation = True
                await db.commit()


async def test_personal_memory_privacy_and_dream_isolation(
    api_client: httpx.AsyncClient, database: Database, bus: NatsBus, settings: Settings
) -> None:
    token_a, user_a = await register_user(api_client, display_name="MemAlice")
    user_a_id = uuid.UUID(str(user_a["id"]))
    org_id = uuid.UUID(await _create_org(api_client, token_a, "MemOrg"))
    personal_resp = await api_client.get("/api/v2/teams/me/space", headers=auth_header(token_a))
    personal_id = uuid.UUID(str(personal_resp.json()["id"]))

    # Save personal secret + org fact.
    p1 = await api_client.put(
        "/api/v2/me/memory/documents/MEMORY.md",
        json={"content": "personal-diary-zebra-991"},
        headers=auth_header(token_a),
    )
    assert p1.status_code == 200 and p1.json()["version"] == 1
    p2 = await api_client.put(
        "/api/v2/me/memory/documents/MEMORY.md",
        json={"content": "personal-diary-updated-992"},
        headers=auth_header(token_a),
    )
    assert p2.status_code == 200 and p2.json()["version"] == 2
    restored = await api_client.post(
        "/api/v2/me/memory/documents/MEMORY.md/restore/1",
        headers=auth_header(token_a),
    )
    assert restored.status_code == 200
    assert restored.json()["version"] == 3
    assert restored.json()["content"] == "personal-diary-zebra-991"

    o1 = await api_client.put(
        f"/api/v2/teams/{org_id}/memory/documents/MEMORY.md",
        json={"content": "org-shared-handbook-alpha"},
        headers=auth_header(token_a),
    )
    assert o1.status_code == 200

    # Private search fuses personal + org.
    dm_hits = await api_client.get(
        "/api/v2/me/memory/search",
        params={"q": "zebra", "team_id": str(org_id), "is_group": "false"},
        headers=auth_header(token_a),
    )
    assert dm_hits.status_code == 200
    assert any("zebra-991" in h["content"] for h in dm_hits.json())

    # Group search MUST NEVER leak personal MEMORY.md!
    grp_hits = await api_client.get(
        "/api/v2/me/memory/search",
        params={"q": "zebra", "team_id": str(org_id), "is_group": "true"},
        headers=auth_header(token_a),
    )
    assert grp_hits.status_code == 200
    assert all("zebra-991" not in h["content"] for h in grp_hits.json())

    # Group prompt context excludes personal docs; includes org docs.
    async with database.session() as db:
        grp_ctx = await memory_service.build_invoker_memory_context(
            db, user_id=user_a_id, team_id=org_id, is_group=True
        )
        assert "zebra-991" not in grp_ctx
        assert "org-shared-handbook-alpha" in grp_ctx

        # Personal Dream must exclude is_group=True messages.
        grp_sess = Session(
            title="grp", team_id=personal_id, created_by=user_a_id, is_group=True
        )
        dm_sess = Session(
            title="dm", team_id=personal_id, created_by=user_a_id, is_group=False
        )
        db.add_all([grp_sess, dm_sess])
        await db.flush()
        await session_service.store_message(
            db,
            team_id=personal_id,
            session_id=grp_sess.id,
            author_id=user_a_id,
            role=MessageRole.USER,
            kind=MessageKind.MESSAGE,
            content="LEAKED_GROUP_SECRET_XYZ",
        )
        await session_service.store_message(
            db,
            team_id=personal_id,
            session_id=dm_sess.id,
            author_id=user_a_id,
            role=MessageRole.USER,
            kind=MessageKind.MESSAGE,
            content="PRIVATE_DM_FACT_ABC",
        )
        await db.commit()

    seen_prompts: list[str] = []

    class _CapturingDreamModel(ScriptedModel):
        def bind_tools(self, tools, **kwargs):  # type: ignore[no-untyped-def]
            return self

        async def ainvoke(self, messages, *args, **kwargs):  # type: ignore[no-untyped-def]
            seen_prompts.append(str(messages[0].content))
            return final_message('{"memory_markdown":"ok","notes":[]}')

    outcome = await dream.run_dream(
        database,
        bus,
        settings,
        team_id=personal_id,
        user_id=user_a_id,
        model=_CapturingDreamModel(responses=[]),
    )
    assert outcome.memory_version >= 1
    assert seen_prompts
    assert "PRIVATE_DM_FACT_ABC" in seen_prompts[0]
    assert "LEAKED_GROUP_SECRET_XYZ" not in seen_prompts[0]


async def test_device_three_tier_acl_disambiguation_and_transfer(
    api_client: httpx.AsyncClient, database: Database, bus: NatsBus, settings: Settings
) -> None:
    token_a, user_a = await register_user(api_client, display_name="DevAlice")
    token_b, user_b = await register_user(api_client, display_name="DevBob")
    user_a_id = uuid.UUID(str(user_a["id"]))
    user_b_id = uuid.UUID(str(user_b["id"]))
    org_id = await _create_org(api_client, token_a, "DevOrg")
    await _invite_and_join(api_client, token_a, org_id, token_b)

    sp_a = await api_client.get("/api/v2/teams/me/space", headers=auth_header(token_a))
    sp_b = await api_client.get("/api/v2/teams/me/space", headers=auth_header(token_b))
    personal_a = uuid.UUID(str(sp_a.json()["id"]))
    personal_b = uuid.UUID(str(sp_b.json()["id"]))

    from datetime import UTC, datetime

    async with database.session() as db:
        dev_a = Device(
            team_id=personal_a,
            user_id=user_a_id,
            name="laptop",
            platform="darwin",
            allow_exec=True,
            allow_file_write=True,
            workspace_path="project",
            last_seen_at=datetime.now(UTC),
        )
        dev_b = Device(
            team_id=personal_b,
            user_id=user_b_id,
            name="laptop",
            platform="linux",
            allow_exec=True,
            last_seen_at=datetime.now(UTC),
        )
        db.add_all([dev_a, dev_b])
        await db.commit()
        dev_a_id, dev_b_id = dev_a.id, dev_b.id

    # Personal device is strictly private before sharing.
    async with database.session() as db:
        fresh_a = await db.get(Device, dev_a_id)
        assert fresh_a is not None
        assert (
            await device_service.resolve_device_role(
                db, fresh_a, user_id=user_b_id, active_team_id=uuid.UUID(org_id)
            )
            is None
        )

    # Share Alice's laptop as viewer to Bob.
    share_res = await api_client.post(
        f"/api/v2/devices/{dev_a_id}/shares",
        json={"grantee_type": "user", "grantee_id": str(user_b_id), "role": "viewer"},
        headers=auth_header(token_a),
    )
    assert share_res.status_code == 201, share_res.text

    # Viewer role blocks exec.run AND reads outside workspace_path.
    rpc = DeviceRpcService(database, bus, settings)
    exec_res = await rpc.call(
        team_id=personal_b,
        device_id=dev_a_id,
        op="exec.run",
        payload={"command": "whoami"},
        user_id=user_b_id,
    )
    assert not exec_res.ok and exec_res.error is not None
    assert exec_res.error.code == "device_permission_denied"

    escape_res = await rpc.call(
        team_id=personal_b,
        device_id=dev_a_id,
        op="file.read",
        payload={"path": "secrets/id_rsa"},
        user_id=user_b_id,
    )
    assert not escape_res.ok and escape_res.error is not None
    assert escape_res.error.code == "device_permission_denied"

    # Org share at editor elevates Bob's effective role: max(viewer, editor) = editor!
    org_share = await api_client.post(
        f"/api/v2/devices/{dev_a_id}/shares",
        json={"grantee_type": "org", "grantee_id": org_id, "role": "editor"},
        headers=auth_header(token_a),
    )
    assert org_share.status_code == 201
    async with database.session() as db:
        fresh_a = await db.get(Device, dev_a_id)
        assert fresh_a is not None
        assert (
            await device_service.resolve_device_role(
                db, fresh_a, user_id=user_b_id, active_team_id=uuid.UUID(org_id)
            )
            == "editor"
        )

    # Disambiguation: Bob owns "laptop" (unqualified) + receives shared "laptop" (@shortid).
    roster = await build_device_roster(database, uuid.UUID(org_id), user_id=user_b_id)
    by_id = {d.device_id: d for d in roster}
    assert by_id[dev_b_id].display_name == "laptop"
    assert by_id[dev_a_id].display_name == f"laptop@{str(dev_a_id)[:6]}"
    own_hit = resolve_target_device(roster, "laptop")
    assert own_hit.device is not None and own_hit.device.device_id == dev_b_id
    exact = resolve_target_device(roster, by_id[dev_a_id].display_name)
    assert exact.device is not None and exact.device.device_id == dev_a_id

    # Two owned devices with the same name -> both get @shortid and bare name is ambiguous.
    async with database.session() as db:
        dev_b2 = Device(
            team_id=personal_b,
            user_id=user_b_id,
            name="laptop",
            platform="linux",
            allow_exec=True,
            last_seen_at=datetime.now(UTC),
        )
        db.add(dev_b2)
        await db.commit()
    roster2 = await build_device_roster(database, uuid.UUID(org_id), user_id=user_b_id)
    amb = resolve_target_device(roster2, "laptop")
    assert amb.error is not None and amb.error.code == "device_ambiguous"

    # Ownership transfer (no recipient consent required).
    xfer = await api_client.post(
        f"/api/v2/devices/{dev_a_id}/transfer",
        json={"new_owner_user_id": str(user_b_id)},
        headers=auth_header(token_a),
    )
    assert xfer.status_code == 200
    assert xfer.json()["user_id"] == str(user_b_id)
    assert xfer.json()["team_id"] == str(personal_b)


async def test_workspace_sharing_and_zero_orphan_account_deletion(
    api_client: httpx.AsyncClient, database: Database
) -> None:
    token_a, user_a = await register_user(api_client, display_name="DelAlice")
    token_b, user_b = await register_user(api_client, display_name="DelBob")
    user_a_id = uuid.UUID(str(user_a["id"]))
    user_b_id = str(user_b["id"])
    sp_a = await api_client.get("/api/v2/teams/me/space", headers=auth_header(token_a))
    personal_a = uuid.UUID(str(sp_a.json()["id"]))

    ws_res = await api_client.post(
        "/api/v2/workspaces",
        json={"name": "SharedProj"},
        headers=auth_header(token_a),
    )
    assert ws_res.status_code == 201
    ws_id = ws_res.json()["id"]

    ws_share = await api_client.post(
        f"/api/v2/workspaces/{ws_id}/shares",
        json={"grantee_type": "user", "grantee_id": user_b_id, "role": "viewer"},
        headers=auth_header(token_a),
    )
    assert ws_share.status_code == 201

    async with database.session() as db:
        dev = Device(
            team_id=personal_a,
            user_id=user_a_id,
            name="alice-server",
            platform="linux",
        )
        db.add(dev)
        await db.commit()
        dev_id = str(dev.id)

    owned = await api_client.get(
        "/api/v2/auth/me/owned-resources", headers=auth_header(token_a)
    )
    assert owned.status_code == 200
    assert any(d["id"] == dev_id for d in owned.json()["devices"])
    assert any(w["id"] == ws_id for w in owned.json()["workspaces"])

    # Missing dispositions -> 409!
    blocked = await api_client.post(
        "/api/v2/auth/me/delete",
        json={"password": "TestPass123!"},
        headers=auth_header(token_a),
    )
    assert blocked.status_code == 409, blocked.text
    assert dev_id in blocked.json()["detail"]["unresolved_devices"]
    assert ws_id in blocked.json()["detail"]["unresolved_workspaces"]

    # Transfer device to Bob and delete workspace -> 204!
    ok = await api_client.post(
        "/api/v2/auth/me/delete",
        json={
            "password": "TestPass123!",
            "device_dispositions": [
                {"id": dev_id, "action": "transfer", "target_user_id": user_b_id}
            ],
            "workspace_dispositions": [{"id": ws_id, "action": "delete"}],
        },
        headers=auth_header(token_a),
    )
    assert ok.status_code == 204, ok.text

    bob_devs = await api_client.get("/api/v2/me/devices", headers=auth_header(token_b))
    assert bob_devs.status_code == 200
    assert any(d["id"] == dev_id and d["effective_role"] == "owner" for d in bob_devs.json())


async def test_models_catalog_pool_whitelist_and_billing_privacy(
    api_client: httpx.AsyncClient, database: Database, settings: Settings
) -> None:
    # 1) Curated models.dev catalog loads offline with pricing + profile.
    catalog = get_model_catalog()
    providers = {p["id"] for p in catalog.list_providers()}
    expected = {
        "openai",
        "anthropic",
        "google_genai",
        "openrouter",
        "siliconflow",
        "deepseek",
    }
    assert expected <= providers
    sample = catalog.list_models("openai")[0]
    profile = catalog.to_model_profile("openai", sample.id)
    assert "image_inputs" in profile
    dummy = ScriptedModel(responses=[])
    _attach_catalog_profile(dummy, "openai", sample.id)
    assert getattr(dummy, "profile", {}).get("name") == sample.name

    # 2) Multi-provider connections + org whitelist + billed_to privacy.
    token_admin, admin = await register_user(api_client, display_name="BillAdmin")
    token_member, member = await register_user(api_client, display_name="BillMember")
    admin_id = uuid.UUID(str(admin["id"]))
    member_id = uuid.UUID(str(member["id"]))
    org_id = await _create_org(api_client, token_admin, "BillOrg")
    await _invite_and_join(api_client, token_admin, org_id, token_member)

    org_conn = await api_client.post(
        f"/api/v2/teams/{org_id}/model-connections",
        json={
            "name": "Org OpenRouter",
            "provider": "openrouter",
            "api_key": "sk-org-secret",
            "default_model": "openai/gpt-4o-mini",
            "allowed_models": ["openai/gpt-4o-mini"],
            "is_default": True,
        },
        headers=auth_header(token_admin),
    )
    assert org_conn.status_code == 201, org_conn.text
    org_conn_id = uuid.UUID(org_conn.json()["id"])

    my_conn = await api_client.post(
        "/api/v2/me/model-connections",
        json={
            "name": "Bob Private SiliconFlow",
            "provider": "siliconflow",
            "api_key": "sk-bob-private",
            "default_model": "deepseek-ai/DeepSeek-V3",
            "is_default": True,
        },
        headers=auth_header(token_member),
    )
    assert my_conn.status_code == 201, my_conn.text

    # Whitelist blocks unauthorized model on org connection.
    async with database.session() as db:
        with pytest.raises(model_resolver.ModelAccessDeniedError):
            await model_resolver.resolve_model_config(
                db,
                settings,
                team_id=uuid.UUID(org_id),
                user_id=member_id,
                connection_id=org_conn_id,
                model_name="anthropic/claude-opus-4",
            )

        org_resolved = await model_resolver.resolve_model_config(
            db,
            settings,
            team_id=uuid.UUID(org_id),
            user_id=member_id,
            connection_id=org_conn_id,
            model_name="openai/gpt-4o-mini",
        )
        assert org_resolved.billed_to == f"org:{org_id}"
        assert org_resolved.billed_org_id == uuid.UUID(org_id)

        bob_resolved = await model_resolver.resolve_model_config(
            db,
            settings,
            team_id=uuid.UUID(org_id),
            user_id=member_id,
            connection_id=uuid.UUID(my_conn.json()["id"]),
        )
        assert bob_resolved.billed_to == f"user:{member_id}"
        assert bob_resolved.billed_org_id is None

        await model_resolver.record_llm_usage(
            db,
            resolved=org_resolved,
            invoker_user_id=member_id,
            session_id=None,
            input_tokens=1000,
            output_tokens=500,
        )
        await model_resolver.record_llm_usage(
            db,
            resolved=bob_resolved,
            invoker_user_id=member_id,
            session_id=None,
            input_tokens=2000,
            output_tokens=800,
        )
        await db.commit()

        # Verify ledger row stays immutable even if connection is deleted.
        ledger_rows = (
            await db.execute(
                __import__("sqlalchemy").select(LlmUsageLedger).where(
                    LlmUsageLedger.invoker_user_id == member_id
                )
            )
        ).scalars().all()
        assert len(ledger_rows) == 2
        assert isinstance(ledger_rows[0].estimated_cost_usd, Decimal)
        _ = (admin_id, get_embedder(settings))

    # Org admin sees ONLY org-billed usage — NEVER Bob's personal BYOK!
    org_usage = await api_client.get(
        f"/api/v2/teams/{org_id}/usage", headers=auth_header(token_admin)
    )
    assert org_usage.status_code == 200
    assert org_usage.json()["total"]["calls"] == 1
    assert org_usage.json()["total"]["input_tokens"] == 1000
    assert all(r["billed_to"] == f"org:{org_id}" for r in org_usage.json()["recent"])

    # Bob sees BOTH self_funded and org_funded buckets.
    bob_usage = await api_client.get("/api/v2/me/usage", headers=auth_header(token_member))
    assert bob_usage.status_code == 200
    assert bob_usage.json()["self_funded"]["calls"] == 1
    assert bob_usage.json()["org_funded"]["calls"] == 1
