from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse
from uuid import UUID, uuid4

from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openctopus_server.api.channels import (
    get_channel_credential_validator,
    get_channel_runtime,
)
from openctopus_server.channels.ingress import ChannelIngress, PolicyNotice
from openctopus_server.channels.types import (
    ChannelEvent,
    ExternalAttachmentDescriptor,
    ExternalChannel,
)
from openctopus_server.db.models import (
    ChannelMessageReceipt,
    DiscordConfig,
    PendingMessage,
    PlatformLinkToken,
    Session,
    TurnRun,
    User,
    UserPlatformIdentity,
)
from openctopus_server.services.channels import (
    SINGLETON_BOT_ROW_ID,
    ChannelRuntimeSnapshot,
    ValidatedBotIdentity,
)
from openctopus_server.services.identities import (
    ChannelOAuthProfile,
    issue_claim_link,
)
from openctopus_server.services.messages import inbound_authority_is_current


class _Validator:
    async def validate_discord(self, bot_token: str) -> ValidatedBotIdentity:
        del bot_token
        return ValidatedBotIdentity(
            identity_id="discord-app-1",
            bot_user_id="bot-discord-1",
            display_name="OvO",
            avatar_url=None,
        )

    async def validate_telegram(self, bot_token: str) -> ValidatedBotIdentity:
        del bot_token
        return ValidatedBotIdentity(
            identity_id="tg-bot-1",
            bot_user_id="tg-bot-1",
            display_name="@ovo_tg",
            avatar_url=None,
            username="ovo_tg",
        )

    async def validate_slack(
        self,
        bot_token: str,
        app_token: str,
    ) -> ValidatedBotIdentity:
        del bot_token, app_token
        return ValidatedBotIdentity(
            identity_id="slack-team-1",
            bot_user_id="bot-slack-1",
            display_name="OvO",
            avatar_url=None,
        )


class _Runtime:
    def status(self, channel: ExternalChannel) -> ChannelRuntimeSnapshot | None:
        del channel
        return ChannelRuntimeSnapshot(state="ready")

    async def apply(self, channel: ExternalChannel) -> None:
        del channel

    async def remove(self, channel: ExternalChannel) -> None:
        del channel


class _FakeOAuthClient:
    def __init__(self, profile: ChannelOAuthProfile) -> None:
        self.profile = profile
        self.calls: list[dict[str, str]] = []

    async def exchange_discord(
        self,
        *,
        client_id: str,
        client_secret: str,
        code: str,
        redirect_uri: str,
        code_verifier: str,
    ) -> ChannelOAuthProfile:
        self.calls.append(
            {
                "platform": "discord",
                "client_id": client_id,
                "client_secret": client_secret,
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": code_verifier,
            }
        )
        return self.profile

    async def exchange_slack(
        self,
        *,
        client_id: str,
        client_secret: str,
        code: str,
        redirect_uri: str,
        code_verifier: str,
    ) -> ChannelOAuthProfile:
        self.calls.append(
            {
                "platform": "slack",
                "client_id": client_id,
                "client_secret": client_secret,
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": code_verifier,
            }
        )
        return self.profile


class _IngressRuntime:
    def __init__(self) -> None:
        self.runner_instance_id = uuid4()
        self.scheduled: list[object] = []

    async def schedule(self, accepted: object) -> None:
        self.scheduled.append(accepted)

    def session_operation(self, session_id: UUID):
        del session_id
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _cm():
            yield

        return _cm()


class _PolicyDelivery:
    def __init__(self) -> None:
        self.notices: list[PolicyNotice] = []

    async def __call__(self, notice: PolicyNotice) -> None:
        self.notices.append(notice)


def _discord_event(
    *,
    binding_generation: UUID,
    platform: ExternalChannel = "discord",
    chat_id: str = "dm-chat-1",
    conversation_kind: str = "dm",
    sender_id: str = "ext-user-1",
    source_message_id: str = "msg-1",
    explicitly_mentions_bot: bool = False,
    text: str = "hello @OvO",
    attachments: tuple[ExternalAttachmentDescriptor, ...] = (),
) -> ChannelEvent:
    return ChannelEvent(
        platform=platform,
        binding_generation=binding_generation,
        runtime_generation=UUID("40000000-0000-4000-8000-000000000001"),
        source_message_id=source_message_id,
        chat_id=chat_id,
        conversation_kind=conversation_kind,  # type: ignore[arg-type]
        sender_id=sender_id,
        sender_display_name="Alice",
        sender_kind="human",
        explicitly_mentions_bot=explicitly_mentions_bot,
        text=text,
        attachments=attachments,
    )


async def test_org_bot_admin_rbac_and_member_read_only(
    async_client: AsyncClient,
    test_app: FastAPI,
    register_admin_fn,
    register_user_fn,
    login_fn,
) -> None:
    test_app.dependency_overrides[get_channel_credential_validator] = lambda: _Validator()
    test_app.dependency_overrides[get_channel_runtime] = lambda: _Runtime()
    await register_admin_fn()
    await register_user_fn()

    await login_fn("user@test.com")
    member_list = await async_client.get("/api/channels")
    assert member_list.status_code == 200
    assert [row["can_manage"] for row in member_list.json()] == [False, False, False, False]
    assert (
        await async_client.patch(
            "/api/channels/discord",
            json={"bot_token": "secret"},
        )
    ).status_code == 403
    assert (await async_client.delete("/api/channels/discord")).status_code == 403

    await login_fn("admin@test.com")
    admin_list = await async_client.get("/api/channels")
    assert admin_list.status_code == 200
    assert [row["can_manage"] for row in admin_list.json()] == [True, True, True, True]
    created = await async_client.patch(
        "/api/channels/discord",
        json={"bot_token": "secret"},
    )
    assert created.status_code == 200
    assert created.json()["configured"] is True
    assert (await async_client.delete("/api/channels/discord")).status_code == 204


async def test_claim_link_lifecycle_and_unlink_revokes_pending_authority(
    async_client: AsyncClient,
    pg_engine: AsyncEngine,
    register_user_fn,
    login_fn,
) -> None:
    user_payload = await register_user_fn(email="alice@test.com", name="Alice")
    user_id = UUID(user_payload["user"]["id"])
    generation = uuid4()

    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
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
        await db.flush()
        issued = await issue_claim_link(
            db,
            platform="discord",
            platform_user_id="discord-alice-1",
            platform_username="alice#0001",
            source_chat_id="dm-alice-1",
            dm_chat_id="dm-alice-1",
        )
        assert issued is not None
        raw_token, _ = issued
        await db.commit()

    inspect_resp = await async_client.get(
        "/api/identities/claim",
        params={"token": raw_token},
    )
    assert inspect_resp.status_code == 200
    assert inspect_resp.headers["cache-control"] == "no-store"
    assert inspect_resp.headers["referrer-policy"] == "no-referrer"
    assert inspect_resp.json()["platform"] == "discord"
    assert inspect_resp.json()["platform_username"] == "alice#0001"
    assert inspect_resp.json()["oauth_configured"] is False
    assert inspect_resp.json()["already_linked"] is False

    # Requires login to consume onto existing user
    await async_client.post("/api/auth/logout")
    assert (
        await async_client.post("/api/identities/claim", json={"token": raw_token})
    ).status_code == 401

    await login_fn("alice@test.com")
    claimed = await async_client.post("/api/identities/claim", json={"token": raw_token})
    assert claimed.status_code == 200
    assert claimed.headers["cache-control"] == "no-store"
    assert claimed.headers["referrer-policy"] == "no-referrer"
    assert claimed.json()["platform"] == "discord"
    assert claimed.json()["platform_user_id"] == "discord-alice-1"
    assert claimed.json()["dm_chat_id"] == "dm-alice-1"

    # Single-use token cannot be replayed
    replay = await async_client.post("/api/identities/claim", json={"token": raw_token})
    assert replay.status_code == 400
    assert replay.json()["code"] == "identity_link_invalid"

    listed = await async_client.get("/api/me/identities")
    assert listed.status_code == 200
    assert len(listed.json()) == 1

    # Verify inbound_authority_is_current becomes False after unlinking
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        session = Session(
            id=uuid4(),
            user_id=user_id,
            session_key="discord:app-1:dm-alice-1",
            channel="discord",
            chat_id="dm-alice-1",
            title="DM",
        )
        db.add(session)
        await db.flush()
        pending = PendingMessage(
            id=uuid4(),
            session_id=session.id,
            user_id=user_id,
            session_key=session.session_key,
            content=[{"type": "text", "text": "hello"}],
            attachment_refs=[],
            sender_id="discord-alice-1",
            sender_display_name="Alice",
            sender_classification="owner",
            ingress_tool_profile="owner_full",
            source_message_id="msg-1",
            channel_binding_generation=generation,
            channel_context=[],
            received_at=datetime.now(UTC),
        )
        config = await db.get(DiscordConfig, SINGLETON_BOT_ROW_ID)
        assert inbound_authority_is_current(
            pending,
            channel="discord",
            config=config,
            expected_user_id=user_id,
            linked_user_id=user_id,
        ) is True
        await db.rollback()

    unlinked = await async_client.delete("/api/me/identities/discord")
    assert unlinked.status_code == 204
    assert (await async_client.get("/api/me/identities")).json() == []
    assert (await async_client.delete("/api/me/identities/discord")).status_code == 404

    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        config = await db.get(DiscordConfig, SINGLETON_BOT_ROW_ID)
        assert (
            inbound_authority_is_current(
                PendingMessage(
                    id=uuid4(),
                    session_id=uuid4(),
                    user_id=user_id,
                    session_key="discord:app-1:dm-alice-1",
                    content=[],
                    attachment_refs=[],
                    sender_id="discord-alice-1",
                    sender_display_name="Alice",
                    sender_classification="owner",
                    ingress_tool_profile="owner_full",
                    source_message_id="msg-1",
                    channel_binding_generation=generation,
                    channel_context=[],
                    received_at=datetime.now(UTC),
                ),
                channel="discord",
                config=config,
                expected_user_id=user_id,
                linked_user_id=None,
            )
            is False
        )


async def test_claim_register_one_step_expired_and_already_linked(
    async_client: AsyncClient,
    pg_engine: AsyncEngine,
) -> None:
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        fresh = await issue_claim_link(
            db,
            platform="slack",
            platform_user_id="slack-new-user",
            platform_username="Bob",
            source_chat_id="dm:dt-new-user",
            dm_chat_id="dm:dt-new-user",
        )
        assert fresh is not None
        fresh_token, _ = fresh

        expired_token = "expired-claim-token"
        db.add(
            PlatformLinkToken(
                id=uuid4(),
                token_hash=hashlib.sha256(expired_token.encode()).digest(),
                platform="slack",
                platform_user_id="slack-expired",
                platform_username="Expired",
                source_chat_id="dm:dt-expired",
                dm_chat_id="dm:dt-expired",
                expires_at=datetime.now(UTC) - timedelta(minutes=1),
                created_at=datetime.now(UTC) - timedelta(minutes=6),
            )
        )
        dup_token = "dup-claim-token"
        db.add(
            PlatformLinkToken(
                id=uuid4(),
                token_hash=hashlib.sha256(dup_token.encode()).digest(),
                platform="slack",
                platform_user_id="slack-new-user",
                platform_username="Bob",
                source_chat_id="group:dt-1",
                dm_chat_id=None,
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
                created_at=datetime.now(UTC),
            )
        )
        await db.commit()

    expired_resp = await async_client.post(
        "/api/identities/claim/register",
        json={
            "token": expired_token,
            "email": "exp@test.com",
            "password": "testpassword",
            "name": "Expired",
        },
    )
    assert expired_resp.status_code == 410
    assert expired_resp.json()["code"] == "identity_link_expired"

    created = await async_client.post(
        "/api/identities/claim/register",
        json={
            "token": fresh_token,
            "email": "bob@test.com",
            "password": "testpassword",
            "name": "Bob",
        },
    )
    assert created.status_code == 201
    assert "set-cookie" in created.headers
    assert created.json()["user"]["email"] == "bob@test.com"
    assert (await async_client.get("/api/me/identities")).json()[0]["platform_user_id"] == "slack-new-user"

    # Another link token for the already-linked platform user returns 409
    already = await async_client.post(
        "/api/identities/claim/register",
        json={
            "token": dup_token,
            "email": "bob2@test.com",
            "password": "testpassword",
            "name": "Bob2",
        },
    )
    assert already.status_code == 409
    assert already.json()["code"] == "identity_already_linked"


async def test_oauth_start_and_callback_flows_and_unconfigured_409(
    async_client: AsyncClient,
    test_app: FastAPI,
    pg_engine: AsyncEngine,
    register_user_fn,
    login_fn,
) -> None:
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        db.add(
            DiscordConfig(
                id=SINGLETON_BOT_ROW_ID,
                bot_token="secret",
                application_id="discord-app-1",
                bot_user_id="bot-1",
                bot_display_name="OvO",
                binding_generation=uuid4(),
            )
        )
        await db.commit()

    # 0. OAuth providers endpoint reports unconfigured before credentials are set
    providers_before = await async_client.get("/api/auth/oauth-providers")
    assert providers_before.status_code == 200
    assert providers_before.json() == {
        "discord": False,
        "slack": False,
        "email_enabled": False,
        "require_email_verification": False,
    }

    unconfigured = await async_client.get(
        "/api/channels/discord/oauth/start",
        follow_redirects=False,
    )
    assert unconfigured.status_code == 409
    assert unconfigured.json()["code"] == "channel_oauth_not_configured"

    # Enable OAuth on singleton DiscordConfig
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        cfg = await db.get(DiscordConfig, SINGLETON_BOT_ROW_ID)
        assert cfg is not None
        cfg.oauth_client_id = "oauth-client-1"
        cfg.oauth_client_secret = "oauth-secret-1"
        await db.commit()

    providers_after = await async_client.get("/api/auth/oauth-providers")
    assert providers_after.status_code == 200
    assert providers_after.json() == {
        "discord": True,
        "slack": False,
        "email_enabled": False,
        "require_email_verification": False,
    }

    # 1. Situation A: Authenticated linking flow
    await register_user_fn(email="member@test.com", name="Member")
    await login_fn("member@test.com")
    fake_oauth = _FakeOAuthClient(
        ChannelOAuthProfile(
            platform_user_id="discord-oauth-1",
            platform_username="member_discord",
            display_name="Member Discord",
            email="oauth@test.com",
        )
    )
    test_app.state.channel_oauth_client = fake_oauth

    start_auth = await async_client.get(
        "/api/channels/discord/oauth/start",
        params={"redirect_path": "/chat"},
        follow_redirects=False,
    )
    assert start_auth.status_code == 302
    assert start_auth.headers["cache-control"] == "no-store"
    assert start_auth.headers["referrer-policy"] == "no-referrer"
    state_1 = parse_qs(urlparse(start_auth.headers["location"]).query)["state"][0]

    callback_auth = await async_client.get(
        "/api/channels/discord/oauth/callback",
        params={"code": "auth-code-1", "state": state_1},
        follow_redirects=False,
    )
    assert callback_auth.status_code == 302
    assert callback_auth.headers["location"] == "/chat"
    assert callback_auth.headers["cache-control"] == "no-store"
    assert callback_auth.headers["referrer-policy"] == "no-referrer"
    identities = (await async_client.get("/api/me/identities")).json()
    assert len(identities) == 1
    assert identities[0]["platform_user_id"] == "discord-oauth-1"

    # 2. Situation B: Unauthenticated OAuth login for an ALREADY linked Discord account
    await async_client.post("/api/auth/logout")
    start_b = await async_client.get(
        "/api/channels/discord/oauth/start",
        params={"redirect_path": "/chat"},
        follow_redirects=False,
    )
    assert start_b.status_code == 302
    state_b = parse_qs(urlparse(start_b.headers["location"]).query)["state"][0]
    callback_b = await async_client.get(
        "/api/channels/discord/oauth/callback",
        params={"code": "auth-code-b", "state": state_b},
        follow_redirects=False,
    )
    assert callback_b.status_code == 302
    assert callback_b.headers["location"] == "/chat"
    assert "set-cookie" in callback_b.headers
    assert (await async_client.get("/api/me")).json()["email"] == "member@test.com"

    # 3. Situation C: Unauthenticated OAuth for an UNLINKED Discord account issues pending onboarding token
    await async_client.post("/api/auth/logout")
    fake_oauth_new = _FakeOAuthClient(
        ChannelOAuthProfile(
            platform_user_id="discord-oauth-2",
            platform_username="newbie",
            display_name="Newbie",
            email="newbie@test.com",
        )
    )
    test_app.state.channel_oauth_client = fake_oauth_new

    start_anon = await async_client.get(
        "/api/channels/discord/oauth/start",
        params={"redirect_path": "/workspace"},
        follow_redirects=False,
    )
    assert start_anon.status_code == 302
    state_2 = parse_qs(urlparse(start_anon.headers["location"]).query)["state"][0]
    callback_anon = await async_client.get(
        "/api/channels/discord/oauth/callback",
        params={"code": "auth-code-2", "state": state_2},
        follow_redirects=False,
    )
    assert callback_anon.status_code == 302
    assert "set-cookie" not in callback_anon.headers
    callback_loc = urlparse(callback_anon.headers["location"])
    assert callback_loc.path == "/oauth/complete"
    pending_token = parse_qs(callback_loc.query)["token"][0]

    # Pending OAuth token must NEVER work as a Bearer JWT or claim token
    assert (
        await async_client.get(
            "/api/me",
            headers={"Authorization": f"Bearer {pending_token}"},
        )
    ).status_code == 401
    assert (
        await async_client.get(
            "/api/identities/claim",
            params={"token": pending_token[:200]},
        )
    ).status_code == 400

    # Inspect pending token
    inspected = await async_client.get(
        "/api/identities/oauth/pending",
        params={"token": pending_token},
    )
    assert inspected.status_code == 200
    assert inspected.headers["cache-control"] == "no-store"
    assert inspected.headers["referrer-policy"] == "no-referrer"
    assert inspected.json()["platform"] == "discord"
    assert inspected.json()["platform_username"] == "newbie"
    assert inspected.json()["suggested_name"] == "Newbie"
    assert inspected.json()["suggested_email"] == "newbie@test.com"
    assert inspected.json()["email_exists"] is False
    assert inspected.json()["already_linked"] is False
    assert inspected.json()["redirect_path"] == "/workspace"

    # Attempting to register with an existing user's email returns 409 without consuming the token
    collision_resp = await async_client.post(
        "/api/identities/oauth/complete",
        json={
            "token": pending_token,
            "email": "member@test.com",
            "name": "Newbie",
        },
    )
    assert collision_resp.status_code == 409
    assert collision_resp.json()["code"] == "auth_email_taken"

    # Complete registration without password and with valid admin_token
    completed = await async_client.post(
        "/api/identities/oauth/complete",
        json={
            "token": pending_token,
            "email": "newbie-custom@test.com",
            "name": "Newbie",
            "admin_token": "dev-admin-token",
        },
    )
    assert completed.status_code == 201
    assert "set-cookie" in completed.headers
    assert completed.json()["user"]["email"] == "newbie-custom@test.com"
    assert completed.json()["user"]["is_admin"] is True
    assert completed.json()["redirect_path"] == "/workspace"

    async with AsyncSession(pg_engine) as db:
        linked = await db.scalar(
            select(UserPlatformIdentity).where(
                UserPlatformIdentity.platform_user_id == "discord-oauth-2"
            )
        )
        created_user = (
            await db.get(User, linked.user_id) if linked is not None else None
        )
    assert linked is not None
    assert created_user is not None and created_user.name == "Newbie"

    # Pending token cannot be replayed once consumed
    replay_complete = await async_client.post(
        "/api/identities/oauth/complete",
        json={
            "token": pending_token,
            "email": "replay@test.com",
            "name": "Replay",
        },
    )
    assert replay_complete.status_code == 400
    assert replay_complete.json()["code"] == "identity_link_invalid"

    # 4. Situation C with email collision -> user signs into existing account and links directly
    await register_user_fn(email="existing-other@test.com", name="Existing Other")
    await async_client.post("/api/auth/logout")
    test_app.state.channel_oauth_client = _FakeOAuthClient(
        ChannelOAuthProfile(
            platform_user_id="discord-oauth-3",
            platform_username="existing_dc",
            display_name="Existing DC",
            email="existing-other@test.com",
        )
    )
    start_c2 = await async_client.get(
        "/api/channels/discord/oauth/start",
        params={"redirect_path": "/chat"},
        follow_redirects=False,
    )
    state_c2 = parse_qs(urlparse(start_c2.headers["location"]).query)["state"][0]
    callback_c2 = await async_client.get(
        "/api/channels/discord/oauth/callback",
        params={"code": "auth-code-c2", "state": state_c2},
        follow_redirects=False,
    )
    assert callback_c2.status_code == 302
    pending_token_2 = parse_qs(urlparse(callback_c2.headers["location"]).query)["token"][0]

    inspect_c2 = await async_client.get(
        "/api/identities/oauth/pending",
        params={"token": pending_token_2},
    )
    assert inspect_c2.status_code == 200
    assert inspect_c2.json()["email_exists"] is True
    assert inspect_c2.json()["suggested_email"] == "existing-other@test.com"

    # Sign in as existing-other@test.com and link pending token
    await login_fn("existing-other@test.com")
    link_resp = await async_client.post(
        "/api/identities/oauth/link",
        json={"token": pending_token_2},
    )
    assert link_resp.status_code == 200
    assert link_resp.json()["identity"]["platform_user_id"] == "discord-oauth-3"
    assert link_resp.json()["redirect_path"] == "/chat"

    replay_link = await async_client.post(
        "/api/identities/oauth/link",
        json={"token": pending_token_2},
    )
    assert replay_link.status_code == 400
    assert replay_link.json()["code"] == "identity_link_invalid"


async def test_strict_unlinked_gate_channels_rate_limit_and_no_public_token_leak(
    pg_engine: AsyncEngine,
) -> None:
    discord_gen = uuid4()
    slack_gen = uuid4()
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        from openctopus_server.db.models import SlackConfig

        db.add(
            DiscordConfig(
                id=SINGLETON_BOT_ROW_ID,
                bot_token="secret",
                application_id="discord-app",
                bot_user_id="bot-discord",
                bot_display_name="OvO",
                binding_generation=discord_gen,
            )
        )
        db.add(
            SlackConfig(
                id=SINGLETON_BOT_ROW_ID,
                bot_token="xoxb-secret",
                app_token="xapp-secret",
                team_id="slack-team",
                bot_user_id="bot-slack",
                bot_display_name="OvO",
                binding_generation=slack_gen,
            )
        )
        await db.commit()

    runtime = _IngressRuntime()
    policy = _PolicyDelivery()
    ingress = ChannelIngress(
        pg_engine,
        runtime,
        is_current_runtime=_true,
        policy_delivery=policy,
    )

    # 1. Discord public group WITHOUT OAuth: must NEVER include ?token=
    r1 = await ingress.accept_external(
        event=_discord_event(
            binding_generation=discord_gen,
            platform="discord",
            chat_id="discord-group-1",
            conversation_kind="group",
            sender_id="unlinked-alice",
            source_message_id="g1",
            explicitly_mentions_bot=True,
            attachments=(
                ExternalAttachmentDescriptor(
                    source_id="att-1",
                    filename="secret.txt",
                    content_type="text/plain",
                    size=10,
                ),
            ),
        )
    )
    assert r1.disposition == "unlinked_rejected"
    assert len(policy.notices) == 1
    assert policy.notices[0].chat_id == "discord-group-1"
    assert "?token=" not in policy.notices[0].content
    assert "私信 @OvO" in policy.notices[0].content

    # 2. Second message in the SAME chat within 5 minutes is rate-limited (no 2nd notice)
    r2 = await ingress.accept_external(
        event=_discord_event(
            binding_generation=discord_gen,
            platform="discord",
            chat_id="discord-group-1",
            conversation_kind="group",
            sender_id="unlinked-alice",
            source_message_id="g2",
            explicitly_mentions_bot=True,
        )
    )
    assert r2.disposition == "unlinked_rejected"
    assert len(policy.notices) == 1

    # 3. Same user in DM immediately gets a DM claim link (?token=...)
    r3 = await ingress.accept_external(
        event=_discord_event(
            binding_generation=discord_gen,
            platform="discord",
            chat_id="dm-alice",
            conversation_kind="dm",
            sender_id="unlinked-alice",
            source_message_id="dm1",
        )
    )
    assert r3.disposition == "unlinked_rejected"
    assert len(policy.notices) == 2
    assert policy.notices[1].chat_id == "dm-alice"
    assert "/link?token=" in policy.notices[1].content

    # 4. Slack public group without OAuth must also never leak ?token= publicly
    r4 = await ingress.accept_external(
        event=_discord_event(
            binding_generation=slack_gen,
            platform="slack",
            chat_id="slack-group-1",
            conversation_kind="group",
            sender_id="slack-unlinked-bob",
            source_message_id="sl-g1",
            explicitly_mentions_bot=True,
        )
    )
    assert r4.disposition == "unlinked_rejected"
    assert len(policy.notices) == 3
    assert policy.notices[2].chat_id == "slack-group-1"
    assert "?token=" not in policy.notices[2].content
    assert "私信 @OvO" in policy.notices[2].content

    # Zero sessions, zero pending messages, zero turn runs created; only receipts recorded
    assert runtime.scheduled == []
    async with AsyncSession(pg_engine) as db:
        assert len((await db.scalars(select(Session))).all()) == 0
        assert len((await db.scalars(select(PendingMessage))).all()) == 0
        assert len((await db.scalars(select(TurnRun))).all()) == 0
        receipts = list((await db.scalars(select(ChannelMessageReceipt))).all())
        assert len(receipts) == 4
        assert all(r.disposition == "unlinked_rejected" and r.user_id is None for r in receipts)


async def _true(**_kw: object) -> bool:
    return True
