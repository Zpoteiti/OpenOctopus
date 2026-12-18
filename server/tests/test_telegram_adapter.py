from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Literal
from uuid import uuid4

import httpx
import pytest

from openctopus_server.channels.adapters.telegram import (
    TelegramAdapter,
    TelegramApiResponse,
    TelegramCredentialValidator,
    telegram_action_key,
)
from openctopus_server.channels.attachments import AuthenticatedAttachmentStream
from openctopus_server.channels.types import (
    ChannelEvent,
    DeliveryAction,
    ExternalAttachmentDescriptor,
    OutboundMessage,
    ResolvedDeliveryFile,
)
from openctopus_server.services.channels import (
    ChannelCredentialsInvalidError,
    ChannelCredentialsUnverifiedError,
)


@dataclass(frozen=True)
class _FakeMedia:
    filename: str
    mime: str
    size: int | None
    payload: bytes = b"file-bytes"


class _FakeMediaStream:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload
        self._read = False
        self.closed = False

    async def read(self) -> bytes:
        if self._read:
            return b""
        self._read = True
        return self._payload

    async def aclose(self) -> None:
        self.closed = True


class _FakeTelegramApi:
    def __init__(self) -> None:
        self.updates: list[list[dict[str, object]]] = []
        self.sent_messages: list[tuple[str, str]] = []
        self.sent_media: list[tuple[str, str, str, bytes]] = []
        self.get_me_response = TelegramApiResponse(
            status_code=200,
            ok=True,
            result={"id": 999001, "is_bot": True, "username": "ovo_test_bot", "first_name": "OvO"},
        )
        self.send_response = TelegramApiResponse(
            status_code=200,
            ok=True,
            message_id="501",
        )
        self.file_response = TelegramApiResponse(
            status_code=200,
            ok=True,
            result={"file_id": "tg-file-1", "file_size": 5, "file_path": "photos/test.jpg"},
        )
        self.downloaded: bytes = b"hello"
        self.transport_error_on_send = False
        self._poll_index = 0
        self.polled = asyncio.Event()

    async def get_me(self, bot_token: str) -> TelegramApiResponse:
        del bot_token
        return self.get_me_response

    async def get_updates(
        self,
        bot_token: str,
        *,
        offset: int | None,
        timeout: int,
    ) -> TelegramApiResponse:
        del bot_token, offset, timeout
        if self._poll_index < len(self.updates):
            batch = self.updates[self._poll_index]
            self._poll_index += 1
            return TelegramApiResponse(status_code=200, ok=True, result=batch)
        self.polled.set()
        await asyncio.sleep(30)
        return TelegramApiResponse(status_code=200, ok=True, result=[])

    async def get_file(self, bot_token: str, *, file_id: str) -> TelegramApiResponse:
        del bot_token, file_id
        return self.file_response

    async def open_file_download(
        self,
        bot_token: str,
        *,
        file_path: str,
        size: int,
    ) -> AuthenticatedAttachmentStream:
        del bot_token, file_path
        payload = self.downloaded

        class _Stream:
            def __init__(self) -> None:
                self._done = False
                self.size = size

            async def read(self, max_bytes: int) -> bytes:
                del max_bytes
                if self._done:
                    return b""
                self._done = True
                return payload

            async def aclose(self) -> None:
                return None

        return _Stream()  # type: ignore[return-value]

    async def send_message(
        self,
        bot_token: str,
        *,
        chat_id: str,
        text: str,
    ) -> TelegramApiResponse:
        del bot_token
        if self.transport_error_on_send:
            raise httpx.ConnectError("network down")
        self.sent_messages.append((chat_id, text))
        return self.send_response

    async def send_media(
        self,
        bot_token: str,
        *,
        chat_id: str,
        method: Literal["sendPhoto", "sendDocument"],
        field_name: Literal["photo", "document"],
        filename: str,
        mime: str,
        data: bytes,
    ) -> TelegramApiResponse:
        del bot_token, field_name, mime
        self.sent_media.append((chat_id, method, filename, data))
        return self.send_response

    async def close(self) -> None:
        return None


async def test_telegram_credential_validator() -> None:
    api = _FakeTelegramApi()
    validator = TelegramCredentialValidator(api=api)

    with pytest.raises(ChannelCredentialsInvalidError):
        await validator.validate_telegram("bad-token")

    ident = await validator.validate_telegram("123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    assert ident.identity_id == "999001"
    assert ident.bot_user_id == "999001"
    assert ident.username == "ovo_test_bot"
    assert ident.display_name == "@ovo_test_bot"

    api.get_me_response = TelegramApiResponse(status_code=401, ok=False, description="Unauthorized")
    with pytest.raises(ChannelCredentialsInvalidError):
        await validator.validate_telegram("123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ")

    api.get_me_response = TelegramApiResponse(status_code=503, ok=False)
    with pytest.raises(ChannelCredentialsUnverifiedError):
        await validator.validate_telegram("123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ")


async def test_telegram_adapter_polling_mentions_and_attachments() -> None:
    api = _FakeTelegramApi()
    api.updates = [
        [
            # 1. Bot message ignored
            {
                "update_id": 1,
                "message": {
                    "message_id": 10,
                    "chat": {"id": 100, "type": "private"},
                    "from": {"id": 999001, "is_bot": True},
                    "text": "self",
                },
            },
            # 2. Group without mention ignored
            {
                "update_id": 2,
                "message": {
                    "message_id": 11,
                    "chat": {"id": -200, "type": "supergroup", "title": "Eng Team"},
                    "from": {"id": 42, "is_bot": False, "username": "alice"},
                    "text": "chatter",
                },
            },
            # 3. Group @mention + photo + reply context accepted
            {
                "update_id": 3,
                "message": {
                    "message_id": 12,
                    "chat": {"id": -200, "type": "supergroup", "title": "Eng Team"},
                    "from": {"id": 42, "is_bot": False, "username": "alice"},
                    "caption": "@ovo_test_bot check this",
                    "photo": [
                        {"file_id": "small", "file_size": 10},
                        {"file_id": "tg-file-1", "file_size": 5},
                    ],
                    "reply_to_message": {
                        "message_id": 9,
                        "from": {"id": 77, "username": "bob"},
                        "text": "prior line",
                        "date": 1700000000,
                    },
                },
            },
            # 4. DM document accepted
            {
                "update_id": 4,
                "message": {
                    "message_id": 13,
                    "chat": {"id": 42, "type": "private"},
                    "from": {"id": 42, "is_bot": False, "first_name": "Alice"},
                    "text": "dm hi",
                },
            },
        ]
    ]
    adapter = TelegramAdapter(
        bot_token="123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ",
        bot_user_id="999001",
        binding_generation=uuid4(),
        runtime_generation=uuid4(),
        api=api,
        poll_timeout_seconds=1,
    )
    events: list[ChannelEvent] = []

    async def sink(event: ChannelEvent) -> None:
        events.append(event)

    await adapter.start(sink)
    await asyncio.wait_for(api.polled.wait(), timeout=2.0)
    await adapter.stop()

    assert len(events) == 3
    unmentioned_ev, group_ev, dm_ev = events
    assert unmentioned_ev.conversation_kind == "group"
    assert unmentioned_ev.explicitly_mentions_bot is False
    assert unmentioned_ev.text == "chatter"
    assert group_ev.platform == "telegram"
    assert group_ev.conversation_kind == "group"
    assert group_ev.chat_id == "-200"
    assert group_ev.explicitly_mentions_bot is True
    assert group_ev.text == "check this"
    assert group_ev.conversation_label == "Eng Team"
    assert len(group_ev.attachments) == 1
    assert group_ev.attachments[0].source_id == "small"  # file_size=10 > 5
    assert len(group_ev.reply_context) == 1
    assert group_ev.reply_context[0].text == "prior line"

    assert dm_ev.conversation_kind == "dm"
    assert dm_ev.text == "dm hi"

    stream = await adapter.open_authenticated_attachment(
        group_ev,
        ExternalAttachmentDescriptor("tg-file-1", "a.jpg", "image/jpeg", 5),
    )
    assert await stream.read(16) == b"hello"


async def test_telegram_delivery_plan_and_execution() -> None:
    api = _FakeTelegramApi()
    streams: list[_FakeMediaStream] = []

    async def opener(media: ResolvedDeliveryFile) -> _FakeMediaStream:
        assert isinstance(media, _FakeMedia)
        s = _FakeMediaStream(media.payload)
        streams.append(s)
        return s

    adapter = TelegramAdapter(
        bot_token="123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ",
        bot_user_id="999001",
        binding_generation=uuid4(),
        runtime_generation=uuid4(),
        api=api,
        media_opener=opener,
    )
    msg = OutboundMessage(
        delivery_key="deliv-1",
        user_id=uuid4(),
        turn_id=uuid4(),
        origin="final",
        channel="telegram",
        chat_id="-200",
        binding_generation=adapter._binding_generation,
        content="x" * 4100,
        media=(_FakeMedia("shot.png", "image/png", 10),),
    )
    plan = adapter.plan_delivery(msg)
    assert [a.kind for a in plan.actions] == ["text_message", "text_message", "file_message"]

    issued = 0

    async def on_issued() -> None:
        nonlocal issued
        issued += 1

    r1 = await adapter.execute_action(plan.actions[0], on_issued=on_issued)
    r2 = await adapter.execute_action(plan.actions[2], on_issued=on_issued)
    assert r1.status == "sent" and r1.platform_message_id == "501"
    assert r2.status == "sent"
    assert issued == 2
    assert api.sent_media == [("-200", "sendPhoto", "shot.png", b"file-bytes")]
    assert streams[0].closed is True

    # Rate-limited / transport failure mapping
    api.send_response = TelegramApiResponse(status_code=429, ok=False)
    rate_res = await adapter.execute_action(
        DeliveryAction(
            kind="text_message",
            visible=True,
            content="hi",
            chat_id="-200",
            idempotency_key=telegram_action_key("k", 0),
        ),
        on_issued=on_issued,
    )
    assert rate_res.status == "failed" and rate_res.error_code == "telegram_rate_limited"

    api.transport_error_on_send = True
    unk = await adapter.execute_action(
        DeliveryAction(
            kind="text_message",
            visible=True,
            content="hi",
            chat_id="-200",
            idempotency_key=telegram_action_key("k", 1),
        ),
        on_issued=on_issued,
    )
    assert unk.status == "unknown"


async def test_telegram_adapter_reactions_are_best_effort() -> None:
    calls: list[tuple[str, str, str | None]] = []

    class _ReactionApi(_FakeTelegramApi):
        async def set_message_reaction(
            self,
            bot_token: str,
            *,
            chat_id: str,
            message_id: str,
            emoji: str | None,
        ) -> TelegramApiResponse:
            del bot_token
            calls.append((chat_id, message_id, emoji))
            if chat_id == "boom":
                raise RuntimeError("boom")
            return TelegramApiResponse(status_code=200, ok=True, result=True)

    api = _ReactionApi()
    adapter = TelegramAdapter(
        bot_token="123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ",
        bot_user_id="999001",
        binding_generation=uuid4(),
        runtime_generation=uuid4(),
        api=api,
    )
    await adapter.add_reaction(chat_id="-200", message_id="42", emoji="👀")
    await adapter.remove_reaction(chat_id="-200", message_id="42", emoji="👀")
    await adapter.add_reaction(chat_id="boom", message_id="43", emoji="👀")

    assert calls == [("-200", "42", "👀"), ("-200", "42", None), ("boom", "43", "👀")]
