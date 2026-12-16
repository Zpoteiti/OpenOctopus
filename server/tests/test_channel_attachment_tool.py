from __future__ import annotations

import base64
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from openctopus_server.channels.adapters.discord import (
    DiscordAdapter,
    DiscordRESTResponse,
)
from openctopus_server.channels.adapters.telegram import _normalize_telegram_message
from openctopus_server.channels.types import ChannelEvent, ExternalAttachmentDescriptor
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.tools.base import ToolContext
from openctopus_server.tools.channel_attachments import (
    MAX_CHANNEL_ATTACHMENT_BYTES,
    ReadChannelAttachmentTool,
)


class _MemoryStream:
    def __init__(self, data: bytes, *, declared_size: int | None = None) -> None:
        self.size = declared_size if declared_size is not None else len(data)
        self._data = data
        self._offset = 0
        self.closed = False

    async def read(self, max_bytes: int) -> bytes:
        chunk = self._data[self._offset : self._offset + max_bytes]
        self._offset += len(chunk)
        return chunk

    async def aclose(self) -> None:
        self.closed = True


class _FakeDiscordAdapter:
    def __init__(self, payload: bytes, descriptor: ExternalAttachmentDescriptor) -> None:
        self.calls: list[tuple[str, str, int]] = []
        self._payload = payload
        self._descriptor = descriptor
        self.last_stream: _MemoryStream | None = None

    async def fetch_message_attachment(
        self,
        *,
        chat_id: str,
        message_id: str,
        attachment_index: int,
    ) -> tuple[ExternalAttachmentDescriptor, _MemoryStream]:
        self.calls.append((chat_id, message_id, attachment_index))
        stream = _MemoryStream(self._payload, declared_size=self._descriptor.size)
        self.last_stream = stream
        return self._descriptor, stream


class _FakeParser:
    def __init__(self, output: str) -> None:
        self.output = output
        self.calls: list[tuple[str, bytes, object]] = []

    async def parse(self, filename: str, data: bytes, *, user_id: object) -> str:
        self.calls.append((filename, data, user_id))
        return self.output


def _ctx(*, channel: str = "discord", chat_id: str = "chat-1", profile: str = "owner_full") -> ToolContext:
    return ToolContext(
        user_id=uuid4(),
        session_id=uuid4(),
        tool_profile=profile,  # type: ignore[arg-type]
        current_channel=channel,  # type: ignore[arg-type]
        current_chat_id=chat_id,
    )


async def test_read_channel_attachment_returns_multimodal_image() -> None:
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"0" * 32
    descriptor = ExternalAttachmentDescriptor(
        source_id="att-1",
        filename="diagram.png",
        content_type="image/png",
        size=len(png_bytes),
    )
    adapter = _FakeDiscordAdapter(png_bytes, descriptor)
    tool = ReadChannelAttachmentTool(adapter_lookup=lambda ch: adapter if ch == "discord" else None)

    ctx = _ctx(channel="discord", chat_id="room-42")
    result = await tool.execute({"message_id": "msg-77", "attachment_index": 1}, ctx)

    assert not result.is_error
    assert adapter.calls == [("room-42", "msg-77", 1)]
    assert adapter.last_stream is not None and adapter.last_stream.closed
    assert isinstance(result.content, list)
    assert "<untrusted_channel_attachment>" in result.content[0]["text"]
    assert result.content[1] == {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": "image/png",
            "data": base64.b64encode(png_bytes).decode("ascii"),
        },
    }


async def test_read_channel_attachment_parses_pdf_and_utf8_text() -> None:
    pdf_bytes = b"%PDF-1.7 fake body"
    pdf_desc = ExternalAttachmentDescriptor(
        source_id="att-pdf",
        filename="report.pdf",
        content_type="application/pdf",
        size=len(pdf_bytes),
    )
    parser = _FakeParser("# Parsed PDF Title\nHello world")
    pdf_adapter = _FakeDiscordAdapter(pdf_bytes, pdf_desc)
    tool = ReadChannelAttachmentTool(
        adapter_lookup=lambda ch: pdf_adapter if ch == "slack" else None,
        document_parser=parser,  # type: ignore[arg-type]
    )

    ctx = _ctx(channel="slack", chat_id="C123")
    res_pdf = await tool.execute({"message_id": "170000.1"}, ctx)
    assert not res_pdf.is_error
    assert isinstance(res_pdf.content, str)
    assert "# Parsed PDF Title" in res_pdf.content
    assert parser.calls == [("report.pdf", pdf_bytes, ctx.user_id)]

    txt_desc = ExternalAttachmentDescriptor(
        source_id="att-txt",
        filename="notes.md",
        content_type="text/markdown",
        size=11,
    )
    txt_adapter = _FakeDiscordAdapter(b"hello notes", txt_desc)
    txt_tool = ReadChannelAttachmentTool(adapter_lookup=lambda _ch: txt_adapter)
    res_txt = await txt_tool.execute({"message_id": "170000.2"}, ctx)
    assert not res_txt.is_error
    assert isinstance(res_txt.content, str)
    assert "<untrusted_channel_attachment>" in res_txt.content
    assert "hello notes" in res_txt.content


async def test_read_channel_attachment_rejects_oversize_non_owner_and_unsupported() -> None:
    tool = ReadChannelAttachmentTool(adapter_lookup=lambda _ch: object())

    non_owner = await tool.execute(
        {"message_id": "1"},
        _ctx(profile="message_only"),
    )
    assert non_owner.is_error and non_owner.code == ErrorCode.TOOL_NOT_ALLOWED

    web_res = await tool.execute({"message_id": "1"}, _ctx(channel="web"))
    assert web_res.is_error and web_res.code == ErrorCode.TOOL_CHANNEL_NOT_CONFIGURED

    no_method_res = await tool.execute({"message_id": "1"}, _ctx(channel="telegram"))
    assert no_method_res.is_error and no_method_res.code == ErrorCode.TOOL_EXEC_FAILED

    big_desc = ExternalAttachmentDescriptor(
        source_id="att-big",
        filename="huge.txt",
        content_type="text/plain",
        size=MAX_CHANNEL_ATTACHMENT_BYTES + 1,
    )
    big_adapter = _FakeDiscordAdapter(b"a", big_desc)
    big_tool = ReadChannelAttachmentTool(adapter_lookup=lambda _ch: big_adapter)
    big_res = await big_tool.execute({"message_id": "9"}, _ctx(channel="discord"))
    assert big_res.is_error and big_res.code == ErrorCode.TOOL_EXEC_FAILED


class _DummyGateway:
    def __init__(self, callback: object) -> None:
        self.callback = callback

    async def start(self, token: str, *, reconnect: bool = True) -> None:
        del token, reconnect

    async def wait_until_ready(self) -> None:
        return None

    async def close(self) -> None:
        return None

    def get_channel(self, channel_id: int) -> object | None:
        del channel_id
        return None

    async def fetch_channel(self, channel_id: int) -> object:
        del channel_id
        raise NotImplementedError


class _DummyRest:
    async def create_message(self, payload: object, *, on_issued: object = None) -> DiscordRESTResponse:
        del payload, on_issued
        return DiscordRESTResponse(status_code=200, message_id=None)

    async def add_reaction(self, *, channel_id: str, message_id: str, emoji: str) -> None:
        del channel_id, message_id, emoji

    async def remove_reaction(self, *, channel_id: str, message_id: str, emoji: str) -> None:
        del channel_id, message_id, emoji

    async def fetch_message(self, *, channel_id: str, message_id: str) -> dict[str, object]:
        del channel_id, message_id
        return {}

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_discord_reply_auto_includes_referenced_attachments() -> None:
    events: list[ChannelEvent] = []
    adapter = DiscordAdapter(
        bot_token="discord-token",
        bot_user_id="999",
        binding_generation=uuid4(),
        runtime_generation=uuid4(),
        gateway_factory=_DummyGateway,  # type: ignore[arg-type]
        rest_client=_DummyRest(),  # type: ignore[arg-type]
    )

    async def sink(event: ChannelEvent) -> None:
        events.append(event)

    adapter._sink = sink
    dm_cls = type("DMChannel", (), {})
    channel = dm_cls()
    channel.id = 555

    referenced = SimpleNamespace(
        id=100,
        author=SimpleNamespace(id=200, bot=False, display_name="Bob", global_name=None, name="bob"),
        webhook_id=None,
        content="original image",
        created_at=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
        attachments=[
            SimpleNamespace(id=7001, filename="photo.webp", content_type="image/webp", size=512),
            SimpleNamespace(id=7002, filename="shared.png", content_type="image/png", size=128),
        ],
    )
    msg = SimpleNamespace(
        id=101,
        channel=channel,
        author=SimpleNamespace(id=201, bot=False, display_name="Alice", global_name=None, name="alice"),
        webhook_id=None,
        mentions=[],
        content="describe that image",
        attachments=[
            SimpleNamespace(id=7002, filename="shared.png", content_type="image/png", size=128),
        ],
        reference=SimpleNamespace(message_id=100, resolved=referenced),
    )

    await adapter._on_message(msg)
    assert len(events) == 1
    event = events[0]
    assert [att.source_id for att in event.attachments] == ["7002", "7001"]
    assert event.attachments[0].source_message_id == "101"
    assert event.attachments[1].source_message_id == "100"
    assert len(event.reply_context) == 1
    assert event.reply_context[0].source_message_id == "100"


def test_telegram_reply_auto_includes_reply_attachments() -> None:
    raw = {
        "message_id": 202,
        "from": {"id": 42, "is_bot": False, "first_name": "Alice"},
        "chat": {"id": 9001, "type": "group", "title": "Team"},
        "text": "@ovo_bot describe this reply photo",
        "photo": [
            {"file_id": "dup_id", "file_size": 200},
        ],
        "reply_to_message": {
            "message_id": 201,
            "date": 1700000000,
            "from": {"id": 43, "is_bot": False, "first_name": "Bob"},
            "caption": "look at this",
            "photo": [
                {"file_id": "small_ref", "file_size": 50},
                {"file_id": "best_ref", "file_size": 500},
            ],
            "document": {
                "file_id": "dup_id",
                "file_name": "dup.png",
                "mime_type": "image/png",
                "file_size": 200,
            },
        },
    }

    event = _normalize_telegram_message(
        raw,
        bot_user_id="1000",
        bot_username="ovo_bot",
        binding_generation=uuid4(),
        runtime_generation=uuid4(),
    )
    assert event is not None
    assert [att.source_id for att in event.attachments] == ["dup_id", "best_ref"]
    assert len(event.reply_context) == 1
    assert event.reply_context[0].source_message_id == "201"
    assert event.reply_context[0].text == "look at this"
