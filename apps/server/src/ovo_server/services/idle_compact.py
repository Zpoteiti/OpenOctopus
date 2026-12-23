"""Idle warm-cache auto-compaction for long-running sessions.

After a clean agent turn finishes, the session stays untouched while the
provider prompt cache is still warm (~5 minute TTL).  Waiting ~4 minutes and
compacting ONCE when the thread context is large enough (default >= 40K
tokens) reads the warm cache instead of paying a cold 100K-700K-token read
hours later.

Design invariants:

- One pending timer task per ``session_id`` (a new turn cancels & replaces it).
- Cross-replica safe: the existing ``session_turn:{session_id}`` try-only lease
  is acquired before any state read/compaction, and the HITL state lives in
  PostgreSQL.  If another replica is busy we skip cleanly, never contend.
- No DB session is held across the summarization LLM call.
- The existing :meth:`AgentRuntime.compact_session` helper (and therefore the
  existing DeepAgents summarizer + ``session.compacted`` event) is reused.
- Model resolution always requests ``required_capability="chat"`` so a
  voice/STT/fast-decision connection is never selected.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from ovo_server.agent.runtime import AgentRuntime, RunRequest
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus
from ovo_server.models import Session, User
from ovo_server.services import pending_queue, session_service

logger = logging.getLogger(__name__)

#: Lease TTL while the summarization LLM call is in flight.  The lease helper
#: holds zero PostgreSQL connections while the body runs.
_COMPACT_LOCK_TTL_SECONDS = 600.0


@dataclass(frozen=True)
class IdleCompactTarget:
    """Everything needed to compact one session after its idle timer fires."""

    team_id: uuid.UUID
    session_id: uuid.UUID
    user_id: uuid.UUID
    permission_mode: str = "request_review"
    thread_id: uuid.UUID | None = None
    wake_queue: Callable[[], Awaitable[None]] | None = None


@dataclass(frozen=True)
class _SessionMeta:
    team_id: uuid.UUID
    thread_id: uuid.UUID
    is_group: bool
    connection_id: uuid.UUID | None
    model_name: str | None
    variant: str | None


class IdleCompactManager:
    """Owns the per-session idle timers for one process."""

    def __init__(self, *, sleep_fn: Callable[[float], Awaitable[None]] | None = None) -> None:
        self._sleep = sleep_fn or asyncio.sleep
        self._tasks: dict[uuid.UUID, asyncio.Task[None]] = {}
        # session_id -> checkpoint/message signature that was idle-compacted.
        self._compacted_signatures: dict[uuid.UUID, str] = {}

    # -- public API -------------------------------------------------------------

    async def schedule(
        self,
        *,
        database: Database,
        bus: NatsBus,
        settings: Settings,
        target: IdleCompactTarget,
    ) -> bool:
        """Cancel any pending timer for the session and arm a fresh one."""
        await self.cancel(target.session_id)
        if not settings.idle_compact_enabled or settings.idle_compact_after_seconds <= 0:
            logger.info(
                "idle_compact skipped session=%s reason=disabled",
                target.session_id,
            )
            return False
        task = asyncio.create_task(
            self._timer(database, bus, settings, target),
            name=f"idle-compact-{target.session_id}",
        )
        self._tasks[target.session_id] = task
        return True

    async def cancel(self, session_id: uuid.UUID, *, clear_compacted: bool = True) -> bool:
        """Cancel a pending/running idle compact and reset the idle cycle."""
        if clear_compacted:
            self._compacted_signatures.pop(session_id, None)
        task = self._tasks.pop(session_id, None)
        if task is None or task.done():
            return False
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
        return True

    async def shutdown(self) -> None:
        """Cancel every pending timer (called from the ASGI lifespan)."""
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._compacted_signatures.clear()

    def reset_for_tests(self) -> None:
        """Drop in-memory state (test seam; does not cancel running tasks)."""
        self._tasks.clear()
        self._compacted_signatures.clear()

    def is_pending(self, session_id: uuid.UUID) -> bool:
        task = self._tasks.get(session_id)
        return task is not None and not task.done()

    def compacted_signature(self, session_id: uuid.UUID) -> str | None:
        return self._compacted_signatures.get(session_id)

    # -- timer internals --------------------------------------------------------

    async def _timer(
        self,
        database: Database,
        bus: NatsBus,
        settings: Settings,
        target: IdleCompactTarget,
    ) -> None:
        current = asyncio.current_task()
        try:
            await self._sleep(float(settings.idle_compact_after_seconds))
            await self._maybe_compact(database, bus, settings, target)
            await self._forget_task(target.session_id, current)
            if target.wake_queue is not None and await self._has_pending(
                database, target
            ):
                with contextlib.suppress(Exception):
                    await target.wake_queue()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — idle maintenance must never crash
            logger.warning(
                "idle_compact failed session=%s error_type=%s",
                target.session_id,
                type(exc).__name__,
            )
        finally:
            await self._forget_task(target.session_id, current)

    async def _forget_task(
        self, session_id: uuid.UUID, task: asyncio.Task[Any] | None
    ) -> None:
        if task is not None and self._tasks.get(session_id) is task:
            self._tasks.pop(session_id, None)

    async def _has_pending(self, database: Database, target: IdleCompactTarget) -> bool:
        try:
            async with database.session() as db:
                remaining = await pending_queue.list_pending(
                    db, session_id=target.session_id, team_id=target.team_id
                )
                await db.commit()
            return bool(remaining)
        except Exception:  # noqa: BLE001 — best-effort wake check
            return False

    async def _maybe_compact(
        self,
        database: Database,
        bus: NatsBus,
        settings: Settings,
        target: IdleCompactTarget,
    ) -> str:
        """Run every guard, then compact via the existing runtime helper."""
        session_id = target.session_id
        if not settings.idle_compact_enabled or settings.idle_compact_after_seconds <= 0:
            logger.info("idle_compact skipped session=%s reason=disabled", session_id)
            return "disabled"

        lock_name = f"session_turn:{session_id}"
        async with pending_queue.advisory_lock(
            database,
            lock_name,
            try_only=True,
            ttl_seconds=_COMPACT_LOCK_TTL_SECONDS,
        ) as acquired:
            if not acquired:
                logger.info(
                    "idle_compact skipped session=%s reason=lock_busy",
                    session_id,
                )
                return "lock_busy"

            meta = await _load_session_meta(database, target)
            if meta is None:
                logger.info(
                    "idle_compact skipped session=%s reason=session_missing",
                    session_id,
                )
                return "session_missing"
            if target.thread_id is not None and meta.thread_id != target.thread_id:
                logger.info(
                    "idle_compact skipped session=%s reason=thread_changed",
                    session_id,
                )
                return "thread_changed"

            runtime = AgentRuntime(database, bus, settings)
            pending_approval = await runtime.get_pending_approval(
                session_id, thread_id=meta.thread_id
            )
            if pending_approval is not None:
                logger.info(
                    "idle_compact skipped session=%s reason=pending_hitl",
                    session_id,
                )
                return "pending_hitl"

            info = await runtime.get_thread_context_info(meta.thread_id)
            if bool(info.get("has_interrupt")):
                logger.info(
                    "idle_compact skipped session=%s reason=pending_hitl",
                    session_id,
                )
                return "pending_hitl"

            checkpoint_id = info.get("checkpoint_id")
            message_count = int(info.get("message_count") or 0)
            estimated_tokens = int(info.get("estimated_tokens") or 0)
            signature = f"{meta.thread_id}:{checkpoint_id}:{message_count}"
            if self._compacted_signatures.get(session_id) == signature:
                logger.info(
                    "idle_compact skipped session=%s reason=already_compacted "
                    "tokens=%d messages=%d",
                    session_id,
                    estimated_tokens,
                    message_count,
                )
                return "already_compacted"

            min_tokens = int(settings.idle_compact_min_tokens)
            if estimated_tokens < min_tokens:
                logger.info(
                    "idle_compact skipped session=%s reason=below_min_tokens "
                    "tokens=%d min_tokens=%d messages=%d",
                    session_id,
                    estimated_tokens,
                    min_tokens,
                    message_count,
                )
                return "below_min_tokens"

            try:
                resolved = await _resolve_chat_model(database, settings, target, meta)
                from ovo_server.agent.model_router import build_chat_model

                model = build_chat_model(resolved)
            except Exception as exc:  # noqa: BLE001 — no model / stale config
                logger.info(
                    "idle_compact skipped session=%s reason=no_model error_type=%s",
                    session_id,
                    type(exc).__name__,
                )
                return "no_model"

            request = RunRequest(
                team_id=meta.team_id,
                session_id=session_id,
                user_id=target.user_id,
                content="",
                permission_mode=target.permission_mode,
                thread_id=meta.thread_id,
                is_group=meta.is_group,
            )
            result = await runtime.compact_session(request, model=model)
            if bool(result.get("compacted")):
                self._compacted_signatures[session_id] = signature
                logger.info(
                    "idle_compact completed session=%s tokens=%d messages=%d",
                    session_id,
                    estimated_tokens,
                    message_count,
                )
                return "completed"
            reason = str(result.get("reason") or "not_compacted")
            logger.info(
                "idle_compact skipped session=%s reason=%s tokens=%d messages=%d",
                session_id,
                reason,
                estimated_tokens,
                message_count,
            )
            return reason


async def _load_session_meta(
    database: Database, target: IdleCompactTarget
) -> _SessionMeta | None:
    """Short DB read: session thread + active member/user model preferences."""
    async with database.session() as db:
        row = await db.get(Session, target.session_id)
        if row is None or row.team_id != target.team_id:
            await db.commit()
            return None
        member = await session_service.get_session_member(
            db, session_id=target.session_id, user_id=target.user_id
        )
        connection_id = member.model_connection_id if member is not None else None
        model_name = member.model_name if member is not None else None
        variant = member.model_variant if member is not None else None
        if connection_id is None:
            user = await db.get(User, target.user_id)
            if user is not None and user.last_model_connection_id is not None:
                connection_id = user.last_model_connection_id
                model_name = user.last_model_name
                variant = user.last_model_variant
        meta = _SessionMeta(
            team_id=row.team_id,
            thread_id=session_service.effective_thread_id(row),
            is_group=bool(row.is_group),
            connection_id=connection_id,
            model_name=model_name,
            variant=variant,
        )
        await db.commit()
        return meta


async def _resolve_chat_model(
    database: Database,
    settings: Settings,
    target: IdleCompactTarget,
    meta: _SessionMeta,
) -> Any:
    """Resolve the session's active chat model (``required_capability='chat'``)."""
    from ovo_server.services.model_resolver import resolve_model_config

    async with database.session() as db:
        resolved = await resolve_model_config(
            db,
            settings,
            team_id=meta.team_id,
            user_id=target.user_id,
            connection_id=meta.connection_id,
            model_name=meta.model_name,
            variant=meta.variant,
            required_capability="chat",
            fallback_on_stale_connection=True,
        )
        await db.commit()
    return resolved


#: Process-wide manager wired into the ASGI lifespan and turn endpoints.
idle_compact_manager = IdleCompactManager()
