from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives import padding as crypto_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from httpx import AsyncClient

from openctopus_server.api.channels import (
    get_channel_credential_validator,
    get_channel_runtime,
)
from openctopus_server.channels.adapters.wecom import (
    WeComAdapter,
    WeComCredentialValidator,
    _decrypt_wecom_media,
)
from openctopus_server.channels.types import ChannelEvent, DeliveryAction, OutboundMessage
from openctopus_server.services.channels import (
    ChannelCredentialsInvalidError,
    ChannelCredentialsUnverifiedError,
    ChannelRuntimeSnapshot,
    ValidatedBotIdentity,
)


class _FakeWebSocket:
    def __init__(self, incoming: list[str | bytes] | None = None) -> None:
        self.sent: list[dict[str, Any]] = []
        self._incoming: asyncio.Queue[str | bytes] = asyncio.Queue()
        for item in incoming or []:
            self._incoming.put_nowait(item)
        self.closed = False

    def push(self, payload: dict[str, Any]) -> None:
        self._incoming.put_nowait(json.dumps(payload))

    async def send(self, message: str | bytes) -> None:
        text = message.decode("utf-8") if isinstance(message, bytes) else message
        self.sent.append(json.loads(text))

    async def recv(self) -> str | bytes:
        return await self._incoming.get()

    async def close(self) -> None:
        self.closed = True


async def test_wecom_credential_validator_success_and_errors() -> None:
    good_ws = _FakeWebSocket([json.dumps({"errcode": 0, "headers": {"req_id": "1"}})])

    @asynccontextmanager
    async def good_connector(_url: str) -> AsyncIterator[_FakeWebSocket]:
        yield good_ws

    validator = WeComCredentialValidator(ws_connector=good_connector)
    identity = await validator.validate_wecom("bot-1", "secret-1")
    assert identity.identity_id == "bot-1"
    assert good_ws.sent[0]["cmd"] == "aibot_subscribe"
    assert good_ws.sent[0]["body"] == {"bot_id": "bot-1", "secret": "secret-1"}

    bad_ws = _FakeWebSocket([json.dumps({"errcode": 40014, "errmsg": "invalid secret"})])

    @asynccontextmanager
    async def bad_connector(_url: str) -> AsyncIterator[_FakeWebSocket]:
        yield bad_ws

    with pytest.raises(ChannelCredentialsInvalidError):
        await WeComCredentialValidator(ws_connector=bad_connector).validate_wecom("bot-1", "bad")

    @asynccontextmanager
    async def down_connector(_url: str) -> AsyncIterator[_FakeWebSocket]:
        raise OSError("network unreachable")
        yield  # pragma: no cover

    with pytest.raises(ChannelCredentialsUnverifiedError):
        await WeComCredentialValidator(ws_connector=down_connector).validate_wecom("bot-1", "s")


def test_decrypt_wecom_media_aes_cbc() -> None:
    key = bytes(range(32))
    iv = key[:16]
    plaintext = b"hello wecom media payload"
    padder = crypto_padding.PKCS7(128).padder()
    padded = padder.update(plaintext) + padder.finalize()
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    encryptor = cipher.decryptor()  # placeholder check below
    del encryptor
    encryptor = cipher.encryptor()
    ciphertext = encryptor.update(padded) + encryptor.finalize()
    aeskey_b64 = base64.b64encode(key).decode("ascii").rstrip("=")
    assert _decrypt_wecom_media(ciphertext, aeskey_b64) == plaintext


async def test_wecom_adapter_inbound_thinking_stream_delivery_and_media() -> None:
    ws = _FakeWebSocket()
    key = bytes(range(32))
    padder = crypto_padding.PKCS7(128).padder()
    padded = padder.update(b"\x89PNG\r\n\x1a\nhello") + padder.finalize()
    enc = Cipher(algorithms.AES(key), modes.CBC(key[:16])).encryptor()
    encrypted_img = enc.update(padded) + enc.finalize()
    aeskey_b64 = base64.b64encode(key).decode("ascii")

    http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, content=encrypted_img)
        )
    )

    @asynccontextmanager
    async def connector(_url: str) -> AsyncIterator[_FakeWebSocket]:
        yield ws

    adapter = WeComAdapter(
        bot_id="bot-xyz",
        secret="sec-xyz",
        binding_generation=uuid4(),
        runtime_generation=uuid4(),
        ws_connector=connector,
        http_client=http_client,
    )
    events: list[ChannelEvent] = []

    async def sink(event: ChannelEvent) -> None:
        events.append(event)

    ws.push({"errcode": 0})
    await adapter.start(sink)
    try:
        assert ws.sent[0]["cmd"] == "aibot_subscribe"

        # Group mixed callback with leading @mention and encrypted image
        ws.push(
            {
                "cmd": "aibot_msg_callback",
                "headers": {"req_id": "req-group-1"},
                "body": {
                    "msgid": "msg-1",
                    "chattype": "group",
                    "chatid": "wr123",
                    "from": {"userid": "alice"},
                    "msgtype": "mixed",
                    "mixed": {
                        "msg_item": [
                            {"msgtype": "text", "text": {"content": "@OvO check this"}},
                            {
                                "msgtype": "image",
                                "image": {
                                    "url": "https://wecom.example/img.enc",
                                    "aeskey": aeskey_b64,
                                    "filename": "photo.png",
                                },
                            },
                        ]
                    },
                },
            }
        )
        for _ in range(40):
            if events:
                break
            await asyncio.sleep(0.01)

        assert len(events) == 1
        ev = events[0]
        assert ev.conversation_kind == "group"
        assert ev.chat_id == "wr123"
        assert ev.text == "check this"
        assert len(ev.attachments) == 1
        assert ev.attachments[0].filename == "photo.png"

        # Verify encrypted attachment download
        stream = await adapter.open_authenticated_attachment(ev, ev.attachments[0])
        assert await stream.read(1024) == b"\x89PNG\r\n\x1a\nhello"
        await stream.aclose()

        # Thinking stream on add_reaction
        ws.push({"errcode": 0, "headers": {"req_id": "req-group-1"}})
        await adapter.add_reaction(chat_id="wr123", message_id="msg-1", emoji="👀")
        thinking_frame = ws.sent[-1]
        assert thinking_frame["cmd"] == "aibot_respond_msg"
        assert thinking_frame["body"]["stream"]["finish"] is False

        # Outbound finish reply uses stored req_id + stream_id
        plan = adapter.plan_delivery(
            OutboundMessage(
                delivery_key="deliv-1",
                user_id=uuid4(),
                turn_id=uuid4(),
                origin="final",
                channel="wecom",
                chat_id="wr123",
                binding_generation=adapter.binding_generation,
                content="Done!",
            )
        )
        issued: list[bool] = []

        async def on_issued() -> None:
            issued.append(True)

        ws.push({"errcode": 0, "headers": {"req_id": "req-group-1"}})
        res = await adapter.execute_action(plan.actions[0], on_issued=on_issued)
        assert res.status == "sent"
        assert issued == [True]
        reply_frame = ws.sent[-1]
        assert reply_frame["cmd"] == "aibot_respond_msg"
        assert reply_frame["body"]["stream"]["content"] == "Done!"
        assert reply_frame["body"]["stream"]["finish"] is True

        # Fallback to aibot_send_msg when no pending reply exists for chat
        async def resolve_ack_later() -> None:
            while len(ws.sent) < 4:
                await asyncio.sleep(0.005)
            req_id = ws.sent[-1]["headers"]["req_id"]
            ws.push({"errcode": 0, "headers": {"req_id": req_id}})

        helper = asyncio.create_task(resolve_ack_later())
        fallback = await adapter.execute_action(
            DeliveryAction(
                kind="text_message",
                visible=True,
                content="Proactive ping",
                chat_id="wr123",
                idempotency_key="k2",
            ),
            on_issued=on_issued,
        )
        await helper
        assert fallback.status == "sent"
        assert ws.sent[-1]["cmd"] == "aibot_send_msg"
        assert ws.sent[-1]["body"]["msgtype"] == "markdown"
    finally:
        await adapter.stop()
        await http_client.aclose()


async def test_wecom_admin_channel_api_roundtrip(admin_client: AsyncClient) -> None:
    app = admin_client._transport.app  # type: ignore[attr-defined]

    class _Validator:
        async def validate_discord(self, bot_token: str) -> ValidatedBotIdentity:
            raise AssertionError(bot_token)

        async def validate_telegram(self, bot_token: str) -> ValidatedBotIdentity:
            raise AssertionError(bot_token)

        async def validate_slack(self, bot_token: str, app_token: str) -> ValidatedBotIdentity:
            raise AssertionError((bot_token, app_token))

        async def validate_wecom(self, bot_id: str, bot_secret: str) -> ValidatedBotIdentity:
            del bot_secret
            return ValidatedBotIdentity(
                identity_id=bot_id,
                bot_user_id=bot_id,
                display_name="OvO WeCom",
                avatar_url=None,
            )

    class _Runtime:
        def __init__(self) -> None:
            self.applied: list[str] = []
            self.removed: list[str] = []

        def status(self, channel: str) -> ChannelRuntimeSnapshot | None:
            return ChannelRuntimeSnapshot(state="ready") if channel in self.applied else None

        async def apply(self, channel: str) -> None:
            self.applied.append(channel)

        async def remove(self, channel: str) -> None:
            self.removed.append(channel)

    runtime = _Runtime()
    app.dependency_overrides[get_channel_credential_validator] = lambda: _Validator()
    app.dependency_overrides[get_channel_runtime] = lambda: runtime
    try:
        patch_resp = await admin_client.patch(
            "/api/channels/wecom",
            json={"bot_id": "wecom-bot-1", "bot_secret": "super-secret"},
        )
        assert patch_resp.status_code == 200
        body = patch_resp.json()
        assert body["channel"] == "wecom"
        assert body["configured"] is True
        assert body["bot"] == {"id": "wecom-bot-1", "name": "OvO WeCom", "avatar_url": None}
        assert body["credential_hint"] == "Configured"
        assert "super-secret" not in patch_resp.text
        assert runtime.applied == ["wecom"]

        list_resp = await admin_client.get("/api/channels")
        assert list_resp.status_code == 200
        wecom_entry = next(item for item in list_resp.json() if item["channel"] == "wecom")
        assert wecom_entry["configured"] is True

        del_resp = await admin_client.delete("/api/channels/wecom")
        assert del_resp.status_code == 204
        assert runtime.removed == ["wecom"]
    finally:
        app.dependency_overrides.pop(get_channel_credential_validator, None)
        app.dependency_overrides.pop(get_channel_runtime, None)
