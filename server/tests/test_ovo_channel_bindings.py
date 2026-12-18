from __future__ import annotations

from uuid import UUID, uuid4

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openctopus_server.channels.ingress import ChannelIngress
from openctopus_server.channels.types import ChannelEvent
from openctopus_server.db.models import (
    ChannelMembership,
    Device,
    DiscordConfig,
    User,
    UserPlatformIdentity,
    Workspace,
)
from openctopus_server.services import devices as device_service
from openctopus_server.services.channels import SINGLETON_BOT_ROW_ID


class _Runtime:
    def __init__(self) -> None:
        self.runner_instance_id = uuid4()

    async def schedule(self, accepted: object) -> None:
        del accepted

    def session_operation(self, session_id: UUID):
        del session_id
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _cm():
            yield

        return _cm()


async def _true(**_kw: object) -> bool:
    return True


async def test_channel_bindings_rbac_multi_workspace_default_switch_and_devices(
    async_client: AsyncClient,
    pg_engine: AsyncEngine,
    register_admin_fn,
    register_user_fn,
    login_fn,
) -> None:
    admin_id = UUID((await register_admin_fn())["user"]["id"])
    member_id = UUID((await register_user_fn())["user"]["id"])

    ws_a_id = uuid4()
    ws_b_id = uuid4()
    shared_dev_id = uuid4()
    personal_dev_id = uuid4()

    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        db.add_all(
            [
                Workspace(
                    id=ws_a_id,
                    name="Backend Docs",
                    suffix=ws_a_id.hex[:8],
                    quota_bytes=10 * 1024 * 1024,
                    owner_id=admin_id,
                ),
                Workspace(
                    id=ws_b_id,
                    name="Release Artifacts",
                    suffix=ws_b_id.hex[:8],
                    quota_bytes=10 * 1024 * 1024,
                    owner_id=admin_id,
                ),
                Device(
                    id=shared_dev_id,
                    user_id=admin_id,
                    name="staging-linux",
                    token_hash=b"a" * 32,
                    token_hint="aaa",
                    workspace_path="~/staging",
                    ssrf_denylist=list(device_service.DEFAULT_SSRF_DENYLIST),
                    env_allowlist=list(device_service.DEFAULT_ENV_ALLOWLIST),
                ),
                Device(
                    id=personal_dev_id,
                    user_id=admin_id,
                    name="alice-laptop",
                    token_hash=b"b" * 32,
                    token_hint="bbb",
                    workspace_path="~/alice",
                    ssrf_denylist=list(device_service.DEFAULT_SSRF_DENYLIST),
                    env_allowlist=list(device_service.DEFAULT_ENV_ALLOWLIST),
                ),
            ]
        )
        await db.commit()

    # Non-admin member cannot mutate bindings
    await login_fn("user@test.com")
    assert (await async_client.get("/api/channel-bindings")).json() == []
    assert (
        await async_client.post(
            "/api/channel-bindings",
            json={"platform": "discord", "chat_id": "chan-1"},
        )
    ).status_code == 403

    # Admin creates binding
    await login_fn("admin@test.com")
    created = await async_client.post(
        "/api/channel-bindings",
        json={
            "platform": "discord",
            "chat_id": "chan-dev",
            "display_name": "#dev",
        },
    )
    assert created.status_code == 201
    binding_id = created.json()["id"]
    assert created.json()["can_manage"] is True

    # Conflict on duplicate (platform, chat_id)
    conflict = await async_client.post(
        "/api/channel-bindings",
        json={"platform": "discord", "chat_id": "chan-dev"},
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "channel_binding_conflict"

    # Grant workspace A and workspace B to the channel, and switch default_workspace_id
    grant_a = await async_client.put(
        f"/api/workspaces/Backend%20Docs@{ws_a_id.hex[:8]}/grants",
        json={"subject_kind": "channel", "subject_id": binding_id, "role": "editor"},
    )
    assert grant_a.status_code == 200
    patch_default_a = await async_client.patch(
        f"/api/channel-bindings/{binding_id}",
        json={"default_workspace_id": str(ws_a_id)},
    )
    assert patch_default_a.status_code == 200
    assert [ws["is_default"] for ws in patch_default_a.json()["workspaces"]] == [True]

    grant_b = await async_client.put(
        f"/api/workspaces/Release%20Artifacts@{ws_b_id.hex[:8]}/grants",
        json={"subject_kind": "channel", "subject_id": binding_id, "role": "viewer"},
    )
    assert grant_b.status_code == 200
    patch_default_b = await async_client.patch(
        f"/api/channel-bindings/{binding_id}",
        json={"default_workspace_id": str(ws_b_id)},
    )
    assert patch_default_b.status_code == 200
    by_ws = {ws["workspace_id"]: ws for ws in patch_default_b.json()["workspaces"]}
    assert by_ws[str(ws_a_id)]["is_default"] is False
    assert by_ws[str(ws_a_id)]["role"] == "editor"
    assert by_ws[str(ws_b_id)]["is_default"] is True
    assert by_ws[str(ws_b_id)]["role"] == "viewer"
    assert created.json()["group_mode"] == "mention"
    assert created.json()["group_reply_guidance"] is None

    patch_reply = await async_client.patch(
        f"/api/channel-bindings/{binding_id}",
        json={
            "group_mode": "ai_decides",
            "group_reply_guidance": "  只参与技术问题  ",
        },
    )
    assert patch_reply.status_code == 200, patch_reply.text
    assert patch_reply.json()["group_mode"] == "ai_decides"
    assert patch_reply.json()["group_reply_guidance"] == "只参与技术问题"
    patch_clear = await async_client.patch(
        f"/api/channel-bindings/{binding_id}",
        json={"group_reply_guidance": "   "},
    )
    assert patch_clear.status_code == 200
    assert patch_clear.json()["group_reply_guidance"] is None
    assert patch_clear.json()["group_mode"] == "ai_decides"
    invalid_mode = await async_client.patch(
        f"/api/channel-bindings/{binding_id}",
        json={"group_mode": None},
    )
    assert invalid_mode.status_code == 400

    # Owner can grant device to a channel; non-owner cannot (403)
    dev_grant = await async_client.put(
        f"/api/devices/{shared_dev_id}/grants",
        json={"subject_kind": "channel", "subject_id": binding_id, "role": "viewer"},
    )
    assert dev_grant.status_code == 200
    binding_detail = await async_client.get(f"/api/channel-bindings/{binding_id}")
    assert binding_detail.status_code == 200
    assert binding_detail.json()["devices"][0]["device_name"] == "staging-linux"
    assert binding_detail.json()["devices"][0]["role"] == "viewer"

    # Before membership, regular member cannot see the channel binding
    await login_fn("user@test.com")
    assert (await async_client.get("/api/channel-bindings")).json() == []
    assert (await async_client.get(f"/api/channel-bindings/{binding_id}")).status_code == 404
    assert (
        await async_client.put(
            f"/api/channel-bindings/{binding_id}/members/{member_id}"
        )
    ).status_code == 403

    # Admin manually adds member -> member sees binding with can_manage=False
    await login_fn("admin@test.com")
    added_member = await async_client.put(
        f"/api/channel-bindings/{binding_id}/members/{member_id}"
    )
    assert added_member.status_code == 200
    assert [m["source"] for m in added_member.json()["members"]] == ["manual"]

    await login_fn("user@test.com")
    member_list = (await async_client.get("/api/channel-bindings")).json()
    assert len(member_list) == 1
    assert member_list[0]["can_manage"] is False
    assert (await async_client.get(f"/api/channel-bindings/{binding_id}")).status_code == 200

    # Admin cleanup operations
    await login_fn("admin@test.com")
    assert (
        await async_client.delete(
            f"/api/workspaces/Release%20Artifacts@{ws_b_id.hex[:8]}/grants/channel/{binding_id}"
        )
    ).status_code == 204
    assert (
        await async_client.delete(
            f"/api/devices/{shared_dev_id}/grants/channel/{binding_id}"
        )
    ).status_code == 204
    assert (
        await async_client.delete(
            f"/api/channel-bindings/{binding_id}/members/{member_id}"
        )
    ).status_code == 204
    assert (
        await async_client.patch(
            f"/api/channel-bindings/{binding_id}",
            json={"display_name": "#backend"},
        )
    ).json()["display_name"] == "#backend"
    assert (await async_client.delete(f"/api/channel-bindings/{binding_id}")).status_code == 204


async def test_ingress_auto_observes_channel_membership_on_bound_group(
    pg_engine: AsyncEngine,
) -> None:
    generation = uuid4()
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        admin = User(
            id=uuid4(),
            email="admin@test.com",
            password_hash="hash",
            name="Admin",
            is_admin=True,
        )
        member = User(
            id=uuid4(),
            email="member@test.com",
            password_hash="hash",
            name="Member",
        )
        db.add_all([admin, member])
        await db.flush()
        db.add(
            DiscordConfig(
                id=SINGLETON_BOT_ROW_ID,
                bot_token="secret",
                application_id="app-1",
                bot_user_id="bot-1",
                bot_display_name="OvO",
                binding_generation=generation,
            )
        )
        db.add(
            UserPlatformIdentity(
                id=uuid4(),
                user_id=member.id,
                platform="discord",
                platform_user_id="discord-member-1",
            )
        )
        from openctopus_server.db.models import ChannelBinding

        binding = ChannelBinding(
            id=uuid4(),
            platform="discord",
            chat_id="bound-group-1",
            display_name="#ops",
            created_by=admin.id,
        )
        db.add(binding)
        await db.commit()
        binding_id = binding.id
        member_id = member.id

    ingress = ChannelIngress(
        pg_engine,
        _Runtime(),
        is_current_runtime=_true,
    )
    res = await ingress.accept_external(
        event=ChannelEvent(
            platform="discord",
            binding_generation=generation,
            runtime_generation=uuid4(),
            source_message_id="m-1",
            chat_id="bound-group-1",
            conversation_kind="group",
            sender_id="discord-member-1",
            sender_display_name="Member",
            sender_kind="human",
            explicitly_mentions_bot=True,
            text="hi @OvO",
            attachments=(),
        )
    )
    assert res.disposition == "accepted"

    async with AsyncSession(pg_engine) as db:
        membership = await db.scalar(
            select(ChannelMembership).where(
                ChannelMembership.channel_binding_id == binding_id,
                ChannelMembership.user_id == member_id,
            )
        )
    assert membership is not None
    assert membership.source == "observed"
