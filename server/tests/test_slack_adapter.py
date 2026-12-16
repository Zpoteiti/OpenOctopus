from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import httpx
import pytest

from openctopus_server.channels.adapters.slack import (
    SlackAdapter,
    SlackApiResponse,
    SlackCredentialValidator,
    slack_action_key,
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
    payload: bytes = b"slack-bytes"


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


class _FakeSlackApi:
    def __init__(self) -> None:
        self.auth_resp = SlackApiResponse(
            status_code=200,
            ok=True,
            data={"ok": True, "team_id": "T123", "user_id": "U999", "user": "ovo_slack"},
        )
        self.sock_resp = SlackApiResponse(
            status_code=200,
            ok=True,
            data={"ok": True, "url": "wss://wss-primary.slack.com/link/?ticket=abc"},
        )
        self.post_resp = SlackApiResponse(
            status_code=200,
            ok=True,
            data={"ok": True, "ts": "1700000001.000100"},
        )
        self.upload_resp = SlackApiResponse(
            status_code=200,
            ok=True,
            data={"ok": True, "files": [{"id": "F999"}]},
        )
        self.history_resp = SlackApiResponse(
            status_code=200,
            ok=True,
            data={
                "ok": True,
                "messages": [
                    {"ts": "2.0", "user": "U2", "text": "newer <@U999>"},
                    {"ts": "1.0", "user": "U1", "text": "older"},
                    {"ts": "0.5", "bot_id": "B1", "text": "skip bot"},
                ],
            },
        )
        self.sent_texts: list[tuple[str, str]] = []
        self.uploaded_files: list[tuple[str, str, bytes]] = []
        self.transport_error_on_send = False

    async def auth_test(self, bot_token: str) -> SlackApiResponse:
        del bot_token
        return self.auth_resp

    async def open_socket_url(self, app_token: str) -> SlackApiResponse:
        del app_token
        return self.sock_resp

    async def post_message(
        self,
        bot_token: str,
        *,
        channel: str,
        text: str,
    ) -> SlackApiResponse:
        del bot_token
        if self.transport_error_on_send:
            raise httpx.ConnectError("network down")
        self.sent_texts.append((channel, text))
        return self.post_resp

    async def upload_file(
        self,
        bot_token: str,
        *,
        channel: str,
        filename: str,
        data: bytes,
        on_issued: Any,
    ) -> SlackApiResponse:
        del bot_token
        await on_issued()
        self.uploaded_files.append((channel, filename, data))
        return self.upload_resp

    async def conversations_history(
        self,
        bot_token: str,
        *,
        channel: str,
        latest: str,
        limit: int,
    ) -> SlackApiResponse:
        del bot_token, channel, latest, limit
        return self.history_resp

    async def open_private_file(
        self,
        bot_token: str,
        *,
        url: str,
        size: int,
    ) -> AuthenticatedAttachmentStream:
        del bot_token
        assert url.startswith("https://files.slack.com/")

        class _Stream:
            def __init__(self) -> None:
                self._done = False
                self.size = size

            async def read(self, max_bytes: int) -> bytes:
                del max_bytes
                if self._done:
                    return b""
                self._done = True
                return b"doc"

            async def aclose(self) -> None:
                return None

        return _Stream()  # type: ignore[return-value]

    async def close(self) -> None:
        return None


class _FakeWs:
    def __init__(self, frames: list[str]) -> None:
        self._frames = list(frames)
        self.sent: list[str] = []
        self.closed_event = asyncio.Event()

    async def recv(self) -> str:
        if not self._frames:
            self.closed_event.set()
            await asyncio.sleep(30)
        return self._frames.pop(0)

    async def send(self, message: str | bytes) -> None:
        self.sent.append(message.decode() if isinstance(message, bytes) else message)

    async def close(self) -> None:
        return None


async def test_slack_credential_validator() -> None:
    api = _FakeSlackApi()
    validator = SlackCredentialValidator(api=api)

    ident = await validator.validate_slack("xoxb-1", "xapp-1")
    assert ident.identity_id == "T123"
    assert ident.bot_user_id == "U999"
    assert ident.display_name == "ovo_slack"

    api.auth_resp = SlackApiResponse(status_code=200, ok=False, data={}, error="invalid_auth")
    with pytest.raises(ChannelCredentialsInvalidError):
        await validator.validate_slack("xoxb-bad", "xapp-1")

    api.auth_resp = SlackApiResponse(status_code=200, ok=True, data={"team_id": "T123", "user_id": "U999"})
    api.sock_resp = SlackApiResponse(status_code=503, ok=False, data={}, error="internal_error")
    with pytest.raises(ChannelCredentialsUnverifiedError):
        await validator.validate_slack("xoxb-1", "xapp-bad")


async def test_slack_adapter_socket_mode_dedupe_and_history() -> None:
    api = _FakeSlackApi()
    frames = [
        # Envelope 1: app_mention in channel
        json.dumps(
            {
                "envelope_id": "env-1",
                "type": "events_api",
                "payload": {
                    "event": {
                        "type": "app_mention",
                        "user": "U_ALICE",
                        "channel": "C001",
                        "ts": "100.1",
                        "text": "<@U999> summarize",
                        "files": [
                            {
                                "name": "notes.txt",
                                "mimetype": "text/plain",
                                "size": 3,
                                "url_private_download": "https://files.slack.com/files-pri/T1/notes.txt",
                            }
                        ],
                    }
                },
            }
        ),
        # Envelope 2: duplicate message event with same (channel, ts) -> deduped
        json.dumps(
            {
                "envelope_id": "env-2",
                "type": "events_api",
                "payload": {
                    "event": {
                        "type": "message",
                        "user": "U_ALICE",
                        "channel": "C001",
                        "ts": "100.1",
                        "text": "<@U999> summarize",
                    }
                },
            }
        ),
        # Envelope 3: DM message
        json.dumps(
            {
                "envelope_id": "env-3",
                "type": "events_api",
                "payload": {
                    "event": {
                        "type": "message",
                        "channel_type": "im",
                        "user": "U_ALICE",
                        "channel": "D001",
                        "ts": "100.2",
                        "text": "hello dm",
                    }
                },
            }
        ),
    ]
    fake_ws = _FakeWs(frames)

    @asynccontextmanager
    async def connector(url: str):
        assert url.startswith("wss://")
        yield fake_ws

    adapter = SlackAdapter(
        bot_token="xoxb-1",
        app_token="xapp-1",
        bot_user_id="U999",
        binding_generation=uuid4(),
        runtime_generation=uuid4(),
        api=api,
        ws_connector=connector,  # type: ignore[arg-type]
    )
    events: list[ChannelEvent] = []

    async def sink(event: ChannelEvent) -> None:
        events.append(event)

    await adapter.start(sink)
    await asyncio.wait_for(fake_ws.closed_event.wait(), timeout=2.0)
    await adapter.stop()

    assert [json.loads(item)["envelope_id"] for item in fake_ws.sent] == [
        "env-1",
        "env-2",
        "env-3",
    ]
    assert len(events) == 2
    assert events[0].platform == "slack"
    assert events[0].conversation_kind == "group"
    assert events[0].text == "summarize"
    assert len(events[0].attachments) == 1
    assert events[1].conversation_kind == "dm"
    assert events[1].text == "hello dm"

    history = await adapter.fetch_recent_context(chat_id="C001", before_message_id="100.1", limit=100)
    assert history.status == "available"
    assert [m.text for m in history.messages] == ["older", "newer"]

    stream = await adapter.open_authenticated_attachment(
        events[0],
        ExternalAttachmentDescriptor(
            "https://files.slack.com/files-pri/T1/notes.txt",
            "notes.txt",
            "text/plain",
            3,
        ),
    )
    assert await stream.read(16) == b"doc"


async def test_slack_delivery_plan_and_execution() -> None:
    api = _FakeSlackApi()

    async def opener(media: ResolvedDeliveryFile) -> _FakeMediaStream:
        assert isinstance(media, _FakeMedia)
        return _FakeMediaStream(media.payload)

    adapter = SlackAdapter(
        bot_token="xoxb-1",
        app_token="xapp-1",
        bot_user_id="U999",
        binding_generation=uuid4(),
        runtime_generation=uuid4(),
        api=api,
        media_opener=opener,
    )
    msg = OutboundMessage(
        delivery_key="slack-deliv-1",
        user_id=uuid4(),
        turn_id=uuid4(),
        origin="final",
        channel="slack",
        chat_id="C001",
        binding_generation=adapter._binding_generation,
        content="a" * 4050,
        media=(_FakeMedia("report.pdf", "application/pdf", 11),),
    )
    plan = adapter.plan_delivery(msg)
    assert [a.kind for a in plan.actions] == ["text_message", "text_message", "file_message"]

    issued = 0

    async def on_issued() -> None:
        nonlocal issued
        issued += 1

    r1 = await adapter.execute_action(plan.actions[0], on_issued=on_issued)
    r2 = await adapter.execute_action(plan.actions[2], on_issued=on_issued)
    assert r1.status == "sent" and r1.platform_message_id == "1700000001.000100"
    assert r2.status == "sent" and r2.platform_message_id == "F999"
    assert issued == 2
    assert api.uploaded_files == [("C001", "report.pdf", b"slack-bytes")]

    api.transport_error_on_send = True
    unk = await adapter.execute_action(
        DeliveryAction(
            kind="text_message",
            visible=True,
            content="hi",
            chat_id="C001",
            idempotency_key=slack_action_key("k", 0),
        ),
        on_issued=on_issued,
    )
    assert unk.status == "unknown"


async def test_slack_adapter_reactions_map_eyes_and_are_best_effort() -> None:
    calls: list[tuple[str, str, str, str]] = []

    class _ReactionApi(_FakeSlackApi):
        async def add_reaction(
            self,
            bot_token: str,
            *,
            channel: str,
            timestamp: str,
            name: str,
        ) -> SlackApiResponse:
            del bot_token
            calls.append(("add", channel, timestamp, name))
            if channel == "boom":
                raise RuntimeError("boom")
            return SlackApiResponse(status_code=200, ok=True, data={"ok": True})

        async def remove_reaction(
            self,
            bot_token: str,
            *,
            channel: str,
            timestamp: str,
            name: str,
        ) -> SlackApiResponse:
            del bot_token
            calls.append(("remove", channel, timestamp, name))
            return SlackApiResponse(status_code=200, ok=True, data={"ok": True})

    adapter = SlackAdapter(
        bot_token="xoxb-1",
        app_token="xapp-1",
        bot_user_id="U999",
        binding_generation=uuid4(),
        runtime_generation=uuid4(),
        api=_ReactionApi(),
    )
    await adapter.add_reaction(chat_id="C001", message_id="1700000001.000100", emoji="👀")
    await adapter.remove_reaction(chat_id="C001", message_id="1700000001.000100", emoji="👀")
    await adapter.add_reaction(chat_id="boom", message_id="1700000002.000100", emoji="👀")

    assert calls == [
        ("add", "C001", "1700000001.000100", "eyes"),
        ("remove", "C001", "1700000001.000100", "eyes"),
        ("add", "boom", "1700000002.000100", "eyes"),
    ]
