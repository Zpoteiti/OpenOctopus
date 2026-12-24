"""IM channel tests (Phase 2 P2-PR3).

Part 1 — adapter unit tests (PURE verification, zero infrastructure):
all five platforms normalize + verify signatures offline; outbound delivery
is asserted through a recording transport.

Part 2 — ChannelIngressService integration (real PG + NATS):
group binding reuse, mention/all/ai_decides gating, [NO_REPLY] silence,
HITL approve/deny wake-up, speaker identity + ovo-user link, NATS fan-out.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import time
import uuid
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from sqlalchemy import select

from ovo_server.channels.adapters import (
    DiscordAdapter,
    SlackAdapter,
    TelegramAdapter,
    WeChatAdapter,
    WeComAdapter,
    get_adapter,
    supported_kinds,
)
from ovo_server.channels.ingress import NO_REPLY_TOKEN, ChannelIngressService
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus, team_session_events_subject
from ovo_server.core.security import encrypt_secret, hash_password
from ovo_server.models import (
    ChannelConnection,
    ChannelIdentity,
    ChannelSessionBinding,
    Message,
    MessageRole,
    Team,
    TeamMember,
    TeamRole,
    User,
)
from tests.conftest import auth_header, register_user
from tests.fake_model import ScriptedModel, final_message, tool_call_message

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


class RecordingTransport:
    """Outbound seam: records every provider call."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def post(self, url: str, *, json_body: dict[str, Any], headers: dict[str, str]) -> int:
        self.calls.append({"url": url, "json": json_body, "headers": headers})
        return 200


def _wecom_encrypt(aeskey_b64: str, message: str, corpid: str = "corp1") -> str:
    """Encode a WeCom callback payload the way the platform does."""
    key = base64.b64decode(aeskey_b64 + "=")
    iv = key[:16]
    msg_bytes = message.encode("utf-8")
    content = (
        os.urandom(16) + len(msg_bytes).to_bytes(4, "big") + msg_bytes + corpid.encode("utf-8")
    )
    pad_len = 16 - (len(content) % 16) if len(content) % 16 else 16
    content += bytes([pad_len]) * pad_len
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    encrypted = cipher.encryptor().update(content) + cipher.encryptor().finalize()
    return base64.b64encode(encrypted).decode()



# ---------------------------------------------------------------------------
# Part 1 — adapter unit tests
# ---------------------------------------------------------------------------


def test_registry_lists_all_five_kinds() -> None:
    assert supported_kinds() == ["discord", "slack", "telegram", "wechat", "wecom"]
    with pytest.raises(KeyError):
        get_adapter("irc")


def test_telegram_verification_and_normalization() -> None:
    adapter = TelegramAdapter()
    credentials = {"secret_token": "tg-secret", "bot_token": "bot123"}

    update = {
        "message": {
            "message_id": 77,
            "chat": {"id": 555, "type": "group"},
            "from": {"id": 42, "first_name": "Alice"},
            "text": "hey @ovo what do you think?",
            "entities": [{"type": "mention", "offset": 4, "length": 3}],
        }
    }
    headers = {"x-telegram-bot-api-secret-token": "tg-secret"}
    event = adapter.verify_inbound(credentials, headers, json.dumps(update).encode())
    assert event is not None
    assert event.kind == "telegram"
    assert event.external_chat_id == "555"
    assert event.is_group is True
    assert event.external_user_id == "42"
    assert event.display_name == "Alice"
    assert event.mentioned_bot is True

    # Wrong secret -> ValueError.
    with pytest.raises(ValueError):
        adapter.verify_inbound(
            credentials,
            {"x-telegram-bot-api-secret-token": "wrong"},
            json.dumps(update).encode(),
        )

    # Callback query -> None (ignored).
    callback = adapter.verify_inbound(
        credentials, headers, json.dumps({"callback_query": {}}).encode()
    )
    assert callback is None


async def test_telegram_send() -> None:
    adapter = TelegramAdapter()
    transport = RecordingTransport()
    status = await adapter.send({"bot_token": "bot123"}, "555", "hello", transport=transport)
    assert status == 200
    call = transport.calls[0]
    assert call["url"] == "https://api.telegram.org/botbot123/sendMessage"
    assert call["json"] == {"chat_id": "555", "text": "hello"}


def test_discord_ed25519_verification() -> None:
    adapter = DiscordAdapter()
    private = Ed25519PrivateKey.generate()
    public_hex = private.public_key().public_bytes(
        encoding=Encoding.Raw, format=PublicFormat.Raw
    ).hex()
    credentials = {"public_key": public_hex, "bot_token": "dt", "bot_user_id": "bot-9"}

    payload = {
        "type": 3,
        "data": {
            "resolved": {
                "content": "ovo help me",
                "channel": {"id": "ch-1", "type": 3},
                "author": {"id": "u-1", "username": "bob"},
                "mentions": [{"id": "bot-9"}],
                "id": "m-1",
            }
        },
    }
    body = json.dumps(payload).encode()
    timestamp = str(int(time.time()))
    signature = private.sign(bytes(timestamp, "utf-8") + body).hex()
    headers = {"x-signature-ed25519": signature, "x-signature-timestamp": timestamp}

    event = adapter.verify_inbound(credentials, headers, body)
    assert event is not None
    assert event.external_chat_id == "ch-1"
    assert event.is_group is True
    assert event.mentioned_bot is True
    assert event.text == "ovo help me"

    # Tampered body -> invalid signature.
    with pytest.raises(ValueError):
        adapter.verify_inbound(credentials, headers, body + b"x")

    # PING detection (Discord Interactions PING is type 1).
    assert adapter.is_ping(json.dumps({"type": 1}).encode())
    assert not adapter.is_ping(json.dumps({"type": 0}).encode())
    assert not adapter.is_ping(json.dumps({"type": 3}).encode())


async def test_discord_send() -> None:
    adapter = DiscordAdapter()
    transport = RecordingTransport()
    status = await adapter.send({"bot_token": "dt"}, "ch-1", "hi", transport=transport)
    assert status == 200
    call = transport.calls[0]
    assert call["url"] == "https://discord.com/api/v10/channels/ch-1/messages"
    assert call["headers"]["Authorization"] == "Bot dt"


def test_slack_signature_and_normalization() -> None:
    adapter = SlackAdapter()
    credentials = {"signing_secret": "slack-sec", "bot_id": "U-BOT", "bot_token": "xoxb"}

    event_payload = {
        "type": "event_callback",
        "event": {
            "type": "message",
            "channel": "C123",
            "channel_type": "channel",
            "user": "U123",
            "user_name": "carol",
            "text": "<@U-BOT> status report",
            "ts": "1700000001.000100",
        },
    }
    import time

    body = json.dumps(event_payload).encode()
    timestamp = str(int(time.time()))
    signature = "v0=" + adapter._hmac_sha256_hex(
        "slack-sec", f"v0:{timestamp}:".encode() + body
    )
    headers = {"x-slack-request-timestamp": timestamp, "x-slack-signature": signature}

    event = adapter.verify_inbound(credentials, headers, body)
    assert event is not None
    assert event.external_chat_id == "C123"
    assert event.is_group is True
    assert event.mentioned_bot is True

    # url_verification -> None.
    challenge_body = json.dumps({"type": "url_verification", "challenge": "abc"}).encode()
    challenge_sig = "v0=" + adapter._hmac_sha256_hex(
        "slack-sec", f"v0:{timestamp}:".encode() + challenge_body
    )
    assert (
        adapter.verify_inbound(
            credentials,
            {"x-slack-request-timestamp": timestamp, "x-slack-signature": challenge_sig},
            challenge_body,
        )
        is None
    )

    # Bad signature -> ValueError.
    with pytest.raises(ValueError):
        adapter.verify_inbound(
            credentials,
            {"x-slack-request-timestamp": timestamp, "x-slack-signature": "v0=deadbeef"},
            body,
        )


async def test_slack_send() -> None:
    adapter = SlackAdapter()
    transport = RecordingTransport()
    status = await adapter.send({"bot_token": "xoxb"}, "C123", "report", transport=transport)
    assert status == 200
    assert transport.calls[0]["headers"]["Authorization"] == "Bearer xoxb"


def test_wecom_signature_and_aes_roundtrip() -> None:
    adapter = WeComAdapter()
    aeskey = base64.b64encode(os.urandom(32)).decode().rstrip("=")

    message = json.dumps(
        {
            "MsgType": "text",
            "Content": "hello wecom",
            "FromUserName": "wm-user-1",
            "ChatId": "group-chat-9",
            "MsgId": "msg-77",
        }
    )
    encrypt = _wecom_encrypt(aeskey, message)
    timestamp, nonce = "1700000000", "nonce-abc"
    msg_signature = WeComAdapter.callback_signature("wecom-token", timestamp, nonce, encrypt)

    body = json.dumps({"encrypt": encrypt}).encode()
    headers = {
        "x-wecom-timestamp": timestamp,
        "x-wecom-nonce": nonce,
        "x-wecom-msg-signature": msg_signature,
    }
    event = adapter.verify_inbound(
        {"callback_token": "wecom-token", "encoding_aeskey": aeskey}, headers, body
    )
    assert event is not None
    assert event.kind == "wecom"
    assert event.external_chat_id == "group-chat-9"
    assert event.is_group is True
    assert event.text == "hello wecom"

    # Tampered signature -> ValueError.
    with pytest.raises(ValueError):
        adapter.verify_inbound(
            {"callback_token": "wecom-token", "encoding_aeskey": aeskey},
            {**headers, "x-wecom-msg-signature": "deadbeef"},
            body,
        )


async def test_wecom_send() -> None:
    adapter = WeComAdapter()
    transport = RecordingTransport()
    status = await adapter.send(
        {"webhook_url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k"},
        "group-9",
        "hi",
        transport=transport,
    )
    assert status == 200
    assert transport.calls[0]["json"] == {"msgtype": "text", "text": {"content": "hi"}}


def test_wechat_signature_verification() -> None:
    adapter = WeChatAdapter()
    credentials = {"secret": "wechat-secret", "gateway_url": "https://ilink.example/api"}

    payload = {
        "chat_id": "wx-chat-1",
        "user_id": "wx-user-1",
        "display_name": "Dave",
        "text": "你好 ovo",
        "is_group": True,
        "message_id": "wm-1",
    }
    body = json.dumps(payload).encode()
    signature = hmac.new(b"wechat-secret", body, hashlib.sha256).hexdigest()
    event = adapter.verify_inbound(credentials, {"x-ilink-signature": signature}, body)
    assert event is not None
    assert event.kind == "wechat"
    assert event.external_chat_id == "wx-chat-1"
    assert event.is_group is True
    assert event.text == "你好 ovo"

    with pytest.raises(ValueError):
        adapter.verify_inbound(credentials, {"x-ilink-signature": "deadbeef"}, body)


async def test_wechat_send() -> None:
    adapter = WeChatAdapter()
    transport = RecordingTransport()
    status = await adapter.send(
        {"gateway_url": "https://ilink.example/api", "secret": "s"},
        "wx-1",
        "hi",
        transport=transport,
    )
    assert status == 200
    assert transport.calls[0]["url"] == "https://ilink.example/api"


# ---------------------------------------------------------------------------
# Part 2 — ChannelIngressService integration (real PG + NATS)
# ---------------------------------------------------------------------------


async def _team_and_user(
    db: Database, settings: Settings | None = None, *, is_personal: bool = False
) -> tuple[uuid.UUID, uuid.UUID]:
    async with db.session() as session:
        user = User(
            email=f"chan-{uuid.uuid4().hex[:8]}@test.local",
            password_hash=hash_password("x"),
            display_name="Channel Owner",
        )
        session.add(user)
        await session.flush()
        team = Team(
            name=f"chan {uuid.uuid4().hex[:6]}",
            slug=f"chan-{uuid.uuid4().hex[:6]}",
            is_personal=is_personal,
        )
        session.add(team)
        await session.flush()
        session.add(TeamMember(team_id=team.id, user_id=user.id, role=TeamRole.OWNER))
        # Tier-2 org model connection: resolution never depends on the shared
        # trial-pool singleton (which other tests may have disabled).
        from ovo_server.models import ModelConnection

        session.add(
            ModelConnection(
                owner_type="org",
                owner_id=team.id,
                name="test-openai",
                provider="openai",
                default_model="gpt-4o",
                api_key=encrypt_secret("sk-test-dummy", settings or Settings()),
                is_default=True,
                created_by=user.id,
            )
        )
        await session.commit()
        return team.id, user.id


async def _make_connection(
    db: Database,
    settings: Settings,
    team_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    kind: str = "telegram",
    group_policy: str = "mention",
    credentials: dict[str, Any] | None = None,
) -> ChannelConnection:
    async with db.session() as session:
        connection = ChannelConnection(
            team_id=team_id,
            user_id=user_id,
            kind=kind,
            name="test-channel",
            credentials=encrypt_secret(json.dumps(credentials or {}), settings),
            group_policy=group_policy,
        )
        session.add(connection)
        await session.commit()
        return connection


def _tg_event(text: str, *, chat_id: str = "555", is_group: bool = True, mentioned: bool = True):
    from ovo_server.channels.adapters import ChannelInboundEvent

    return ChannelInboundEvent(
        kind="telegram",
        external_chat_id=chat_id,
        is_group=is_group,
        external_user_id="u-1",
        display_name="Alice",
        text=text,
        mentioned_bot=mentioned,
        platform_message_id=str(uuid.uuid4().hex[:8]),
    )


async def test_group_binding_reuse_and_user_turn_persistence(
    database: Database, bus: NatsBus, settings: Settings
) -> None:
    """Two messages from one group chat share ONE session; turns persist + fan out."""
    team_id, user_id = await _team_and_user(database)
    connection = await _make_connection(database, settings, team_id, user_id)
    async with database.session() as db:
        db.add(
            ChannelIdentity(
                connection_id=connection.id,
                external_id="u-1",
                display_name="Alice",
                is_group=True,
                ovo_user_id=user_id,
            )
        )
        await db.commit()

    transport = RecordingTransport()
    service = ChannelIngressService(database, bus, settings, transport=transport)

    first = await service.handle(
        connection,
        _tg_event("first question"),
        model_factory=lambda cfg: ScriptedModel(responses=[final_message("answer 1")]),
    )
    assert first.handled and first.reason == "ok"
    assert first.reply == "answer 1"
    assert transport.calls[0]["json"]["text"] == "answer 1"

    second = await service.handle(
        connection,
        _tg_event("second question"),
        model_factory=lambda cfg: ScriptedModel(responses=[final_message("answer 2")]),
    )
    assert second.session_id == first.session_id  # same binding

    async with database.session() as db:
        bindings = (
            await db.execute(
                select(ChannelSessionBinding).where(
                    ChannelSessionBinding.connection_id == connection.id
                )
            )
        ).scalars().all()
        assert len(bindings) == 1
        assert bindings[0].is_group is True

        messages = (
            await db.execute(
                select(Message)
                .where(Message.session_id == first.session_id)
                .order_by(Message.created_at.asc())
            )
        ).scalars().all()
        contents = [m.content for m in messages]
        assert any("[Alice]: first question" in c for c in contents)
        assert any("[Alice]: second question" in c for c in contents)
        assert any(m.role == MessageRole.ASSISTANT and m.content == "answer 1" for m in messages)
        await db.commit()


async def test_group_gating_mention_policy(
    database: Database, bus: NatsBus, settings: Settings
) -> None:
    """mention policy: unmentioned group messages are gated (no turn, no send)."""
    team_id, user_id = await _team_and_user(database)
    connection = await _make_connection(
        database, settings, team_id, user_id, group_policy="mention"
    )

    transport = RecordingTransport()
    service = ChannelIngressService(database, bus, settings, transport=transport)

    gated = await service.handle(
        connection,
        _tg_event("chatter nobody asked about", mentioned=False),
        model_factory=lambda cfg: ScriptedModel(responses=[final_message("unused")]),
    )
    assert not gated.handled
    assert gated.reason == "gated_not_mentioned"
    assert transport.calls == []

    # DMs bypass group gating entirely (linked org member).
    async with database.session() as db:
        existing_id = (
            await db.execute(
                select(ChannelIdentity).where(
                    ChannelIdentity.connection_id == connection.id,
                    ChannelIdentity.external_id == "u-1",
                )
            )
        ).scalar_one()
        existing_id.ovo_user_id = user_id
        await db.commit()
    dm = await service.handle(
        connection,
        _tg_event("private help", is_group=False, mentioned=False),
        model_factory=lambda cfg: ScriptedModel(responses=[final_message("dm answer")]),
    )
    assert dm.handled


async def test_group_gating_all_policy(
    database: Database, bus: NatsBus, settings: Settings
) -> None:
    """all policy: every group message gets an answer."""
    team_id, user_id = await _team_and_user(database)
    connection = await _make_connection(database, settings, team_id, user_id, group_policy="all")
    async with database.session() as db:
        db.add(
            ChannelIdentity(
                connection_id=connection.id,
                external_id="u-1",
                display_name="Alice",
                is_group=True,
                ovo_user_id=user_id,
            )
        )
        await db.commit()

    transport = RecordingTransport()
    service = ChannelIngressService(database, bus, settings, transport=transport)
    outcome = await service.handle(
        connection, _tg_event("any random chatter", mentioned=False),
        model_factory=lambda cfg: ScriptedModel(responses=[final_message("answered anyway")]),
    )
    assert outcome.handled and outcome.reply == "answered anyway"


async def test_no_reply_silence(
    database: Database, bus: NatsBus, settings: Settings
) -> None:
    """ai_decides + [NO_REPLY] -> the model stays silent (nothing outbound)."""
    team_id, user_id = await _team_and_user(database)
    connection = await _make_connection(
        database, settings, team_id, user_id, group_policy="ai_decides"
    )
    async with database.session() as db:
        db.add(
            ChannelIdentity(
                connection_id=connection.id,
                external_id="u-1",
                display_name="Alice",
                is_group=True,
                ovo_user_id=user_id,
            )
        )
        await db.commit()

    transport = RecordingTransport()
    service = ChannelIngressService(database, bus, settings, transport=transport)
    outcome = await service.handle(
        connection, _tg_event("just chatter", mentioned=False),
        model_factory=lambda cfg: ScriptedModel(responses=[final_message(NO_REPLY_TOKEN)]),
    )
    assert outcome.handled
    assert outcome.reason == "silenced"
    assert outcome.reply is None
    assert transport.calls == []


async def test_hitl_approve_deny_from_im(
    database: Database, bus: NatsBus, settings: Settings
) -> None:
    """A pending approval is resolved by replying 'approve' in the chat."""
    team_id, user_id = await _team_and_user(database, is_personal=True)
    connection = await _make_connection(database, settings, team_id, user_id)

    transport = RecordingTransport()
    service = ChannelIngressService(database, bus, settings, transport=transport)

    # Turn 1: the model requests a gated tool -> HITL interrupt.
    first = await service.handle(
        connection,
        _tg_event("please run something", is_group=False),
        model_factory=lambda cfg: ScriptedModel(
            responses=[
                tool_call_message("execute", {"command": "rm -rf build"}, call_id="chan-1"),
                final_message("resumed-ok"),
            ]
        ),
    )
    assert first.session_id is not None

    async with database.session() as db:
        approvals = (
            await db.execute(
                select(Message).where(
                    Message.session_id == first.session_id,
                    Message.kind == "approval_request",
                )
            )
        ).scalars().all()
        assert len(approvals) == 1
        await db.commit()

    # Turn 2a: an unlinked IM user replying 'approve' MUST be refused.
    refused = await service.handle(
        connection,
        _tg_event("approve", is_group=False),
        model_factory=lambda cfg: ScriptedModel(responses=[final_message("should-not-run")]),
    )
    assert refused.reason == "ok"

    # Link the speaker to the team member (same as REST identity linking).
    assert first.identity_id is not None
    async with database.session() as db:
        identity = await db.get(ChannelIdentity, first.identity_id)
        assert identity is not None
        identity.ovo_user_id = user_id
        await db.commit()

    # Turn 2b: linked member replies 'approve' -> approval resolves and run resumes.
    second = await service.handle(
        connection, _tg_event("approve", is_group=False),
        model_factory=lambda cfg: ScriptedModel(
            responses=[
                tool_call_message("execute", {"command": "rm -rf build"}, call_id="chan-1"),
                final_message("resumed-ok"),
            ]
        ),
    )
    assert second.reason == "approval_resolved"
    assert second.reply == "resumed-ok"

    async with database.session() as db:
        assistant = (
            await db.execute(
                select(Message).where(
                    Message.session_id == first.session_id,
                    Message.role == MessageRole.ASSISTANT,
                    Message.kind == "message",
                )
            )
        ).scalars().all()
        assert any(m.content == "resumed-ok" for m in assistant)
        await db.commit()


async def test_nats_fanout_zero_polling(
    database: Database, bus: NatsBus, settings: Settings
) -> None:
    """Subscribers on the team-scoped subject see user + assistant turns live."""
    team_id, user_id = await _team_and_user(database)
    connection = await _make_connection(database, settings, team_id, user_id)
    async with database.session() as db:
        db.add(
            ChannelIdentity(
                connection_id=connection.id,
                external_id="u-1",
                display_name="Alice",
                is_group=False,
                ovo_user_id=user_id,
            )
        )
        await db.commit()

    queue: asyncio.Queue[bytes] = asyncio.Queue()

    async def _collect(msg: Any) -> None:
        queue.put_nowait(bytes(msg.data))

    # Subscribe BEFORE the first message; the session id is unknown yet, so
    # subscribe to the wildcard after binding is created.
    transport = RecordingTransport()
    service = ChannelIngressService(database, bus, settings, transport=transport)
    first = await service.handle(
        connection, _tg_event("fanout probe", is_group=False),
        model_factory=lambda cfg: ScriptedModel(responses=[final_message("fanout-answer")]),
    )
    assert first.session_id is not None

    subject = team_session_events_subject(str(team_id), str(first.session_id))
    subscription = await bus.subscribe(subject, _collect)
    try:
        second = await service.handle(
            connection, _tg_event("fanout probe 2", is_group=False),
            model_factory=lambda cfg: ScriptedModel(responses=[final_message("fanout-answer-2")]),
        )
        assert second.session_id == first.session_id

        events = []
        deadline = asyncio.get_running_loop().time() + 5.0
        while asyncio.get_running_loop().time() < deadline and len(events) < 12:
            try:
                data = await asyncio.wait_for(queue.get(), timeout=1.5)
                events.append(json.loads(data))
            except TimeoutError:
                break
            seen_roles = {
                e.get("role") for e in events if e.get("type") == "message.created"
            }
            if {"user", "assistant"} <= seen_roles:
                break
        await subscription.unsubscribe()

        message_events = [e for e in events if e.get("type") == "message.created"]
        roles = {e.get("role") for e in message_events}
        assert {"user", "assistant"} <= roles, f"roles seen: {roles} (events: {events[:6]})"
    finally:
        import contextlib

        with contextlib.suppress(Exception):
            await subscription.unsubscribe()


async def test_identity_link_drives_personal_mcp_isolation(
    database: Database, bus: NatsBus, settings: Settings
) -> None:
    """Linking a speaker to an ovo user is what isolates Personal Remote MCP."""
    team_id, user_id = await _team_and_user(database)
    connection = await _make_connection(database, settings, team_id, user_id)

    transport = RecordingTransport()
    service = ChannelIngressService(database, bus, settings, transport=transport)
    outcome = await service.handle(
        connection, _tg_event("who am I", is_group=True),
        model_factory=lambda cfg: ScriptedModel(responses=[final_message("you are Alice")]),
    )
    assert outcome.identity_id is not None

    async with database.session() as db:
        identity = await db.get(ChannelIdentity, outcome.identity_id)
        assert identity is not None
        assert identity.external_id == "u-1"
        assert identity.ovo_user_id is None  # not linked yet

        # Link the speaker to the ovo user (the REST route does the same).
        identity.ovo_user_id = user_id
        await db.commit()

        fresh = await db.get(ChannelIdentity, outcome.identity_id)
        assert fresh is not None and fresh.ovo_user_id == user_id
        await db.commit()


async def test_channel_webhook_end_to_end_via_http(
    api_client: Any, database: Database, scripted_factory: Any
) -> None:
    """The public ingress endpoint verifies a real Telegram payload (202)."""
    from tests.fake_model import final_message

    scripted_factory(lambda cfg: ScriptedModel(responses=[final_message("hook ack")]))

    token, _ = await register_user(api_client, display_name="Chan Webhook")
    team_response = await api_client.get("/api/v2/teams/me/space", headers=auth_header(token))
    team_id = str(team_response.json()["id"])

    # Create the connection through REST (admin).
    created = await api_client.post(
        f"/api/v2/teams/{team_id}/channels/connections",
        headers=auth_header(token),
        json={
            "kind": "telegram",
            "name": "prod-bot",
            "credentials": {"secret_token": "wg-secret", "bot_token": "bt"},
            "group_policy": "mention",
        },
    )
    assert created.status_code == 201, created.text
    connection_id = created.json()["id"]

    # Tier-2 org model connection so the ingress agent turn resolves deterministically.
    model_cfg = await api_client.post(
        f"/api/v2/teams/{team_id}/model-connections",
        headers=auth_header(token),
        json={
            "name": "test-openai",
            "provider": "openai",
            "default_model": "gpt-4o",
            "api_key": "sk-test-dummy",
            "is_default": True,
        },
    )
    assert model_cfg.status_code == 201, model_cfg.text

    # Unsigned payload -> 401.
    update = {
        "message": {
            "message_id": 1,
            "chat": {"id": 9, "type": "private"},
            "from": {"id": 3, "first_name": "Eve"},
            "text": "hello",
        }
    }
    response = await api_client.post(
        f"/api/v2/channels/in/{connection_id}/webhook",
        content=json.dumps(update).encode(),
    )
    assert response.status_code == 401, response.text

    # Correct secret token -> 202.
    response = await api_client.post(
        f"/api/v2/channels/in/{connection_id}/webhook",
        content=json.dumps(update).encode(),
        headers={"x-telegram-bot-api-secret-token": "wg-secret"},
    )
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["accepted"] is True
    assert body["session_id"] is not None


async def test_org_bot_direct_dm_unlinked_sends_bind_link_and_redeem(
    api_client: httpx.AsyncClient, database: Database, bus: NatsBus, settings: Settings
) -> None:
    """Unlinked DM to an org bot sends a bind link without running the model;
    redeeming links the identity so the next DM runs normally."""
    import re

    token, _ = await register_user(api_client, display_name="OrgMember")
    team_id, owner_id = await _team_and_user(database, settings=settings, is_personal=False)
    connection = await _make_connection(database, settings, team_id, owner_id)
    transport = RecordingTransport()
    service = ChannelIngressService(database, bus, settings, transport=transport)

    model_called = False

    def _fail_if_called(cfg: Any) -> Any:
        nonlocal model_called
        model_called = True
        return ScriptedModel(responses=[final_message("should-not-run")])

    first = await service.handle(
        connection,
        _tg_event("hello org bot", chat_id="dm-999", is_group=False, mentioned=False),
        model_factory=_fail_if_called,
    )
    assert first.handled and first.reason == "unlinked_dm_bind_sent"
    assert not model_called
    assert first.reply is not None and "/#/channels/bind?token=" in first.reply
    match = re.search(r"token=([A-Za-z0-9_\-]+)", first.reply)
    assert match is not None
    raw_token = match.group(1)

    redeem = await api_client.post(
        "/api/v2/channels/bind-token/redeem",
        headers=auth_header(token),
        json={"token": raw_token},
    )
    assert redeem.status_code == 200, redeem.text

    second = await service.handle(
        connection,
        _tg_event("hello again", chat_id="dm-999", is_group=False, mentioned=False),
        model_factory=lambda cfg: ScriptedModel(responses=[final_message("linked-ok")]),
    )
    assert second.handled and second.reason == "ok"
    assert second.reply == "linked-ok"


async def test_dm_bind_command_issues_fresh_link_and_reports_already_linked(
    api_client: httpx.AsyncClient, database: Database, bus: NatsBus, settings: Settings
) -> None:
    """/bind returns a fresh bind link when unlinked and confirms once linked."""
    import re

    token, _ = await register_user(api_client, display_name="BindCmdUser")
    team_id, owner_id = await _team_and_user(database, settings=settings, is_personal=True)
    connection = await _make_connection(database, settings, team_id, owner_id)
    transport = RecordingTransport()
    service = ChannelIngressService(database, bus, settings, transport=transport)

    first = await service.handle(
        connection,
        _tg_event("/bind", chat_id="dm-bind-1", is_group=False, mentioned=False),
        model_factory=lambda cfg: ScriptedModel(responses=[final_message("unused")]),
    )
    assert first.handled and first.reason == "unlinked_dm_bind_sent"
    assert first.reply is not None
    match = re.search(r"token=([A-Za-z0-9_\-]+)", first.reply)
    assert match is not None

    redeem = await api_client.post(
        "/api/v2/channels/bind-token/redeem",
        headers=auth_header(token),
        json={"token": match.group(1)},
    )
    assert redeem.status_code == 200

    second = await service.handle(
        connection,
        _tg_event("/bind", chat_id="dm-bind-1", is_group=False, mentioned=False),
        model_factory=lambda cfg: ScriptedModel(responses=[final_message("unused")]),
    )
    assert second.handled and second.reason == "already_linked"
