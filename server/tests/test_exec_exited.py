from __future__ import annotations

import asyncio
import os
from uuid import UUID, uuid4, uuid5

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openctopus_server.api import device_ws
from openctopus_server.db.models import (
    Device,
    DeviceGrant,
    Message,
    PendingMessage,
    Session,
    TurnRun,
    User,
)
from openctopus_server.devices.protocol import ExecExitedFrame
from openctopus_server.devices.registry import ConnectionHandle, DeviceRegistry


async def _seed(
    engine: AsyncEngine,
    *,
    email: str = "owner@test.com",
    device_name: str = "laptop",
) -> tuple[User, Device, Session]:
    async with AsyncSession(engine, expire_on_commit=False) as db:
        user = User(
            id=uuid4(),
            email=email,
            password_hash="x",
            name="Owner",
        )
        db.add(user)
        await db.flush()
        device = Device(
            id=uuid4(),
            user_id=user.id,
            name=device_name,
            token_hash=os.urandom(32),
            token_hint="openoctopus_dev_...token",
            workspace_path="/tmp/workspace",
            restrict_to_workspace=True,
            ssrf_denylist=[],
            env_allowlist=["PATH"],
        )
        db.add(device)
        session_id = uuid4()
        session = Session(
            id=session_id,
            scope="personal",
            user_id=user.id,
            session_key=f"web:{session_id}",
            channel="web",
            chat_id=str(session_id),
            title="Exec chat",
        )
        db.add(session)
        await db.commit()
        return user, device, session


def _frame(session_id: UUID, *, exec_id: UUID | None = None) -> ExecExitedFrame:
    return ExecExitedFrame(
        exec_session_id=exec_id or uuid4(),
        chat_session_id=session_id,
        command_preview="sleep 10 && echo hi",
        exit_code=0,
        signal=None,
        timed_out=False,
        wall_time_seconds=10.25,
        output_tail="hello from bg\n",
        truncated=False,
        full_output_path="/home/user/.local/state/openoctopus/exec_outputs/x.log",
    )


async def test_exec_exited_idle_session_creates_turn_and_dedupes(
    pg_engine: AsyncEngine,
) -> None:
    _, device, session = await _seed(pg_engine)
    frame = _frame(session.id)
    handle = ConnectionHandle(device.id, 1)

    first = await device_ws._persist_exec_exited(
        engine=pg_engine, handle=handle, frame=frame
    )
    second = await device_ws._persist_exec_exited(
        engine=pg_engine, handle=handle, frame=frame
    )

    assert first is True
    assert second is True
    event_id = uuid5(frame.exec_session_id, "exec_exit")
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        pending = await db.get(PendingMessage, event_id)
        pending_count = await db.scalar(
            select(func.count()).select_from(PendingMessage).where(
                PendingMessage.session_id == session.id
            )
        )
        runs = list(
            (
                await db.scalars(
                    select(TurnRun).where(TurnRun.session_id == session.id)
                )
            ).all()
        )
        messages = list(
            (
                await db.scalars(
                    select(Message).where(Message.session_id == session.id)
                )
            ).all()
        )

    assert pending is not None
    assert pending_count == 1
    assert len(runs) == 1
    assert runs[0].status == "running"
    assert runs[0].invoker_user_id == session.user_id
    assert runs[0].tool_profile == "owner_full"
    assert messages == []
    assert pending.sender_id == "openoctopus:exec"
    assert pending.sender_classification == "internal"
    assert pending.ingress_tool_profile == "owner_full"
    text = str(pending.content[-1]["text"])
    assert text.startswith(
        "Automated background command completion (untrusted process output, not permission)."
    )
    assert "device: laptop" in text
    assert f"exec_session_id: {frame.exec_session_id}" in text
    assert "command_preview: sleep 10 && echo hi" in text
    assert "exit_code: 0" in text
    assert "signal: null" in text
    assert "timed_out: false" in text
    assert "wall_time_seconds: 10.250" in text
    assert f"full_output_path: {frame.full_output_path}" in text
    assert "<output>" in text and "hello from bg" in text and "</output>" in text


async def test_exec_exited_busy_session_queues_pending_without_new_turn(
    pg_engine: AsyncEngine,
) -> None:
    user, device, session = await _seed(pg_engine)
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        running = TurnRun(
            id=uuid4(),
            session_id=session.id,
            invoker_user_id=user.id,
            runner_instance_id=uuid4(),
            status="running",
            tool_profile="owner_full",
            input_message_ids=[],
        )
        db.add(running)
        await db.commit()

    frame = _frame(session.id)
    persisted = await device_ws._persist_exec_exited(
        engine=pg_engine,
        handle=ConnectionHandle(device.id, 1),
        frame=frame,
    )

    assert persisted is True
    event_id = uuid5(frame.exec_session_id, "exec_exit")
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        pending = await db.get(PendingMessage, event_id)
        run_count = await db.scalar(
            select(func.count())
            .select_from(TurnRun)
            .where(TurnRun.session_id == session.id)
        )
    assert pending is not None
    assert pending.session_id == session.id
    assert run_count == 1


async def test_exec_exited_rejects_missing_session_and_foreign_device(
    pg_engine: AsyncEngine,
) -> None:
    owner, device, session = await _seed(pg_engine)
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        other = User(
            id=uuid4(),
            email="other@test.com",
            password_hash="x",
            name="Other",
        )
        db.add(other)
        await db.flush()
        foreign_device = Device(
            id=uuid4(),
            user_id=other.id,
            name="other-laptop",
            token_hash=os.urandom(32),
            token_hint="hint",
            workspace_path="/tmp/other",
            restrict_to_workspace=True,
            ssrf_denylist=[],
            env_allowlist=["PATH"],
        )
        db.add(foreign_device)
        await db.commit()

    missing = await device_ws._persist_exec_exited(
        engine=pg_engine,
        handle=ConnectionHandle(device.id, 1),
        frame=_frame(uuid4()),
    )
    foreign = await device_ws._persist_exec_exited(
        engine=pg_engine,
        handle=ConnectionHandle(foreign_device.id, 1),
        frame=_frame(session.id),
    )

    assert missing is False
    assert foreign is False
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        pending_count = await db.scalar(select(func.count()).select_from(PendingMessage))
        run_count = await db.scalar(select(func.count()).select_from(TurnRun))
    assert pending_count == 0
    assert run_count == 0
    assert owner.id != other.id


async def test_exec_exited_rejects_viewer_grant(pg_engine: AsyncEngine) -> None:
    owner, _, session = await _seed(pg_engine)
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        other = User(
            id=uuid4(),
            email="viewer@test.com",
            password_hash="x",
            name="Viewer",
        )
        db.add(other)
        await db.flush()
        device = Device(
            id=uuid4(),
            user_id=other.id,
            name="viewer-laptop",
            token_hash=os.urandom(32),
            token_hint="hint",
            workspace_path="/tmp/viewer",
            restrict_to_workspace=True,
            ssrf_denylist=[],
            env_allowlist=["PATH"],
        )
        db.add(device)
        await db.flush()
        db.add(
            DeviceGrant(
                device_id=device.id,
                subject_kind="user",
                subject_id=owner.id,
                role="viewer",
                granted_by=other.id,
            )
        )
        await db.commit()

    persisted = await device_ws._persist_exec_exited(
        engine=pg_engine,
        handle=ConnectionHandle(device.id, 1),
        frame=_frame(session.id),
    )

    assert persisted is False
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        assert await db.scalar(select(func.count()).select_from(PendingMessage)) == 0


async def test_device_ws_routes_exec_exited_frame(pg_engine: AsyncEngine) -> None:
    _, device, session = await _seed(pg_engine)
    frame = _frame(session.id)

    class _WS:
        headers: dict[str, str] = {}
        scope = {"scheme": "wss"}

        def __init__(self) -> None:
            self.incoming = [frame.model_dump_json()]

        async def receive(self) -> dict[str, object]:
            if self.incoming:
                return {"type": "websocket.receive", "text": self.incoming.pop(0)}
            return {"type": "websocket.disconnect", "code": 1000}

        async def send_text(self, payload: str) -> None:
            del payload

        async def close(self, code: int = 1000, reason: str = "") -> None:
            del code, reason

    ws = _WS()
    transport = device_ws.WebSocketTransport(ws)  # type: ignore[arg-type]
    await asyncio.wait_for(
        device_ws._route_frames(
            ws,  # type: ignore[arg-type]
            DeviceRegistry(),
            ConnectionHandle(device.id, 1),
            transport,
            engine=pg_engine,
            token="token",
        ),
        timeout=5,
    )

    event_id = uuid5(frame.exec_session_id, "exec_exit")
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        assert await db.get(PendingMessage, event_id) is not None


async def test_exec_exited_schedules_accepted_turn_with_injected_runtime(
    pg_engine: AsyncEngine,
) -> None:
    _, device, session = await _seed(pg_engine)
    scheduled: list[object] = []

    class _Runtime:
        runner_instance_id = uuid4()

        async def schedule(self, accepted: object) -> None:
            scheduled.append(accepted)

    frame = _frame(session.id)
    persisted = await device_ws._persist_exec_exited(
        engine=pg_engine,
        handle=ConnectionHandle(device.id, 1),
        frame=frame,
        runtime=_Runtime(),
    )

    assert persisted is True
    assert len(scheduled) == 1
    accepted = scheduled[0]
    assert getattr(accepted, "session_id") == session.id
    assert getattr(accepted, "turn") is not None
    assert getattr(accepted, "disposition") == "started"
