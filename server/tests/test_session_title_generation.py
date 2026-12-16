from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.chat.runner import ChatRuntime
from openctopus_server.db.models import Message, Session, SystemConfig, User


async def test_web_session_title_generation_updates_new_chat_only(
    pg_engine,
    user_client,
    monkeypatch,
) -> None:
    del user_client
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        user = (await db.scalars(select(User).where(User.email == "user@test.com"))).one()
        web_new = Session(
            id=uuid4(),
            user_id=user.id,
            session_key=f"web:{uuid4()}",
            channel="web",
            chat_id="web",
            title="New chat",
        )
        web_named = Session(
            id=uuid4(),
            user_id=user.id,
            session_key=f"web:{uuid4()}",
            channel="web",
            chat_id="web",
            title="Custom Title",
        )
        discord_session = Session(
            id=uuid4(),
            user_id=user.id,
            session_key=f"discord:{uuid4()}",
            channel="discord",
            chat_id="12345",
            title="New chat",
        )
        db.add_all([web_new, web_named, discord_session])
        await db.flush()
        db.add_all(
            [
                SystemConfig(key=k, value=v)
                for k, v in {
                    "llm_endpoint": "http://fixture.test",
                    "llm_model": "fixture",
                    "llm_api_key": "fixture",
                }.items()
            ]
        )
        msg1 = Message(
            id=uuid4(),
            session_id=web_new.id,
            message_kind="human",
            content=[{"type": "text", "text": "Check my home router configuration"}],
            sender_id=str(user.id),
            sender_classification="owner",
            ingress_tool_profile="owner_full",
            created_at=datetime.now(UTC),
        )
        msg2 = Message(
            id=uuid4(),
            session_id=web_new.id,
            message_kind="assistant",
            content=[{"type": "text", "text": "Sure!"}],
            created_at=datetime.now(UTC),
        )
        db.add_all([msg1, msg2])
        await db.commit()

    calls: list[str] = []

    async def fake_generate_title(**kwargs: object) -> str | None:
        calls.append(str(kwargs["user_message"]))
        return "Home router configuration"

    monkeypatch.setattr(
        "openctopus_server.chat.runner.generate_session_title",
        fake_generate_title,
    )

    class _Provider:
        def native_model(self, config: object) -> object:
            return object()

        async def close(self) -> None:
            return None

    runtime = ChatRuntime(pg_engine, provider_factory=lambda _: _Provider())  # type: ignore[arg-type,return-value]
    try:
        await runtime._generate_and_save_web_session_title(
            session_id=web_new.id,
            user_id=user.id,
            turn_message_ids=(msg1.id,),
            assistant_text="Sure!",
        )
        await runtime._generate_and_save_web_session_title(
            session_id=web_named.id,
            user_id=user.id,
            turn_message_ids=(),
            assistant_text="Sure!",
        )
        await runtime._generate_and_save_web_session_title(
            session_id=discord_session.id,
            user_id=user.id,
            turn_message_ids=(),
            assistant_text="Sure!",
        )
    finally:
        await runtime.close()

    assert calls == ["Check my home router configuration"]
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        assert (await db.get(Session, web_new.id)).title == "Home router configuration"  # type: ignore[union-attr]
        assert (await db.get(Session, web_named.id)).title == "Custom Title"  # type: ignore[union-attr]
        assert (await db.get(Session, discord_session.id)).title == "New chat"  # type: ignore[union-attr]
