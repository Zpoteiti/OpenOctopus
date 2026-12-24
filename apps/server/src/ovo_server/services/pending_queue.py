"""DB-backed pending message queue & session advisory locks (Step 5 Wave 5B Item 7).

Provides cross-replica safe message queueing while an agent turn is running:
- ``enqueue_pending``: insert a queued follow-up (with optional paired Message row).
- ``withdraw_pending``: atomic ``DELETE ... WHERE status='queued' RETURNING *``
  so Edit/withdraw never races with dispatch.
- ``mark_pending_interrupt``: atomic ``UPDATE ... SET priority=1`` to steer next.
- ``drain_next_batch``: lock and pop the next turn's batch, merging consecutive
  queued rows ONLY when they share the same ``user_id`` (in group chats,
  different invokers are NEVER merged).
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from ovo_server.core.db import Database
from ovo_server.models import Message, SessionPendingMessage


def session_control_subject(
    prefix: str, team_id: str | uuid.UUID, session_id: str | uuid.UUID
) -> str:
    """NATS subject carrying real-time ``run.interrupt`` control signals."""
    return f"{prefix}.v2.team.{team_id}.session.{session_id}.control"


@asynccontextmanager
async def advisory_lock(
    database: Database,
    lock_name: str,
    *,
    try_only: bool = False,
    ttl_seconds: float = 180.0,
    wait_timeout: float = 180.0,
) -> AsyncIterator[bool]:
    """Acquire a cross-replica lease via ``session_turn_leases``.

    Holds ZERO PostgreSQL connections while the body (e.g. an LLM turn) runs:
    acquire and release are single short-lived atomic statements (<1 ms each),
    preventing connection-pool exhaustion under high concurrency.
    """
    holder_id = uuid.uuid4()
    deadline = time.monotonic() + wait_timeout
    acquired = False

    acquire_sql = text(
        """
        INSERT INTO session_turn_leases (lock_name, holder_id, expires_at)
        VALUES (:lock_name, :holder_id, :expires_at)
        ON CONFLICT (lock_name) DO UPDATE
          SET holder_id = EXCLUDED.holder_id,
              expires_at = EXCLUDED.expires_at
          WHERE session_turn_leases.expires_at < :now
        RETURNING holder_id
        """
    )
    renew_sql = text(
        """
        UPDATE session_turn_leases
           SET expires_at = :expires_at
         WHERE lock_name = :lock_name AND holder_id = :holder_id
        """
    )
    release_sql = text(
        "DELETE FROM session_turn_leases WHERE lock_name = :lock_name AND holder_id = :holder_id"
    )

    while True:
        now = datetime.now(UTC)
        expires_at = now + timedelta(seconds=ttl_seconds)
        async with database.session() as db:
            returned = (
                await db.execute(
                    acquire_sql,
                    {
                        "lock_name": lock_name,
                        "holder_id": holder_id,
                        "expires_at": expires_at,
                        "now": now,
                    },
                )
            ).scalar_one_or_none()
            await db.commit()
        if returned == holder_id:
            acquired = True
            break
        if try_only:
            yield False
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"timed out waiting for lease {lock_name}")
        await asyncio.sleep(0.05)

    renew_interval = max(1.0, ttl_seconds / 3.0)

    async def _renew_loop() -> None:
        while True:
            await asyncio.sleep(renew_interval)
            new_expiry = datetime.now(UTC) + timedelta(seconds=ttl_seconds)
            try:
                async with database.session() as db:
                    await db.execute(
                        renew_sql,
                        {
                            "lock_name": lock_name,
                            "holder_id": holder_id,
                            "expires_at": new_expiry,
                        },
                    )
                    await db.commit()
            except Exception:  # noqa: BLE001 — best-effort heartbeat
                continue

    renew_task = asyncio.create_task(_renew_loop())
    try:
        yield acquired
    finally:
        renew_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await renew_task
        async with database.session() as db:
            await db.execute(
                release_sql, {"lock_name": lock_name, "holder_id": holder_id}
            )
            await db.commit()


async def enqueue_pending(
    db: AsyncSession,
    *,
    session_id: uuid.UUID,
    team_id: uuid.UUID,
    user_id: uuid.UUID,
    message_id: uuid.UUID | None,
    content: str,
    attachments: list[str] | None = None,
    connection_id: uuid.UUID | None = None,
    model_name: str | None = None,
    variant: str | None = None,
    priority: int = 0,
) -> SessionPendingMessage:
    row = SessionPendingMessage(
        session_id=session_id,
        team_id=team_id,
        user_id=user_id,
        message_id=message_id,
        content=content,
        attachments=list(attachments) if attachments else None,
        connection_id=connection_id,
        model_name=model_name,
        variant=variant,
        status="queued",
        priority=priority,
    )
    db.add(row)
    await db.flush()
    return row


async def list_pending(
    db: AsyncSession, *, session_id: uuid.UUID, team_id: uuid.UUID
) -> list[SessionPendingMessage]:
    result = await db.execute(
        select(SessionPendingMessage)
        .where(
            SessionPendingMessage.session_id == session_id,
            SessionPendingMessage.team_id == team_id,
            SessionPendingMessage.status == "queued",
        )
        .order_by(
            SessionPendingMessage.priority.desc(),
            SessionPendingMessage.created_at.asc(),
            SessionPendingMessage.id.asc(),
        )
    )
    return list(result.scalars().all())


async def withdraw_pending(
    db: AsyncSession,
    *,
    pending_id: uuid.UUID,
    session_id: uuid.UUID,
    team_id: uuid.UUID,
    user_id: uuid.UUID,
) -> SessionPendingMessage | None:
    """Atomically withdraw a queued pending message (returns None if raced/missing)."""
    deleted = (
        await db.execute(
            delete(SessionPendingMessage)
            .where(
                SessionPendingMessage.id == pending_id,
                SessionPendingMessage.session_id == session_id,
                SessionPendingMessage.team_id == team_id,
                SessionPendingMessage.user_id == user_id,
                SessionPendingMessage.status == "queued",
            )
            .returning(SessionPendingMessage)
        )
    ).scalar_one_or_none()
    if deleted is None:
        return None
    if deleted.message_id is not None:
        await db.execute(
            delete(Message).where(
                Message.id == deleted.message_id,
                Message.session_id == session_id,
                Message.team_id == team_id,
            )
        )
    await db.flush()
    return deleted


async def mark_pending_interrupt(
    db: AsyncSession,
    *,
    pending_id: uuid.UUID,
    session_id: uuid.UUID,
    team_id: uuid.UUID,
    user_id: uuid.UUID,
) -> SessionPendingMessage | None:
    """Promote a still-queued pending message to interrupt/steer priority."""
    updated = (
        await db.execute(
            update(SessionPendingMessage)
            .where(
                SessionPendingMessage.id == pending_id,
                SessionPendingMessage.session_id == session_id,
                SessionPendingMessage.team_id == team_id,
                SessionPendingMessage.user_id == user_id,
                SessionPendingMessage.status == "queued",
            )
            .values(priority=1)
            .returning(SessionPendingMessage)
        )
    ).scalar_one_or_none()
    await db.flush()
    return updated


async def drain_next_batch(
    db: AsyncSession, *, session_id: uuid.UUID
) -> list[SessionPendingMessage]:
    """Lock and dispatch the next run's batch.

    Merges consecutive queued items ONLY when they belong to the same
    ``user_id``; different invokers in a group chat always run in separate turns.
    """
    rows = list(
        (
            await db.execute(
                select(SessionPendingMessage)
                .where(
                    SessionPendingMessage.session_id == session_id,
                    SessionPendingMessage.status == "queued",
                )
                .order_by(
                    SessionPendingMessage.priority.desc(),
                    SessionPendingMessage.created_at.asc(),
                    SessionPendingMessage.id.asc(),
                )
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return []

    batch_user_id = rows[0].user_id
    batch: list[SessionPendingMessage] = []
    for row in rows:
        if row.user_id != batch_user_id:
            break
        row.status = "dispatched"
        batch.append(row)

    message_ids = [r.message_id for r in batch if r.message_id is not None]
    if message_ids:
        dispatched_at = datetime.now(UTC)
        messages = (
            await db.execute(select(Message).where(Message.id.in_(message_ids)))
        ).scalars().all()
        for msg in messages:
            # Stamp dispatch time so steering follow-ups sit strictly after
            # prior turn tool calls / intermediate output in history.
            msg.created_at = dispatched_at
            if isinstance(msg.detail, dict):
                new_detail: dict[str, Any] = dict(msg.detail)
                new_detail.pop("status", None)
                new_detail["delivery"] = "dispatched"
                msg.detail = new_detail
            else:
                msg.detail = {"delivery": "dispatched"}

    await db.flush()
    return batch


def merge_batch_content(batch: list[SessionPendingMessage]) -> tuple[str, list[str]]:
    """Combine a same-user batch into one turn text + ordered attachments."""
    content = "\n\n".join(row.content for row in batch)
    attachments: list[str] = []
    for row in batch:
        if row.attachments:
            attachments.extend(str(p) for p in row.attachments)
    return content, attachments
