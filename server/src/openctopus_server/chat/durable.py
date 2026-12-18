"""Pure-async PostgreSQL durable coordinator and crash recovery (zero DBOS threads)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import asdict, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, cast
from uuid import UUID, uuid4
from weakref import WeakKeyDictionary

from sqlalchemy import delete, event, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import Session as SyncSession

from openctopus_server.channels.types import ToolProfile
from openctopus_server.chat.types import TurnStart
from openctopus_server.db.models import (
    AgentTask,
    ModelConfiguration,
    PendingMemoryCleanup,
    PendingMessage,
    Session,
    TurnRun,
    WorkflowCancellation,
)
from openctopus_server.mcp.routes import CompositeMcpSnapshot
from openctopus_server.provider.config import ProviderConfig, load_provider_config
from openctopus_server.provider.wire_types import Effort
from openctopus_server.services.messages import capture_pending_for_turn, reserve_pending_turn

if TYPE_CHECKING:
    from pydantic_ai import AgentRunResult

    from openctopus_server.chat.runner import ChatRuntime, _PreparedTurn

_LOGGER = logging.getLogger(__name__)

MAX_CONCURRENT_SESSIONS = 1024
_POST_COMMIT_KEY = "_oo_post_commit"

_runtime: ChatRuntime | None = None
_hosts_by_engine: WeakKeyDictionary[AsyncEngine, DurableHost] = WeakKeyDictionary()
_listeners_installed = False


def _install_session_listeners() -> None:
    global _listeners_installed
    if _listeners_installed:
        return

    @event.listens_for(SyncSession, "after_commit")
    def _after_commit(session: SyncSession) -> None:
        actions: list[tuple[str, Any, AsyncEngine | None]] | None = session.info.pop(
            _POST_COMMIT_KEY, None
        )
        if not actions:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        for kind, payload, engine in actions:
            host = _hosts_by_engine.get(engine) if engine is not None else None
            if host is None and _runtime is not None:
                host = _runtime.durable
            if host is not None and host.started:
                loop.call_soon(host._dispatch_post_commit, kind, payload)

    @event.listens_for(SyncSession, "after_rollback")
    def _after_rollback(session: SyncSession) -> None:
        session.info.pop(_POST_COMMIT_KEY, None)

    @event.listens_for(SyncSession, "after_soft_rollback")
    def _after_soft_rollback(session: SyncSession, previous_transaction: Any) -> None:
        del previous_transaction
        session.info.pop(_POST_COMMIT_KEY, None)

    _listeners_installed = True


def _record_post_commit(db: AsyncSession, kind: str, payload: Any) -> None:
    _install_session_listeners()
    engine = _engine_from_session(db)
    queue = db.info.setdefault(_POST_COMMIT_KEY, [])
    queue.append((kind, payload, engine))


def _engine_from_session(db: AsyncSession) -> AsyncEngine | None:
    bind = db.bind
    if isinstance(bind, AsyncEngine):
        return bind
    engine = getattr(bind, "engine", None)
    if engine is None:
        return None
    # AsyncConnection.engine returns AsyncEngine; SyncEngine may exist in wrapped sessions.
    if isinstance(engine, AsyncEngine):
        return engine
    for registered in list(_hosts_by_engine.keys()):
        if registered.sync_engine is engine:
            return registered
    return None


def current_runtime() -> ChatRuntime:
    assert _runtime is not None
    return _runtime


def _turn_from_row(run: TurnRun) -> TurnStart:
    return TurnStart(
        session_id=run.session_id,
        turn_id=run.id,
        message_ids=tuple(UUID(item) for item in run.input_message_ids),
        effort=Effort(run.effort) if run.effort else None,
        tool_profile=cast(ToolProfile, run.tool_profile),
        invoker_user_id=run.invoker_user_id,
    )


async def enqueue_turn(db: AsyncSession, turn: TurnStart) -> None:
    """Record workflow identity and trigger pure-async execution upon commit."""
    run = await db.get(TurnRun, turn.turn_id)
    assert run is not None
    run.workflow_id = run.workflow_id or str(turn.turn_id)
    _record_post_commit(db, "turn", turn)


async def enqueue_memory_cleanup(
    db: AsyncSession, *, scope: Literal["user", "channel"], target_id: UUID
) -> None:
    """Durably schedule official PostgresMemoryStore cleanup in the caller's transaction."""
    await db.execute(
        insert(PendingMemoryCleanup)
        .values(scope=scope, target_id=target_id)
        .on_conflict_do_nothing()
    )
    _record_post_commit(db, "memory_cleanup", (scope, target_id))


def notify_cron_changed(db: AsyncSession) -> None:
    """Wake the pure-async cron scheduler once the transaction commits."""
    _record_post_commit(db, "cron", None)


async def prepare_turn(runtime_id: UUID, turn: TurnStart, model_revision: str) -> _PreparedTurn:
    from openctopus_server.chat.runner import runtime_for

    runtime = _runtime or runtime_for(runtime_id)
    async with AsyncSession(runtime.engine, expire_on_commit=False) as db:
        turn = await capture_pending_for_turn(db, turn=turn)
    config = runtime._model_configurations.get(model_revision)
    if config is None:
        async with AsyncSession(runtime.engine, expire_on_commit=False) as db:
            row = await db.get(ModelConfiguration, model_revision)
            if row is not None:
                config = ProviderConfig(**row.value)
                runtime._model_configurations[model_revision] = config
            else:
                config = await load_provider_config(db)
    prepared = await runtime._prepare_turn(turn, config=config)
    mcp = prepared.mcp_snapshot
    if isinstance(mcp, CompositeMcpSnapshot):
        mcp = replace(mcp, suppression_by_entry=dict(mcp.suppression_by_entry))
    return replace(
        prepared,
        config=replace(prepared.config, api_key=""),
        model_id=model_revision,
        mcp_snapshot=mcp,
    )


async def snapshot_model(runtime: ChatRuntime, config: ProviderConfig) -> str:
    value = asdict(config)
    revision = hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
    async with AsyncSession(runtime.engine, expire_on_commit=False) as db:
        await db.execute(
            insert(ModelConfiguration)
            .values(id=revision, value=value)
            .on_conflict_do_nothing()
        )
        await db.commit()
    runtime._model_configurations[revision] = config
    return revision


async def initial_model(runtime_id: UUID) -> str:
    from openctopus_server.chat.runner import runtime_for

    runtime = _runtime or runtime_for(runtime_id)
    async with AsyncSession(runtime.engine) as db:
        config = await load_provider_config(db)
    return await snapshot_model(runtime, config)


async def reserve_pending(
    runtime_id: UUID, session_id: UUID, reservation_id: UUID, workflow_id: str
) -> TurnStart | None:
    from openctopus_server.chat.runner import runtime_for

    runtime = _runtime or runtime_for(runtime_id)
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            async with AsyncSession(runtime.engine, expire_on_commit=False) as db:
                turn = await reserve_pending_turn(
                    db,
                    session_id=session_id,
                    runner_instance_id=runtime.runner_instance_id,
                    reservation_turn_id=reservation_id,
                )
                if turn is not None:
                    run = await db.get(TurnRun, turn.turn_id)
                    assert run is not None
                    run.workflow_id = workflow_id
                    await db.commit()
                return turn
        except Exception as exc:
            last_exc = exc
            if attempt < 2:
                await asyncio.sleep(0.25)
    assert last_exc is not None
    raise last_exc


class DurableHost:
    """Pure-async coordinator owning session tasks, child delegates, and startup recovery."""

    def __init__(
        self,
        runtime: ChatRuntime,
        *,
        max_concurrent_sessions: int = MAX_CONCURRENT_SESSIONS,
    ) -> None:
        self.runtime = runtime
        self.started = False
        self.lock = asyncio.Lock()
        self._closing = False
        self._semaphore = asyncio.Semaphore(max_concurrent_sessions)
        self._session_tasks: dict[UUID, asyncio.Task[None]] = {}
        self._child_tasks: dict[UUID, asyncio.Task[AgentRunResult[str]]] = {}
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._cron_wake_callbacks: list[Any] = []

    @property
    def active_session_count(self) -> int:
        return sum(not task.done() for task in self._session_tasks.values())

    @property
    def active_child_count(self) -> int:
        return sum(not task.done() for task in self._child_tasks.values())

    def register_cron_wake(self, callback: Any) -> None:
        if callback not in self._cron_wake_callbacks:
            self._cron_wake_callbacks.append(callback)

    async def start(self) -> None:
        async with self.lock:
            await self._start()

    async def _start(self) -> None:
        global _runtime
        if self.started:
            return
        _install_session_listeners()
        self._closing = False
        _runtime = self.runtime
        _hosts_by_engine[self.runtime.engine] = self
        async with AsyncSession(self.runtime.engine) as db:
            for row in (await db.scalars(select(ModelConfiguration))).all():
                self.runtime._model_configurations[row.id] = ProviderConfig(**row.value)
        await self.apply_cancellations()
        self.started = True
        self._spawn_background(self._drain_memory_cleanups(), name="oo-memory-cleanup-startup")
        await self._recover_interrupted_work()

    def _dispatch_post_commit(self, kind: str, payload: Any) -> None:
        if self._closing or not self.started:
            return
        if kind == "turn":
            turn: TurnStart = payload
            self._ensure_session_task(turn)
        elif kind == "memory_cleanup":
            self._spawn_background(self._drain_memory_cleanups(), name="oo-memory-cleanup")
        elif kind == "cron":
            for callback in tuple(self._cron_wake_callbacks):
                try:
                    callback()
                except Exception:
                    _LOGGER.exception("Cron wake callback failed")

    def _spawn_background(self, coro: Any, *, name: str) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro, name=name)
        self._background_tasks.add(task)
        task.add_done_callback(self._on_background_done)
        return task

    def _on_background_done(self, task: asyncio.Task[Any]) -> None:
        self._background_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            _LOGGER.error("Background task %s failed", task.get_name(), exc_info=exc)

    def _ensure_session_task(self, turn: TurnStart) -> asyncio.Task[None]:
        existing = self._session_tasks.get(turn.session_id)
        if existing is not None and not existing.done():
            return existing

        async def _run() -> None:
            async with self._semaphore:
                async with self.runtime._lease_state(turn.session_id) as state:
                    assert state is not None
                    await self.runtime._run_session(state, initial_turn=turn)

        task = asyncio.create_task(_run(), name=f"oo-session-{turn.session_id}")
        self._session_tasks[turn.session_id] = task

        def _cleanup(done: asyncio.Task[None]) -> None:
            if self._session_tasks.get(turn.session_id) is done:
                self._session_tasks.pop(turn.session_id, None)
            if not done.cancelled():
                exc = done.exception()
                if exc is not None:
                    _LOGGER.error(
                        "Session task %s exited with error", turn.session_id, exc_info=exc
                    )

        task.add_done_callback(_cleanup)
        return task

    def launch_child(
        self,
        *,
        child_session_id: UUID,
        parent_id: UUID,
        owner: UUID,
        root: str,
        authority_id: UUID,
        revision: str,
        task_text: str,
        background: bool,
        workflow_id: str,
    ) -> asyncio.Task[AgentRunResult[str]]:
        existing = self._child_tasks.get(child_session_id)
        if existing is not None and not existing.done():
            return existing

        from openctopus_server.chat.delegation import run_child_workflow

        async def _run_child() -> AgentRunResult[str]:
            async with self._semaphore:
                return await run_child_workflow(
                    parent_id=parent_id,
                    owner=owner,
                    root=root,
                    authority_id=authority_id,
                    revision=revision,
                    task=task_text,
                    background=background,
                    workflow_id=workflow_id,
                )

        task = asyncio.create_task(_run_child(), name=f"oo-child-{child_session_id}")
        self._child_tasks[child_session_id] = task

        def _cleanup(done: asyncio.Task[AgentRunResult[str]]) -> None:
            if self._child_tasks.get(child_session_id) is done:
                self._child_tasks.pop(child_session_id, None)
            if not done.cancelled():
                exc = done.exception()
                if exc is not None:
                    _LOGGER.error(
                        "Child task %s exited with error", child_session_id, exc_info=exc
                    )

        task.add_done_callback(_cleanup)
        return task

    def get_child_task(self, child_session_id: UUID) -> asyncio.Task[AgentRunResult[str]] | None:
        task = self._child_tasks.get(child_session_id)
        if task is not None and not task.done():
            return task
        return None

    async def _recover_interrupted_work(self) -> None:
        """Resume any running child tasks, parent turns, and orphaned pending turns."""
        child_session_ids: set[UUID] = set()
        async with AsyncSession(self.runtime.engine, expire_on_commit=False) as db:
            running_children = list(
                (await db.scalars(select(AgentTask).where(AgentTask.status == "running"))).all()
            )
            running_turns = list(
                (await db.scalars(select(TurnRun).where(TurnRun.status == "running"))).all()
            )
            running_session_ids = {run.session_id for run in running_turns}
            pending_session_ids = list(
                (
                    await db.scalars(
                        select(PendingMessage.session_id).distinct()
                    )
                ).all()
            )
            # Load metadata needed to recover running child tasks.
            child_recovery_args: list[dict[str, Any]] = []
            for task_row in running_children:
                child_session_ids.add(task_row.session_id)
                session_row = await db.get(Session, task_row.session_id)
                child_run = await db.scalar(
                    select(TurnRun).where(
                        TurnRun.session_id == task_row.session_id,
                        TurnRun.status == "running",
                    )
                )
                owner_id = (
                    (child_run.invoker_user_id if child_run is not None else None)
                    or (session_row.user_id if session_row is not None else None)
                )
                if owner_id is None:
                    source_msg = await db.get(Session, task_row.parent_session_id)
                    owner_id = source_msg.user_id if source_msg is not None else None
                if owner_id is None:
                    continue
                revision = (
                    task_row.model_revision
                    or (child_run.model_revision if child_run is not None else None)
                    or ""
                )
                child_recovery_args.append(
                    {
                        "child_session_id": task_row.session_id,
                        "parent_id": task_row.parent_session_id,
                        "owner": owner_id,
                        "root": task_row.root_workflow_id,
                        "authority_id": task_row.authority_message_id,
                        "revision": revision,
                        "task_text": "",
                        "background": task_row.background,
                        "workflow_id": task_row.workflow_id,
                    }
                )

        # Launch running child tasks first so recovering foreground parents can attach to them.
        for kwargs in child_recovery_args:
            self.launch_child(**kwargs)

        # Launch running non-child session turns.
        for run in running_turns:
            if run.session_id in child_session_ids:
                continue
            self._ensure_session_task(_turn_from_row(run))

        # Reserve and launch any sessions that have queued PendingMessages with no running turn.
        for session_id in pending_session_ids:
            if session_id in running_session_ids or session_id in child_session_ids:
                continue
            try:
                reserved = await reserve_pending(
                    self.runtime.runner_instance_id,
                    session_id,
                    uuid4(),
                    str(uuid4()),
                )
            except Exception:
                _LOGGER.exception("Failed to recover pending messages for session %s", session_id)
                continue
            if reserved is not None:
                self._ensure_session_task(reserved)

    async def _drain_memory_cleanups(self) -> None:
        while not self._closing:
            async with AsyncSession(self.runtime.engine, expire_on_commit=False) as db:
                rows = list(
                    (
                        await db.scalars(
                            select(PendingMemoryCleanup)
                            .order_by(PendingMemoryCleanup.created_at)
                            .limit(20)
                        )
                    ).all()
                )
            if not rows:
                return
            for row in rows:
                if self._closing:
                    return
                try:
                    if row.scope == "channel":
                        await self.runtime.memory.purge_channel(row.target_id)
                    else:
                        await self.runtime.memory.purge(row.target_id)
                except Exception:
                    _LOGGER.warning(
                        "Pending memory cleanup failed (%s=%s)", row.scope, row.target_id
                    )
                    return
                async with AsyncSession(self.runtime.engine, expire_on_commit=False) as db:
                    await db.execute(
                        delete(PendingMemoryCleanup).where(PendingMemoryCleanup.id == row.id)
                    )
                    await db.commit()

    async def _cancel_live_tasks(self, session_ids: set[UUID]) -> None:
        from openctopus_server.services.messages import has_cancel_waiters

        # If a session is currently inside _execute_agent_tool, request_cancel already
        # woke its cancel_waiter so it can cooperatively classify issued vs unissued tools
        # and publish turn_finished(status="cancelled"). Give it a brief window before hard cancel.
        cooperative: list[asyncio.Task[Any]] = []
        immediate: list[asyncio.Task[Any]] = []
        current = asyncio.current_task()
        for sid in session_ids:
            task = self._session_tasks.get(sid)
            if task is not None and not task.done() and task is not current:
                if has_cancel_waiters(sid):
                    cooperative.append(task)
                else:
                    immediate.append(task)
            child_task = self._child_tasks.get(sid)
            if child_task is not None and not child_task.done() and child_task is not current:
                if has_cancel_waiters(sid):
                    cooperative.append(child_task)
                else:
                    immediate.append(child_task)
        if cooperative:
            _, still_pending = await asyncio.wait(cooperative, timeout=1.0)
            immediate.extend(still_pending)
        for task in immediate:
            if not task.done():
                task.cancel()
        if immediate:
            await asyncio.gather(*immediate, return_exceptions=True)

    async def apply_cancellations(self, session_id: UUID | None = None) -> None:
        """Apply only unapplied WorkflowCancellation rows, optionally scoped to one session."""
        from openctopus_server.chat.cancellation import reconcile_cancellation

        async with AsyncSession(self.runtime.engine, expire_on_commit=False) as db:
            query = select(WorkflowCancellation).where(
                WorkflowCancellation.applied_at.is_(None)
            )
            scoped_sessions: set[UUID] | None = None
            if session_id is not None:
                child_ids = set(
                    (
                        await db.scalars(
                            select(AgentTask.session_id).where(
                                AgentTask.parent_session_id == session_id
                            )
                        )
                    ).all()
                )
                scoped_sessions = {session_id, *child_ids}
                query = query.where(WorkflowCancellation.session_id.in_(scoped_sessions))
            cancellations = list((await db.scalars(query)).all())

        if not cancellations:
            return

        # Cancel any live in-process tasks first so late model output cannot commit.
        target_sessions = {c.session_id for c in cancellations}
        async with AsyncSession(self.runtime.engine, expire_on_commit=False) as db:
            child_sessions = set(
                (
                    await db.scalars(
                        select(AgentTask.session_id).where(
                            or_(
                                AgentTask.parent_session_id.in_(target_sessions),
                                AgentTask.root_workflow_id.in_(
                                    {c.workflow_id for c in cancellations}
                                ),
                            )
                        )
                    )
                ).all()
            )
        target_sessions |= child_sessions
        await self._cancel_live_tasks(target_sessions)

        now = datetime.now(UTC)
        async with AsyncSession(self.runtime.engine, expire_on_commit=False) as db:
            for cancellation in cancellations:
                row = await db.get(WorkflowCancellation, cancellation.workflow_id)
                if row is None or row.applied_at is not None:
                    continue
                # Persist applied_at in the same transaction as the cancellation
                # marker so readers never observe a reconciled turn with an
                # unapplied cancellation row.
                row.applied_at = now
                result = await reconcile_cancellation(
                    db, row.session_id, row.workflow_id
                )
                # Also cancel any running child task associated with this session/workflow.
                child_tasks = list(
                    (
                        await db.scalars(
                            select(AgentTask).where(
                                or_(
                                    AgentTask.session_id == row.session_id,
                                    AgentTask.workflow_id == row.workflow_id,
                                    AgentTask.root_workflow_id == row.workflow_id,
                                ),
                                AgentTask.status == "running",
                            )
                        )
                    ).all()
                )
                for child_task in child_tasks:
                    child_task.status = "cancelled"
                    child_run = await db.scalar(
                        select(TurnRun).where(
                            TurnRun.session_id == child_task.session_id,
                            TurnRun.status == "running",
                        )
                    )
                    if child_run is not None:
                        await reconcile_cancellation(
                            db,
                            child_task.session_id,
                            child_run.workflow_id or str(child_run.id),
                        )
                await db.commit()
                # A stop can kill the session task mid-chain (hard cancel) or
                # mid-follow-up (cooperative grace timeout). Mirror startup
                # recovery for this session so pressing stop never orphans the
                # queue: re-enter a running turn or reserve queued follow-ups.
                resumed = await self._resume_queue_after_stop(row.session_id)
                if result is not None:
                    turn, rows, marker = result
                    async with self.runtime._lease_state(turn.session_id, create=False) as state:
                        if state is not None:
                            for msg in [*rows, marker]:
                                await self.runtime._publish_message(state, turn, msg)
                            await self.runtime._publish_turn_finished(
                                state, turn, status="cancelled", final_message_id=marker.id
                            )
                            await self.runtime._close_turn_subscriber(state, turn.turn_id)
                            if not resumed:
                                # Nothing left to run: retire the queued previews.
                                async with state.lock:
                                    state.streams.close_queued()

    async def _resume_queue_after_stop(self, session_id: UUID) -> bool:
        """Resume queue work a stop cancelled mid-flight; True when work remains."""
        async with AsyncSession(self.runtime.engine, expire_on_commit=False) as db:
            running = list(
                (
                    await db.execute(
                        select(TurnRun)
                        .where(TurnRun.session_id == session_id, TurnRun.status == "running")
                    )
                ).scalars().all()
            )
            has_pending = await db.scalar(
                select(PendingMessage.id)
                .where(PendingMessage.session_id == session_id)
                .limit(1)
            ) is not None
            reserved: TurnStart | None = None
            if has_pending and not running:
                try:
                    reserved = await reserve_pending(
                        self.runtime.runner_instance_id,
                        session_id,
                        uuid4(),
                        str(uuid4()),
                    )
                except Exception:
                    _LOGGER.exception(
                        "Failed to resume queued messages after stop for session %s",
                        session_id,
                    )
        if not running and reserved is None:
            return False
        for run in running:
            self._ensure_session_task(_turn_from_row(run))
        if reserved is not None:
            self._ensure_session_task(reserved)
        return True

    async def submit(self, turn: TurnStart) -> None:
        await self.start()
        self._ensure_session_task(turn)

    async def close(self) -> None:
        global _runtime
        self._closing = True
        tasks: list[asyncio.Task[Any]] = [
            *self._session_tasks.values(),
            *self._child_tasks.values(),
            *self._background_tasks,
        ]
        current = asyncio.current_task()
        to_cancel = [t for t in tasks if not t.done() and t is not current]
        for task in to_cancel:
            task.cancel()
        if to_cancel:
            await asyncio.gather(*to_cancel, return_exceptions=True)
        self._session_tasks.clear()
        self._child_tasks.clear()
        self._background_tasks.clear()
        self._cron_wake_callbacks.clear()
        self.started = False
        _hosts_by_engine.pop(self.runtime.engine, None)
        if _runtime is self.runtime:
            _runtime = None
