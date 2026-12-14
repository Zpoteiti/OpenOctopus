from __future__ import annotations

import hashlib
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from pydantic_ai_harness.memory import MemoryConflictError, MemoryFile, MemoryMutation
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.automations.cron import CronScheduler
from openctopus_server.automations.dream import DreamService
from openctopus_server.automations.heartbeat import (
    HeartbeatDecision,
    HeartbeatEvaluation,
    HeartbeatPhaseTwoRequest,
    HeartbeatPulse,
)
from openctopus_server.channels.ingress import ChannelIngress
from openctopus_server.channels.types import ChannelEvent
from openctopus_server.chat.device_snapshot import load_owner_device_snapshot
from openctopus_server.chat.memory import channel_memory_path, memory_path
from openctopus_server.chat.prompt import build_system_prompt
from openctopus_server.db.models import (
    ChannelBinding,
    ChannelMembership,
    CronJob,
    Device,
    DeviceGrant,
    DiscordConfig,
    McpConnection,
    McpConnectionGrant,
    Message,
    PendingMessage,
    Session,
    TurnRun,
    User,
    UserPlatformIdentity,
    Workspace,
    WorkspaceGrant,
)
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import WorkspaceError
from openctopus_server.mcp.connections import ConnectionManager
from openctopus_server.provider.jev import JevChoiceAnswer
from openctopus_server.provider.runtime import ProviderResult
from openctopus_server.services import channel_bindings
from openctopus_server.services import sessions as session_service
from openctopus_server.services.channels import SINGLETON_BOT_ROW_ID
from openctopus_server.services.devices import token_digest
from openctopus_server.services.heartbeat import publish_heartbeat_phase_two
from openctopus_server.services.messages import (
    promote_pending_for_turn,
    reserve_pending_turn,
)
from openctopus_server.tools.base import ToolContext
from openctopus_server.tools.cron import CronTool
from openctopus_server.workspace.resolver import (
    WorkspacePathResolver,
    WorkspaceResolutionScope,
)


class _StubIngressRuntime:
    def __init__(self) -> None:
        self.runner_instance_id = uuid4()
        self.scheduled: list[Any] = []

    @asynccontextmanager
    async def session_operation(self, session_id: UUID):
        del session_id
        yield

    async def schedule(self, accepted: Any) -> None:
        self.scheduled.append(accepted)


async def _always_current_runtime(**_: Any) -> bool:
    return True


async def _seed_discord_bot(db: AsyncSession) -> UUID:
    generation = uuid4()
    existing = await db.get(DiscordConfig, SINGLETON_BOT_ROW_ID)
    if existing is None:
        db.add(
            DiscordConfig(
                id=SINGLETON_BOT_ROW_ID,
                application_id="bot-app-1",
                bot_user_id="bot-user-1",
                bot_token="token",
                binding_generation=generation,
            )
        )
    else:
        existing.application_id = "bot-app-1"
        existing.bot_user_id = "bot-user-1"
        existing.binding_generation = generation
    await db.commit()
    return generation


async def _seed_user(
    db: AsyncSession,
    *,
    name: str,
    email: str,
    is_admin: bool = False,
) -> User:
    user = User(
        id=uuid4(),
        name=name,
        email=email,
        password_hash="x",
        is_admin=is_admin,
        timezone="UTC",
    )
    db.add(user)
    await db.flush()
    return user


async def _link_identity(
    db: AsyncSession,
    *,
    user_id: UUID,
    platform: str,
    platform_user_id: str,
    dm_chat_id: str | None = None,
) -> None:
    db.add(
        UserPlatformIdentity(
            id=uuid4(),
            user_id=user_id,
            platform=platform,
            platform_user_id=platform_user_id,
            platform_username=platform_user_id,
            dm_chat_id=dm_chat_id,
        )
    )
    await db.flush()


class _FakeMemoryStore:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.writes: list[tuple[str, bytes]] = []

    def _etag(self, data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    async def read(self, path: str, *, max_chars: int = 65_536) -> MemoryFile | None:
        raw = self.files.get(path)
        if raw is None:
            return None
        content = raw.decode("utf-8")
        return MemoryFile(
            content[:max_chars],
            self._etag(raw),
            None,
            len(content) > max_chars,
        )

    async def write(
        self,
        path: str,
        content: str,
        *,
        expected_version: str | None = None,
        operation: Any = None,
    ) -> MemoryMutation:
        del operation
        current = self.files.get(path)
        current_version = self._etag(current) if current is not None else ""
        if expected_version not in (None, "", current_version) and current is not None:
            raise MemoryConflictError("changed")
        encoded = content.encode("utf-8")
        self.files[path] = encoded
        self.writes.append((path, encoded))
        return MemoryMutation(self._etag(encoded), current is None, True)


class _AlwaysRunGate:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def status(self) -> Any:
        return SimpleNamespace(state="unchecked")

    async def evaluate(self, *, state: dict[str, Any], questions: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(state)
        return {
            key: JevChoiceAnswer(
                type="choice",
                choice="run",
                probabilities={"run": 1.0, "skip": 0.0},
                confidence=1.0,
            )
            for key in questions
        }


class _AppendWriter:
    def __init__(self, line: str) -> None:
        self.line = line
        self.calls: list[dict[str, Any]] = []

    async def propose_memory_update(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tool: dict[str, Any],
    ) -> ProviderResult:
        del tool
        state = json.loads(messages[0]["content"][0]["text"])
        self.calls.append({"system": system, "state": state})
        source_id = state["conversations"][0]["id"]
        return ProviderResult(
            content=[
                {
                    "type": "tool_use",
                    "id": "call-1",
                    "name": "propose_memory_update",
                    "input": {
                        "edits": [],
                        "append": self.line,
                        "append_source_ids": [source_id],
                    },
                }
            ],
            fingerprint="mock",
        )


@pytest.mark.asyncio
async def test_shared_channel_ingress_non_batching_and_binding_backfill(pg_engine) -> None:
    runtime = _StubIngressRuntime()
    ingress = ChannelIngress(
        pg_engine,
        runtime,
        is_current_runtime=_always_current_runtime,
    )

    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        generation = await _seed_discord_bot(db)
        alice = await _seed_user(db, name="Alice", email="alice-chan@example.com")
        bob = await _seed_user(db, name="Bob", email="bob-chan@example.com")
        await _link_identity(
            db, user_id=alice.id, platform="discord", platform_user_id="discord-alice"
        )
        await _link_identity(
            db, user_id=bob.id, platform="discord", platform_user_id="discord-bob"
        )
        await db.commit()

    # 1. Alice & Bob speak in the same Discord group BEFORE a ChannelBinding exists.
    ev_group_alice = ChannelEvent(
        platform="discord",
        binding_generation=generation,
        runtime_generation=uuid4(),
        source_message_id="msg-g-1",
        chat_id="guild-channel-1",
        conversation_kind="group",
        sender_id="discord-alice",
        sender_display_name="Alice",
        sender_kind="human",
        explicitly_mentions_bot=True,
        text="hello from alice",
        attachments=(),
        conversation_label="#backend",
    )
    ev_group_bob = ChannelEvent(
        platform="discord",
        binding_generation=generation,
        runtime_generation=uuid4(),
        source_message_id="msg-g-2",
        chat_id="guild-channel-1",
        conversation_kind="group",
        sender_id="discord-bob",
        sender_display_name="Bob",
        sender_kind="human",
        explicitly_mentions_bot=True,
        text="hello from bob",
        attachments=(),
        conversation_label="#backend",
    )
    res_a = await ingress.accept_external(event=ev_group_alice)
    res_b = await ingress.accept_external(event=ev_group_bob)
    assert res_a.disposition == "accepted"
    assert res_b.disposition == "accepted"
    assert res_a.session_id is not None
    assert res_a.session_id == res_b.session_id

    shared_session_id = res_a.session_id
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        shared_session = await db.get(Session, shared_session_id)
        assert shared_session is not None
        assert shared_session.scope == "channel"
        assert shared_session.user_id is None
        assert shared_session.channel_binding_id is None

        # Alice's message started Turn 1; Bob's message was queued as Pending (NOT batched with Alice).
        runs = list(
            (
                await db.scalars(
                    select(TurnRun)
                    .where(TurnRun.session_id == shared_session_id)
                    .order_by(TurnRun.started_at)
                )
            ).all()
        )
        assert len(runs) == 1
        assert runs[0].invoker_user_id == alice.id
        assert runs[0].input_message_ids == [str(res_a.message_id)]

        # Complete Alice's turn, then enqueue another Alice message + Bob message -> must NOT batch across invokers.
        await promote_pending_for_turn(
            db,
            turn=runtime.scheduled[0].turn,
        )
        run1 = await db.get(TurnRun, runs[0].id)
        assert run1 is not None
        run1.status = "completed"
        await db.commit()

        # Now Bob's pending message is at head; add a second message from Alice behind Bob.
        db.add(
            PendingMessage(
                id=uuid4(),
                session_id=shared_session_id,
                user_id=alice.id,
                session_key=shared_session.session_key,
                content=[{"type": "text", "text": "alice follow-up"}],
                attachment_refs=[],
                sender_id="discord-alice",
                sender_display_name="Alice",
                sender_classification="owner",
                ingress_tool_profile="owner_full",
                source_message_id="msg-g-3",
                channel_binding_generation=generation,
                channel_context=[],
                received_at=datetime.now(UTC) + timedelta(seconds=1),
            )
        )
        await db.commit()

        next_turn = await reserve_pending_turn(
            db,
            session_id=shared_session_id,
            runner_instance_id=runtime.runner_instance_id,
        )
        assert next_turn is not None
        assert next_turn.invoker_user_id == bob.id
        assert next_turn.message_ids == (res_b.message_id,)

    # 2. Creating a ChannelBinding backfills Session.channel_binding_id.
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        binding_view = await channel_bindings.create_binding(
            db,
            platform="discord",
            chat_id="guild-channel-1",
            display_name="#backend",
            created_by=alice.id,
        )
        shared_session = await db.get(Session, shared_session_id)
        assert shared_session is not None
        assert shared_session.channel_binding_id == binding_view.id

    # 3. DMs stay separate personal sessions.
    ev_dm_alice = ChannelEvent(
        platform="discord",
        binding_generation=generation,
        runtime_generation=uuid4(),
        source_message_id="msg-dm-1",
        chat_id="dm-alice",
        conversation_kind="dm",
        sender_id="discord-alice",
        sender_display_name="Alice",
        sender_kind="human",
        explicitly_mentions_bot=False,
        text="private dm",
        attachments=(),
    )
    res_dm = await ingress.accept_external(event=ev_dm_alice)
    assert res_dm.disposition == "accepted"
    assert res_dm.session_id is not None
    assert res_dm.session_id != shared_session_id
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        dm_session = await db.get(Session, res_dm.session_id)
        assert dm_session is not None
        assert dm_session.scope == "personal"
        assert dm_session.user_id == alice.id


@pytest.mark.asyncio
async def test_channel_session_personal_resource_isolation_and_toggle(pg_engine) -> None:
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        alice = await _seed_user(db, name="Alice", email="alice-iso@example.com", is_admin=True)
        bob = await _seed_user(db, name="Bob", email="bob-iso@example.com")
        await _link_identity(
            db,
            user_id=alice.id,
            platform="discord",
            platform_user_id="d-alice",
            dm_chat_id="dm-alice-secret",
        )

        # Channel binding + memberships
        binding = ChannelBinding(
            id=uuid4(),
            platform="discord",
            chat_id="chan-iso",
            display_name="#ops",
            created_by=alice.id,
        )
        db.add(binding)
        await db.flush()
        db.add(ChannelMembership(channel_binding_id=binding.id, user_id=alice.id, source="manual"))
        db.add(ChannelMembership(channel_binding_id=binding.id, user_id=bob.id, source="manual"))

        # Workspaces: one granted to channel (default), one ungranted private shared ws
        channel_ws = Workspace(
            id=uuid4(),
            owner_id=alice.id,
            name="team-ops",
            suffix="11112222",
            quota_bytes=1024 * 1024,
        )
        private_ws = Workspace(
            id=uuid4(),
            owner_id=alice.id,
            name="alice-secret",
            suffix="33334444",
            quota_bytes=1024 * 1024,
        )
        db.add_all([channel_ws, private_ws])
        await db.flush()
        db.add(
            WorkspaceGrant(
                workspace_id=channel_ws.id,
                subject_kind="channel",
                subject_id=binding.id,
                role="viewer",
                granted_by=alice.id,
            )
        )
        binding.default_workspace_id = channel_ws.id

        # Devices: one granted to channel (viewer), one Alice private laptop
        shared_dev = Device(
            id=uuid4(),
            user_id=alice.id,
            name="staging-box",
            token_hash=token_digest("dev-token-shared"),
            token_hint="dev...1",
            workspace_path="/srv/app",
        )
        private_dev = Device(
            id=uuid4(),
            user_id=alice.id,
            name="alice-laptop",
            token_hash=token_digest("dev-token-private"),
            token_hint="dev...2",
            workspace_path="/home/alice",
        )
        db.add_all([shared_dev, private_dev])
        await db.flush()
        db.add(
            DeviceGrant(
                device_id=shared_dev.id,
                subject_kind="channel",
                subject_id=binding.id,
                role="viewer",
                granted_by=alice.id,
            )
        )

        # Server MCP connections: 1 personal, 1 shared-channel-granted, 1 shared-ungranted
        personal_mcp = McpConnection(
            id=uuid4(),
            name="alice_personal_mcp",
            enabled=True,
            definition={
                "config": {
                    "name": "alice_personal_mcp",
                    "transport": "streamable_http",
                    "url": "https://p.example/mcp",
                },
                "auth": {"method": "none", "ownership": "personal"},
            },
        )
        channel_mcp = McpConnection(
            id=uuid4(),
            name="team_shared_mcp",
            enabled=True,
            definition={
                "config": {
                    "name": "team_shared_mcp",
                    "transport": "streamable_http",
                    "url": "https://t.example/mcp",
                },
                "auth": {"method": "none", "ownership": "shared"},
            },
        )
        other_shared_mcp = McpConnection(
            id=uuid4(),
            name="admin_only_mcp",
            enabled=True,
            definition={
                "config": {
                    "name": "admin_only_mcp",
                    "transport": "streamable_http",
                    "url": "https://a.example/mcp",
                },
                "auth": {"method": "none", "ownership": "shared"},
            },
        )
        db.add_all([personal_mcp, channel_mcp, other_shared_mcp])
        await db.flush()
        db.add(
            McpConnectionGrant(
                connection_id=channel_mcp.id,
                subject_kind="channel",
                subject_id=binding.id,
                granted_by=alice.id,
            )
        )

        # Shared channel session
        chan_session = Session(
            id=uuid4(),
            scope="channel",
            user_id=None,
            channel_binding_id=binding.id,
            session_key="discord:bot-app-1:chan-iso",
            channel="discord",
            chat_id="chan-iso",
            title="#ops",
        )
        db.add(chan_session)
        await db.commit()

        # Default allow_personal_resources is False for both Alice and Bob
        assert await session_service.get_session_allow_personal_resources(
            db, session_id=chan_session.id, user_id=alice.id
        ) is False
        assert await session_service.get_session_allow_personal_resources(
            db, session_id=chan_session.id, user_id=bob.id
        ) is False

        # Devices when allow_personal_resources=False:
        # Alice sees ONLY staging-box (retaining owner role); Bob sees ONLY staging-box (viewer role).
        alice_devs_off = await load_owner_device_snapshot(
            db,
            user_id=alice.id,
            current_channel_binding_id=binding.id,
            allow_personal_resources=False,
        )
        assert [(d.name, d.role) for d in alice_devs_off] == [("staging-box", "owner")]
        bob_devs_off = await load_owner_device_snapshot(
            db,
            user_id=bob.id,
            current_channel_binding_id=binding.id,
            allow_personal_resources=False,
        )
        assert [(d.name, d.role) for d in bob_devs_off] == [("staging-box", "viewer")]

        # Workspace resolver when allow_personal_resources=False:
        resolver = WorkspacePathResolver()
        scope_off = WorkspaceResolutionScope(
            allow_personal_resources=False,
            channel_binding_id=binding.id,
            default_workspace_id=channel_ws.id,
        )
        # Relative path resolves to default channel workspace
        rel = await resolver.resolve(db, user_id=bob.id, path="runbook.md", scope=scope_off)
        assert rel.target.id == channel_ws.id
        assert rel.role == "viewer"
        assert rel.workspace_ref == "team-ops@11112222"

        # ~, ~/..., /{user_id}/..., and ungranted shared workspace are all blocked!
        for blocked_path in ("~", "~/secret.txt", f"/{alice.id}/secret.txt", "/alice-secret@33334444/x.txt"):
            with pytest.raises(WorkspaceError) as exc_info:
                await resolver.resolve(db, user_id=alice.id, path=blocked_path, scope=scope_off)
            assert exc_info.value.code is ErrorCode.WORKSPACE_NOT_FOUND

        # Server MCP resolution when allow_personal_resources=False:
        conn_mgr = ConnectionManager(pg_engine, SimpleNamespace())  # type: ignore[arg-type]
        assert await conn_mgr.resolve(personal_mcp.id, alice.id, chan_session.id) is None
        assert await conn_mgr.resolve(other_shared_mcp.id, alice.id, chan_session.id) is None
        assert await conn_mgr.resolve(channel_mcp.id, alice.id, chan_session.id) is not None
        assert await conn_mgr.resolve(channel_mcp.id, bob.id, chan_session.id) is not None

        # Fake prompt workspace service that has a personal SOUL.md — MUST NEVER be loaded in channel sessions!
        class _PromptWs:
            async def read_personal_for_prompt(self, *, user_id: UUID, path: str, **_: Any) -> bytes:
                if path == "SOUL.md":
                    return b"ALICE SECRET PERSONAL SOUL"
                raise WorkspaceError(ErrorCode.WORKSPACE_NOT_FOUND, "missing")

            async def list_personal_for_prompt(self, **_: Any) -> Any:
                raise WorkspaceError(ErrorCode.WORKSPACE_NOT_FOUND, "missing")

        prompt_off = await build_system_prompt(
            db,
            session=chan_session,
            user=alice,
            workspace_service=_PromptWs(),
            allow_personal_resources=False,
            channel_binding_id=binding.id,
            default_workspace_id=channel_ws.id,
            default_workspace_ref="team-ops@11112222",
        )
        assert "ALICE SECRET PERSONAL SOUL" not in prompt_off
        assert "dm-alice-secret" not in prompt_off
        assert f"/{alice.id}/" not in prompt_off
        assert "/team-ops@11112222/" in prompt_off
        assert "alice-laptop" not in prompt_off
        assert "staging-box" in prompt_off

        # Now toggle allow_personal_resources=True for Alice ONLY
        await session_service.set_session_allow_personal_resources(
            db, session=chan_session, user_id=alice.id, allow=True
        )
        assert await session_service.get_session_allow_personal_resources(
            db, session_id=chan_session.id, user_id=alice.id
        ) is True
        assert await session_service.get_session_allow_personal_resources(
            db, session_id=chan_session.id, user_id=bob.id
        ) is False

        # Alice now sees her private laptop, private workspace, and personal MCP; Bob still does NOT.
        alice_devs_on = await load_owner_device_snapshot(
            db,
            user_id=alice.id,
            current_channel_binding_id=binding.id,
            allow_personal_resources=True,
        )
        assert {d.name for d in alice_devs_on} == {"staging-box", "alice-laptop"}

        scope_on = WorkspaceResolutionScope(
            allow_personal_resources=True,
            channel_binding_id=binding.id,
            default_workspace_id=channel_ws.id,
        )
        home_resolved = await resolver.resolve(db, user_id=alice.id, path="~/notes.md", scope=scope_on)
        assert home_resolved.target.kind == "personal"
        assert home_resolved.target.id == alice.id
        # Relative path still prefers channel default_workspace_id
        rel_on = await resolver.resolve(db, user_id=alice.id, path="runbook.md", scope=scope_on)
        assert rel_on.target.id == channel_ws.id

        assert await conn_mgr.resolve(personal_mcp.id, alice.id, chan_session.id) is not None
        assert await conn_mgr.resolve(personal_mcp.id, bob.id, chan_session.id) is None

        # Even with allow_personal_resources=True, personal SOUL.md NEVER leaks into channel prompt!
        prompt_on = await build_system_prompt(
            db,
            session=chan_session,
            user=alice,
            workspace_service=_PromptWs(),
            allow_personal_resources=True,
            channel_binding_id=binding.id,
            default_workspace_id=channel_ws.id,
            default_workspace_ref="team-ops@11112222",
        )
        assert "ALICE SECRET PERSONAL SOUL" not in prompt_on
        assert f"/{alice.id}/" in prompt_on


@pytest.mark.asyncio
async def test_channel_memory_dream_isolation_and_restore(pg_engine) -> None:
    now = datetime(2026, 10, 2, 1, 0, tzinfo=UTC)
    yesterday = now - timedelta(hours=10)
    store = _FakeMemoryStore()
    gate = _AlwaysRunGate()
    writer = _AppendWriter("- Team deploys on Tuesdays.")

    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        alice = await _seed_user(db, name="Alice", email="alice-dream@example.com")
        binding = ChannelBinding(
            id=uuid4(),
            platform="discord",
            chat_id="chan-dream",
            display_name="#releases",
            created_by=alice.id,
        )
        db.add(binding)
        await db.flush()

        # Put a message ONLY in the channel session (NO personal session messages).
        chan_session = Session(
            id=uuid4(),
            scope="channel",
            user_id=None,
            channel_binding_id=binding.id,
            session_key="discord:bot:chan-dream",
            channel="discord",
            chat_id="chan-dream",
            title="#releases",
            created_at=yesterday,
        )
        db.add(chan_session)
        await db.flush()
        db.add(
            Message(
                id=uuid4(),
                session_id=chan_session.id,
                invoker_user_id=alice.id,
                message_kind="human",
                sender_id="discord-alice",
                sender_display_name="Alice",
                sender_classification="owner",
                ingress_tool_profile="owner_full",
                content=[{"type": "text", "text": "We decided to deploy every Tuesday."}],
                delivery_refs=[],
                created_at=yesterday,
            )
        )
        await db.commit()

    dream = DreamService(engine=pg_engine, memory=store, jev=gate, writer=writer)  # type: ignore[arg-type]

    # Personal Dream MUST NOT see channel session messages!
    personal_run = await dream.process_user(alice.id, now=now)
    assert personal_run is None
    assert memory_path(alice.id) not in store.files

    # Channel Dream consolidates into channel/{binding_id}/main/MEMORY.md
    chan_run = await dream.process_channel(binding.id, now=now)
    assert chan_run is not None
    assert chan_run.status == "updated"
    assert chan_run.user_id is None
    assert chan_run.channel_binding_id == binding.id
    chan_path = channel_memory_path(binding.id)
    assert chan_path in store.files
    assert b"Team deploys on Tuesdays." in store.files[chan_path]

    # Restore reverts channel memory cleanly
    restored = await dream.restore_channel(binding.id, chan_run.id)
    assert restored.status == "restored"
    assert store.files[chan_path] == b""


@pytest.mark.asyncio
async def test_channel_cron_and_heartbeat_isolation(pg_engine) -> None:
    runtime = _StubIngressRuntime()
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        alice = await _seed_user(db, name="Alice", email="alice-cron@example.com")
        binding = ChannelBinding(
            id=uuid4(),
            platform="discord",
            chat_id="chan-cron",
            display_name="#alerts",
            created_by=alice.id,
        )
        ws = Workspace(
            id=uuid4(),
            owner_id=alice.id,
            name="alerts-ws",
            suffix="55556666",
            quota_bytes=1024 * 1024,
        )
        db.add_all([binding, ws])
        await db.flush()
        db.add(
            WorkspaceGrant(
                workspace_id=ws.id,
                subject_kind="channel",
                subject_id=binding.id,
                role="editor",
                granted_by=alice.id,
            )
        )
        binding.default_workspace_id = ws.id
        await db.commit()

    tool = CronTool(pg_engine)
    personal_ctx = ToolContext(user_id=alice.id, session_id=uuid4(), session_scope="personal")
    unbound_channel_ctx = ToolContext(
        user_id=alice.id,
        session_id=uuid4(),
        session_scope="channel",
        channel_binding_id=None,
    )
    bound_channel_ctx = ToolContext(
        user_id=alice.id,
        session_id=uuid4(),
        session_scope="channel",
        channel_binding_id=binding.id,
    )

    # Unbound channel refuses cron
    unbound_res = await tool.execute({"action": "list"}, unbound_channel_ctx)
    assert unbound_res.is_error
    assert unbound_res.code is ErrorCode.TOOL_NOT_ALLOWED

    # Create 1 personal cron job and 1 channel cron job
    p_add = await tool.execute(
        {"action": "add", "name": "personal-job", "message": "check personal", "every_seconds": 3600},
        personal_ctx,
    )
    assert not p_add.is_error
    p_job_id = json.loads(str(p_add.content))["job"]["id"]

    c_add = await tool.execute(
        {"action": "add", "name": "channel-job", "message": "check staging", "every_seconds": 3600},
        bound_channel_ctx,
    )
    assert not c_add.is_error
    c_job_id = UUID(json.loads(str(c_add.content))["job"]["id"])

    # Channel list sees ONLY channel-job; personal list sees ONLY personal-job
    c_list = json.loads(str((await tool.execute({"action": "list"}, bound_channel_ctx)).content))
    assert [item["name"] for item in c_list["items"]] == ["channel-job"]
    p_list = json.loads(str((await tool.execute({"action": "list"}, personal_ctx)).content))
    assert [item["name"] for item in p_list["items"]] == ["personal-job"]

    # Channel session cannot delete personal cron job
    c_del_personal = await tool.execute({"action": "remove", "job_id": p_job_id}, bound_channel_ctx)
    assert c_del_personal.is_error
    assert c_del_personal.code is ErrorCode.TOOL_CRON_JOB_NOT_FOUND

    # Firing channel cron job creates a scope='channel' Session with channel_binding_id set
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        job_row = await db.get(CronJob, c_job_id)
        assert job_row is not None
        assert job_row.channel_binding_id == binding.id
        fire_at = job_row.next_fire_at
    scheduler = CronScheduler(pg_engine, runtime)
    fired = await scheduler._fire_job(c_job_id, user_id=alice.id, now=fire_at)
    assert fired is True
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        cron_session = await db.get(Session, c_job_id)
        assert cron_session is not None
        assert cron_session.scope == "channel"
        assert cron_session.user_id is None
        assert cron_session.channel_binding_id == binding.id

    # Channel Heartbeat reads HEARTBEAT.md from default_workspace_id and fires a channel session
    heartbeat_doc = b"# Channel Heartbeat\n\n## Active Tasks\n- Check error rate\n"

    class _FakeHbWs:
        def __init__(self) -> None:
            self.seen_paths: list[str] = []

        async def stat(self, db: AsyncSession, *, user_id: UUID, path: str) -> Any:
            del db, user_id
            self.seen_paths.append(path)
            return SimpleNamespace(size=len(heartbeat_doc))

        async def read(self, db: AsyncSession, *, user_id: UUID, path: str, offset: int, length: int) -> bytes:
            del db, user_id, path, offset, length
            return heartbeat_doc

    class _FakeDecisionRuntime:
        async def evaluate_heartbeat_decision(self, **_: Any) -> HeartbeatEvaluation:
            return HeartbeatEvaluation(
                decision=HeartbeatDecision(action="run", tasks=("Check error rate",)),
                reason="ok",
            )

    published_requests: list[HeartbeatPhaseTwoRequest] = []

    async def _publish(req: HeartbeatPhaseTwoRequest) -> bool:
        published_requests.append(req)
        return await publish_heartbeat_phase_two(pg_engine, runtime, req)

    hb_ws = _FakeHbWs()
    pulse = HeartbeatPulse(
        engine=pg_engine,
        runtime=_FakeDecisionRuntime(),
        workspace_service=hb_ws,
        publish_phase_two=_publish,
    )
    await pulse._process_channel(binding.id, now=datetime(2026, 10, 2, 12, 0, tzinfo=UTC))
    assert hb_ws.seen_paths == ["/alerts-ws@55556666/HEARTBEAT.md"]
    assert len(published_requests) == 1
    assert published_requests[0].channel_binding_id == binding.id
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        hb_session = await db.get(Session, binding.id)
        assert hb_session is not None
        assert hb_session.scope == "channel"
        assert hb_session.user_id is None
        assert hb_session.channel_binding_id == binding.id


@pytest.mark.asyncio
async def test_session_and_channel_memory_rest_api_authorization(
    async_client,
    test_app,
    pg_engine,
    register_admin_fn,
    register_user_fn,
    login_fn,
) -> None:
    admin_data = await register_admin_fn()
    admin_id = UUID(admin_data["user"]["id"])
    member_data = await register_user_fn(email="member-api@example.com")
    member_id = UUID(member_data["user"]["id"])
    await register_user_fn(email="outsider-api@example.com")

    # Admin creates channel binding and adds Member
    await login_fn("admin@test.com")
    binding_resp = await async_client.post(
        "/api/channel-bindings",
        json={"platform": "discord", "chat_id": "api-chan-1", "display_name": "#eng"},
    )
    assert binding_resp.status_code == 201, binding_resp.text
    binding_id = UUID(binding_resp.json()["id"])

    add_mem = await async_client.put(
        f"/api/channel-bindings/{binding_id}/members/{member_id}",
    )
    assert add_mem.status_code == 200

    # Create a channel session linked to this binding with one message
    chan_session_id = uuid4()
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        db.add(
            Session(
                id=chan_session_id,
                scope="channel",
                user_id=None,
                channel_binding_id=binding_id,
                session_key="discord:bot:api-chan-1",
                channel="discord",
                chat_id="api-chan-1",
                title="#eng",
            )
        )
        await db.flush()
        db.add(
            Message(
                id=uuid4(),
                session_id=chan_session_id,
                invoker_user_id=member_id,
                message_kind="human",
                sender_id="discord-member",
                sender_display_name="Member",
                sender_classification="owner",
                ingress_tool_profile="owner_full",
                content=[{"type": "text", "text": "status?"}],
                delivery_refs=[],
            )
        )
        await db.commit()

    # Member sees the channel session with can_manage=False, allow_personal_resources=False
    await login_fn("member-api@example.com")
    member_sessions = (await async_client.get("/api/sessions")).json()
    found_member = next(s for s in member_sessions if s["id"] == str(chan_session_id))
    assert found_member["scope"] == "channel"
    assert found_member["user_id"] is None
    assert found_member["can_manage"] is False
    assert found_member["allow_personal_resources"] is False

    # Member CAN read messages and toggle their own allow_personal_resources
    assert (await async_client.get(f"/api/sessions/{chan_session_id}/messages")).status_code == 200
    toggle_resp = await async_client.put(
        f"/api/sessions/{chan_session_id}/settings",
        json={"allow_personal_resources": True},
    )
    assert toggle_resp.status_code == 200
    assert toggle_resp.json() == {
        "session_id": str(chan_session_id),
        "allow_personal_resources": True,
    }

    # Member CANNOT rename or delete the shared channel session (404)
    assert (
        await async_client.patch(
            f"/api/sessions/{chan_session_id}",
            json={"title": "hijacked"},
        )
    ).status_code == 404
    assert (await async_client.delete(f"/api/sessions/{chan_session_id}")).status_code == 404

    # Outsider does NOT see it and gets 404 on messages & settings
    await login_fn("outsider-api@example.com")
    outsider_sessions = (await async_client.get("/api/sessions")).json()
    assert all(s["id"] != str(chan_session_id) for s in outsider_sessions)
    assert (await async_client.get(f"/api/sessions/{chan_session_id}/messages")).status_code == 404
    assert (
        await async_client.put(
            f"/api/sessions/{chan_session_id}/settings",
            json={"allow_personal_resources": True},
        )
    ).status_code == 404
    assert (
        await async_client.get(f"/api/channel-bindings/{binding_id}/memory/MEMORY.md")
    ).status_code == 404
    assert (
        await async_client.get(f"/api/channel-bindings/{binding_id}/dream")
    ).status_code == 404

    # Admin sees can_manage=True, allow_personal_resources=False, and CAN rename & write channel memory
    await login_fn("admin@test.com")
    admin_sessions = (await async_client.get("/api/sessions")).json()
    found_admin = next(s for s in admin_sessions if s["id"] == str(chan_session_id))
    assert found_admin["can_manage"] is True
    assert found_admin["allow_personal_resources"] is False

    rename_resp = await async_client.patch(
        f"/api/sessions/{chan_session_id}",
        json={"title": "#eng-renamed"},
    )
    assert rename_resp.status_code == 200
    assert rename_resp.json()["title"] == "#eng-renamed"

    del admin_id, test_app
    write_mem = await async_client.put(
        f"/api/channel-bindings/{binding_id}/memory/MEMORY.md",
        json={"content": "# Eng Notes\nUse uv.", "expected_version": None},
    )
    assert write_mem.status_code == 200, write_mem.text
    version = write_mem.json()["version"]
    assert version is not None

    # Member can read/list channel memory & dream, but cannot write channel memory (403)
    await login_fn("member-api@example.com")
    member_read = await async_client.get(
        f"/api/channel-bindings/{binding_id}/memory/MEMORY.md",
    )
    assert member_read.status_code == 200
    assert "Use uv." in member_read.json()["content"]

    member_list = await async_client.get(f"/api/channel-bindings/{binding_id}/memory")
    assert member_list.status_code == 200
    assert "MEMORY.md" in member_list.json()["paths"]

    assert (
        await async_client.put(
            f"/api/channel-bindings/{binding_id}/memory/MEMORY.md",
            json={"content": "hacked", "expected_version": version},
        )
    ).status_code == 403

    assert (
        await async_client.get(f"/api/channel-bindings/{binding_id}/dream")
    ).status_code == 200
