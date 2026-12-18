from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.channels.outbound import ChannelOutbound
from openctopus_server.chat.no_reply import NO_REPLY_CONTENT, is_no_reply_content
from openctopus_server.chat.prompt import inject_auto_reply_instruction
from openctopus_server.chat.types import TurnStart
from openctopus_server.db.models import Message, Session, User
from openctopus_server.services import sessions as session_service


class _RecordingRouter:
    def __init__(self) -> None:
        self.delivered: list[object] = []

    async def deliver(self, message, *, session_id=None, assistant_message_id=None):
        del session_id, assistant_message_id
        self.delivered.append(message)


def test_no_reply_detection_accepts_only_pure_silent_marker() -> None:
    assert is_no_reply_content([{"type": "text", "text": "[NO_REPLY]"}])
    assert is_no_reply_content([{"type": "text", "text": "  [NO_REPLY]\n"}])
    assert not is_no_reply_content([{"type": "text", "text": "[NO_REPLY] done"}])
    assert not is_no_reply_content(
        [{"type": "text", "text": "[NO_REPLY]"}, {"type": "text", "text": "extra"}]
    )
    assert not is_no_reply_content([{"type": "tool_use", "id": "1", "name": "x", "input": {}}])
    assert not is_no_reply_content([])


@pytest.mark.asyncio
async def test_outbound_skips_silent_no_reply_delivery() -> None:
    router = _RecordingRouter()
    outbound = ChannelOutbound(router)  # type: ignore[arg-type]
    turn = TurnStart(session_id=uuid4(), turn_id=uuid4(), message_ids=(), effort=None)
    message = Message(
        id=uuid4(),
        session_id=turn.session_id,
        message_kind="assistant",
        content=[dict(block) for block in NO_REPLY_CONTENT],
        delivery_refs=[],
        created_at=datetime.now(UTC),
    )
    await outbound.deliver_final(
        turn=turn,
        assistant=message,
        user_id=uuid4(),
        channel="discord",
        chat_id="chat-1",
        binding_generation=uuid4(),
    )
    assert router.delivered == []

    message.content = [{"type": "text", "text": "Here is the answer"}]
    await outbound.deliver_final(
        turn=turn,
        assistant=message,
        user_id=uuid4(),
        channel="discord",
        chat_id="chat-1",
        binding_generation=uuid4(),
    )
    assert len(router.delivered) == 1


@pytest.mark.asyncio
async def test_unread_ignores_silent_no_reply_assistant_messages(pg_engine) -> None:
    now = datetime.now(UTC)
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        user = User(
            id=uuid4(),
            email=f"{uuid4()}@test.com",
            password_hash="unused",
            name="Owner",
        )
        session = Session(
            id=uuid4(),
            scope="personal",
            user_id=user.id,
            session_key=f"discord:{uuid4()}",
            channel="telegram",
            chat_id="chat-1",
            title="Chat",
            last_read_at=now,
            created_at=now,
        )
        db.add(user)
        await db.flush()
        db.add(session)
        await db.flush()
        silent = Message(
            id=uuid4(),
            session_id=session.id,
            message_kind="assistant",
            content=[dict(block) for block in NO_REPLY_CONTENT],
            delivery_refs=[],
            created_at=now + timedelta(seconds=1),
        )
        db.add(silent)
        await db.commit()

        listed = await session_service.list_owned(
            db, user_id=user.id, limit=10, offset=0
        )
        assert listed[0].unread is False

        normal = Message(
            id=uuid4(),
            session_id=session.id,
            message_kind="assistant",
            content=[{"type": "text", "text": "Visible reply"}],
            delivery_refs=[],
            created_at=now + timedelta(seconds=2),
        )
        db.add(normal)
        await db.commit()
        listed_after = await session_service.list_owned(
            db, user_id=user.id, limit=10, offset=0
        )
        assert listed_after[0].unread is True


def test_auto_reply_instruction_mentions_no_reply_and_guidance() -> None:
    injected = inject_auto_reply_instruction("BASE", "only answer technical questions")
    assert injected.startswith("BASE")
    assert "[NO_REPLY]" in injected
    assert "only answer technical questions" in injected
