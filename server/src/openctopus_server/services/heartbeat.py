from __future__ import annotations

import asyncio
from contextlib import AbstractAsyncContextManager
from dataclasses import replace
from typing import Protocol
from uuid import UUID, uuid5

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openctopus_server.async_utils import await_future_cancellation_safe
from openctopus_server.automations.heartbeat import (
    HeartbeatPhaseTwoRequest,
    build_heartbeat_phase_two_text,
)
from openctopus_server.chat.types import AcceptedMessage
from openctopus_server.db.models import Message, PendingMessage
from openctopus_server.services.inbound import heartbeat_inbound, lock_inbound_identity
from openctopus_server.services.messages import publish_inbound_locked


class HeartbeatPublishingRuntime(Protocol):
    runner_instance_id: UUID

    def session_operation(self, session_id: UUID) -> AbstractAsyncContextManager[None]: ...

    async def schedule(self, accepted: AcceptedMessage) -> None: ...


async def publish_heartbeat_phase_two(
    engine: AsyncEngine,
    runtime: HeartbeatPublishingRuntime,
    request: HeartbeatPhaseTwoRequest,
) -> bool:
    """Atomically publish one selected pulse and hand its turn to ChatRuntime."""
    task = asyncio.create_task(
        _publish_heartbeat_phase_two(engine, runtime, request),
        name=f"heartbeat-publish-{request.user_id}",
    )
    return await await_future_cancellation_safe(task)


async def _publish_heartbeat_phase_two(
    engine: AsyncEngine,
    runtime: HeartbeatPublishingRuntime,
    request: HeartbeatPhaseTwoRequest,
) -> bool:
    session_target_id = (
        request.channel_binding_id
        if request.channel_binding_id is not None
        else request.user_id
    )
    async with runtime.session_operation(session_target_id):
        async with AsyncSession(engine, expire_on_commit=False) as db:
            inbound = heartbeat_inbound(
                owner_user_id=request.user_id,
                channel_binding_id=request.channel_binding_id,
                content=[
                    {
                        "type": "text",
                        "text": build_heartbeat_phase_two_text(request),
                    }
                ],
            )
            message_id = uuid5(
                session_target_id,
                "heartbeat:" + request.now_utc.isoformat(),
            )
            inbound = replace(inbound, message_id=message_id, source_message_id=str(message_id))
            try:
                if await lock_inbound_identity(db, inbound) is None:
                    await db.rollback()
                    return False
                if await db.get(Message, message_id) is not None or await db.get(PendingMessage, message_id) is not None:
                    return True
                accepted = await publish_inbound_locked(
                    db,
                    inbound=inbound,
                    title=(
                        "Channel Heartbeat"
                        if request.channel_binding_id is not None
                        else "Heartbeat"
                    ),
                    runner_instance_id=runtime.runner_instance_id,
                    queue_if_busy=False,
                )
                if accepted is None:
                    await db.rollback()
                    return False
                await db.commit()
            except Exception:
                await db.rollback()
                raise
        await runtime.schedule(accepted)
        return True

