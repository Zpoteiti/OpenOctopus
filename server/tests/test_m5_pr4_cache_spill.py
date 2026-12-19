"""M5-PR4: prompt-cache stability, cache capabilities, reminders, and spill quotas."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.chat.agent import (
    _PERMISSION_MODE_REMINDERS,
    build_agent,
)
from openctopus_server.chat.harness_stores import (
    _TOOLS_OVERFLOW_SESSION_TOTAL_BYTES,
    _TOOLS_OVERFLOW_SINGLE_FILE_BYTES,
    ToolOutputStore,
)
from openctopus_server.chat.prompt import build_system_prompt
from openctopus_server.chat.scope import active_run
from openctopus_server.db.models import Session, ToolOverflow, User


# --- prompt cache stability ----------------------------------------------------


async def test_system_prompt_prefix_is_byte_stable_across_turns(pg_engine: Any) -> None:
    """The static system prompt must not churn between identical turns."""

    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        user = User(
            id=uuid4(),
            email=f"stable-{uuid4()}@test.com",
            password_hash="hash",
            name="Stable",
        )
        db.add(user)
        await db.flush()
        session = Session(
            id=uuid4(),
            user_id=user.id,
            session_key=f"web:{uuid4()}",
            channel="web",
            chat_id=f"chat-{uuid4()}",
            title="Stable",
        )
        db.add(session)
        await db.commit()

    first: str
    second: str
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        first = await build_system_prompt(db, session=session, user=user)
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        second = await build_system_prompt(db, session=session, user=user)

    assert first == second
    assert len(first) > 0


def test_permission_mode_reminders_cover_every_mode() -> None:
    assert set(_PERMISSION_MODE_REMINDERS) == {"read_only", "request_review", "turbo"}
    assert all("Permission mode" in text for text in _PERMISSION_MODE_REMINDERS.values())


async def test_main_agent_carries_cache_and_reminder_capabilities(
    pg_engine: Any,
) -> None:
    from openctopus_server.chat.runner import ChatRuntime

    runtime = ChatRuntime(pg_engine)
    agent = runtime.agent
    flattened: list[str] = []

    def walk(capability: Any) -> None:
        flattened.append(type(capability).__name__)
        inner = getattr(capability, "capabilities", None)
        if inner:
            for item in inner:
                walk(item)
        wrapped = getattr(capability, "wrapped", None)
        if wrapped is not None:
            walk(wrapped)

    root = getattr(agent, "_root_capability", None)
    assert root is not None
    walk(root)
    assert "Caching" in flattened
    assert "WarnOnCacheBusts" in flattened
    assert "SystemReminders" in flattened


# --- tool output spill quotas ---------------------------------------------------


@dataclass
class _FakeRun:
    runtime: Any
    turn: Any
    user_id: UUID


@dataclass
class _FakeRuntime:
    engine: Any


@dataclass
class _FakeTurn:
    session_id: UUID
    turn_id: UUID = field(default_factory=uuid4)


async def test_overflow_store_enforces_single_file_and_session_quota(
    pg_engine: Any,
) -> None:
    user_id = uuid4()
    session_id = uuid4()
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        db.add(User(id=user_id, email=f"spill-{uuid4()}@test.com", password_hash="h", name="SP"))
        await db.flush()
        db.add(
            Session(
                id=session_id,
                user_id=user_id,
                session_key=f"web:{session_id}",
                channel="web",
                chat_id=str(session_id),
                title="Spill",
            )
        )
        await db.commit()

    run = _FakeRun(
        runtime=_FakeRuntime(engine=pg_engine),
        turn=_FakeTurn(session_id=session_id),
        user_id=user_id,
    )
    token = active_run.set(run)  # type: ignore[arg-type]
    store = ToolOutputStore()
    try:
        # Single file cap.
        too_large = b"x" * (_TOOLS_OVERFLOW_SINGLE_FILE_BYTES + 1)
        try:
            await store.write("big", too_large)
            raise AssertionError("single-file cap not enforced")
        except ValueError:
            pass

        # Fill beyond the session total quota; the oldest handles must evict.
        chunk = b"y" * (8 * 1024 * 1024)  # 8 MiB per write
        handles = []
        for index in range(10):  # 80 MiB total written
            handles.append(await store.write(f"chunk-{index}", chunk))

        async with AsyncSession(pg_engine, expire_on_commit=False) as db:
            total = await db.scalar(
                select(func.coalesce(func.sum(func.octet_length(ToolOverflow.data)), 0)).where(
                    ToolOverflow.session_id == session_id
                )
            )
            rows = (
                (
                    await db.execute(
                        select(ToolOverflow.handle).where(
                            ToolOverflow.session_id == session_id
                        )
                    )
                )
                .scalars()
                .all()
            )

        assert int(total or 0) <= _TOOLS_OVERFLOW_SESSION_TOTAL_BYTES
        assert len(rows) <= _TOOLS_OVERFLOW_SESSION_TOTAL_BYTES // (8 * 1024 * 1024)
        # The newest write always survives.
        assert handles[-1] in rows
    finally:
        active_run.reset(token)