"""Pure-async automation scheduler for Cron, Heartbeat, Dream, and table maintenance."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal
from uuid import UUID, uuid5

from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.chat import durable as durable_host
from openctopus_server.chat.durable import current_runtime
from openctopus_server.db.models import (
    ChannelBinding,
    CronJob,
    DreamRun,
    PlatformLinkToken,
    PlatformOAuthState,
    User,
    WorkflowCancellation,
)

if TYPE_CHECKING:
    from openctopus_server.automations.dream import DreamService
    from openctopus_server.automations.heartbeat import HeartbeatPulse

_LOGGER = logging.getLogger(__name__)

CRON_GRACE_SECONDS = 120.0
PULSE_GRACE_SECONDS = 120.0
HEARTBEAT_INTERVAL_SECONDS = 1800.0
DREAM_INTERVAL_SECONDS = 1800.0
MAINTENANCE_INTERVAL_SECONDS = 900.0

_heartbeat: HeartbeatPulse | None = None
_dream: DreamService | None = None
_scheduler: AutomationScheduler | None = None

# Pre-filter users with pending Dream runs or unprocessed messages before local midnight.
_ELIGIBLE_DREAM_USERS_QUERY = text("""
    SELECT DISTINCT u.id
    FROM users u
    WHERE EXISTS (
        SELECT 1 FROM dream_runs dr
        WHERE dr.user_id = u.id AND dr.status IN ('pending', 'restoring')
    )
    OR EXISTS (
        SELECT 1
        FROM messages m
        JOIN sessions s ON s.id = m.session_id
        LEFT JOIN dream_progress p ON p.message_id = m.id
        WHERE s.user_id = u.id
          AND s.scope = 'personal'
          AND s.channel_binding_id IS NULL
          AND m.message_kind IN ('human', 'assistant')
          AND NOT COALESCE(p.complete, FALSE)
          AND m.created_at < :now_utc
    )
    ORDER BY u.id
""")

_ELIGIBLE_DREAM_CHANNELS_QUERY = text("""
    SELECT DISTINCT cb.id
    FROM channel_bindings cb
    WHERE EXISTS (
        SELECT 1 FROM dream_runs dr
        WHERE dr.channel_binding_id = cb.id AND dr.status IN ('pending', 'restoring')
    )
    OR EXISTS (
        SELECT 1
        FROM messages m
        JOIN sessions s ON s.id = m.session_id
        LEFT JOIN dream_progress p ON p.message_id = m.id
        WHERE s.scope = 'channel'
          AND s.channel_binding_id = cb.id
          AND m.message_kind IN ('human', 'assistant')
          AND NOT COALESCE(p.complete, FALSE)
          AND m.created_at < :now_utc
    )
    ORDER BY cb.id
""")


def bind_automations(heartbeat: HeartbeatPulse, dream: DreamService) -> None:
    global _heartbeat, _dream
    _heartbeat, _dream = heartbeat, dream


def cron_workflow_id(job: CronJob) -> str:
    return f"cron:{job.id}:{job.next_fire_at.isoformat()}"


async def enqueue_cron(db: AsyncSession, job: CronJob) -> None:
    del job
    durable_host.notify_cron_changed(db)


async def cancel_cron(db: AsyncSession, job: CronJob) -> None:
    del job
    durable_host.notify_cron_changed(db)


async def fire_cron(job_id: UUID, owner: UUID, scheduled_at: datetime) -> None:
    from openctopus_server.automations.cron import CronScheduler

    runtime = current_runtime()
    service = CronScheduler(runtime.engine, runtime)
    now = datetime.now(UTC)
    if now > scheduled_at + timedelta(seconds=CRON_GRACE_SECONDS):
        await service._recover_job(job_id, snapshot=now, expected_fire_at=scheduled_at)
    else:
        await service._fire_job(
            job_id, user_id=owner, now=now, expected_fire_at=scheduled_at
        )


async def _process_user(
    owner: UUID, scheduled_at: datetime, kind: Literal["heartbeat", "dream"]
) -> None:
    if kind == "dream":
        assert _dream is not None
        await _dream.process_user(
            owner,
            now=scheduled_at,
            run_id=uuid5(owner, "dream:" + scheduled_at.isoformat()),
        )
    else:
        from openctopus_server.automations.heartbeat import _HeartbeatUser

        assert _heartbeat is not None
        async with AsyncSession(current_runtime().engine) as db:
            user = await db.get(User, owner)
        if user is not None:
            await _heartbeat._process_user(
                _HeartbeatUser(user.id, user.created_at, user.timezone),
                now=scheduled_at,
            )


async def _process_channel(
    binding_id: UUID, scheduled_at: datetime, kind: Literal["heartbeat", "dream"]
) -> None:
    if kind == "dream":
        assert _dream is not None
        await _dream.process_channel(
            binding_id,
            now=scheduled_at,
            run_id=uuid5(binding_id, "channel-dream:" + scheduled_at.isoformat()),
        )
    else:
        assert _heartbeat is not None
        await _heartbeat._process_channel(binding_id, now=scheduled_at)


class AutomationScheduler:
    """Single-event-loop scheduler for Cron, Heartbeat, Dream, and expired-row pruning."""

    def __init__(self) -> None:
        self._stop_event = asyncio.Event()
        self._cron_event = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []
        self._heartbeat_sem = asyncio.Semaphore(16)
        self._dream_sem = asyncio.Semaphore(4)
        self._inflight: set[tuple[str, str]] = set()
        self._started = False

    def wake_cron(self) -> None:
        self._cron_event.set()

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._stop_event.clear()
        self._cron_event.clear()
        runtime = current_runtime()
        runtime.durable.register_cron_wake(self.wake_cron)
        # Recover unfinished Dream runs immediately on startup.
        self._tasks = [
            asyncio.create_task(self._cron_loop(), name="oo-scheduler-cron"),
            asyncio.create_task(self._heartbeat_loop(), name="oo-scheduler-heartbeat"),
            asyncio.create_task(self._dream_loop(), name="oo-scheduler-dream"),
            asyncio.create_task(self._maintenance_loop(), name="oo-scheduler-maintenance"),
            asyncio.create_task(self._recover_pending_dreams(), name="oo-recover-dreams"),
        ]

    async def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        self._stop_event.set()
        self._cron_event.set()
        tasks = list(self._tasks)
        self._tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _sleep_until_stop(self, seconds: float) -> bool:
        if seconds <= 0:
            return self._stop_event.is_set()
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)
            return True
        except TimeoutError:
            return self._stop_event.is_set()

    async def _cron_loop(self) -> None:
        while not self._stop_event.is_set():
            self._cron_event.clear()
            try:
                now = datetime.now(UTC)
                async with AsyncSession(current_runtime().engine, expire_on_commit=False) as db:
                    due_jobs = list(
                        (
                            await db.scalars(
                                select(CronJob)
                                .where(CronJob.next_fire_at <= now)
                                .order_by(CronJob.next_fire_at)
                                .limit(100)
                            )
                        ).all()
                    )
                for job in due_jobs:
                    if self._stop_event.is_set():
                        return
                    try:
                        await fire_cron(job.id, job.user_id, job.next_fire_at)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        _LOGGER.exception("Cron job %s execution failed", job.id)

                async with AsyncSession(current_runtime().engine) as db:
                    next_at = await db.scalar(
                        select(CronJob.next_fire_at)
                        .order_by(CronJob.next_fire_at.asc())
                        .limit(1)
                    )
                if next_at is None:
                    delay = 60.0
                else:
                    delay = max(0.05, min(60.0, (next_at - datetime.now(UTC)).total_seconds()))
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOGGER.exception("Cron scheduler loop error")
                delay = 5.0

            stop_wait = asyncio.create_task(self._stop_event.wait())
            wake_wait = asyncio.create_task(self._cron_event.wait())
            try:
                await asyncio.wait(
                    (stop_wait, wake_wait),
                    timeout=delay,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for waiter in (stop_wait, wake_wait):
                    if not waiter.done():
                        waiter.cancel()
                await asyncio.gather(stop_wait, wake_wait, return_exceptions=True)

    async def _heartbeat_loop(self) -> None:
        while not self._stop_event.is_set():
            delay = _seconds_until_next_boundary(HEARTBEAT_INTERVAL_SECONDS)
            if await self._sleep_until_stop(delay):
                return
            try:
                await self.trigger_pulse(datetime.now(UTC), "heartbeat")
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOGGER.exception("Heartbeat pulse failed")

    async def _dream_loop(self) -> None:
        while not self._stop_event.is_set():
            delay = _seconds_until_next_boundary(DREAM_INTERVAL_SECONDS)
            if await self._sleep_until_stop(delay):
                return
            try:
                await self.trigger_pulse(datetime.now(UTC), "dream")
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOGGER.exception("Dream pulse failed")

    async def _recover_pending_dreams(self) -> None:
        if _dream is None:
            return
        try:
            now = datetime.now(UTC)
            async with AsyncSession(current_runtime().engine, expire_on_commit=False) as db:
                pending = list(
                    (
                        await db.scalars(
                            select(DreamRun).where(
                                DreamRun.status.in_(["pending", "restoring"])
                            )
                        )
                    ).all()
                )
            for run in pending:
                if self._stop_event.is_set():
                    return
                if run.user_id is not None:
                    await self._run_target("dream", f"user:{run.user_id}", _process_user(run.user_id, now, "dream"))
                elif run.channel_binding_id is not None:
                    await self._run_target(
                        "dream",
                        f"channel:{run.channel_binding_id}",
                        _process_channel(run.channel_binding_id, now, "dream"),
                    )
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Pending dream recovery failed")

    async def _maintenance_loop(self) -> None:
        while not self._stop_event.is_set():
            if await self._sleep_until_stop(MAINTENANCE_INTERVAL_SECONDS):
                return
            try:
                now = datetime.now(UTC)
                cancel_cutoff = now - timedelta(hours=24)
                async with AsyncSession(current_runtime().engine) as db:
                    await db.execute(
                        delete(PlatformLinkToken).where(PlatformLinkToken.expires_at < now)
                    )
                    await db.execute(
                        delete(PlatformOAuthState).where(PlatformOAuthState.expires_at < now)
                    )
                    await db.execute(
                        delete(WorkflowCancellation).where(
                            WorkflowCancellation.applied_at.is_not(None),
                            WorkflowCancellation.applied_at < cancel_cutoff,
                        )
                    )
                    await db.commit()
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOGGER.exception("Periodic maintenance pruning failed")

    async def _run_target(self, kind: Literal["heartbeat", "dream"], key: str, coro: object) -> None:
        dedup_key = (kind, key)
        if dedup_key in self._inflight:
            if asyncio.iscoroutine(coro):
                coro.close()
            return
        self._inflight.add(dedup_key)
        sem = self._dream_sem if kind == "dream" else self._heartbeat_sem
        try:
            async with sem:
                assert asyncio.iscoroutine(coro)
                await coro
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Automation %s failed for %s", kind, key)
        finally:
            self._inflight.discard(dedup_key)

    async def trigger_pulse(
        self, scheduled_at: datetime, kind: Literal["heartbeat", "dream"]
    ) -> None:
        if datetime.now(UTC) > scheduled_at + timedelta(seconds=PULSE_GRACE_SECONDS):
            return
        engine = current_runtime().engine
        async with AsyncSession(engine) as db:
            if kind == "dream":
                user_ids = list(
                    (await db.execute(_ELIGIBLE_DREAM_USERS_QUERY, {"now_utc": scheduled_at}))
                    .scalars()
                    .all()
                )
                channel_ids = list(
                    (await db.execute(_ELIGIBLE_DREAM_CHANNELS_QUERY, {"now_utc": scheduled_at}))
                    .scalars()
                    .all()
                )
            else:
                user_ids = list((await db.scalars(select(User.id).order_by(User.id))).all())
                channel_ids = list(
                    (await db.scalars(select(ChannelBinding.id).order_by(ChannelBinding.id))).all()
                )

        tasks: list[asyncio.Task[None]] = []
        for owner in user_ids:
            tasks.append(
                asyncio.create_task(
                    self._run_target(kind, f"user:{owner}", _process_user(owner, scheduled_at, kind))
                )
            )
        for binding_id in channel_ids:
            tasks.append(
                asyncio.create_task(
                    self._run_target(
                        kind,
                        f"channel:{binding_id}",
                        _process_channel(binding_id, scheduled_at, kind),
                    )
                )
            )
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


def _seconds_until_next_boundary(interval_seconds: float) -> float:
    now_ts = datetime.now(UTC).timestamp()
    remainder = now_ts % interval_seconds
    return interval_seconds - remainder if remainder > 0 else interval_seconds


async def start_schedules() -> None:
    global _scheduler
    if _scheduler is None:
        _scheduler = AutomationScheduler()
    await _scheduler.start()


async def stop_schedules() -> None:
    global _scheduler
    if _scheduler is not None:
        await _scheduler.stop()
        _scheduler = None


async def trigger_pulse(
    scheduled_at: datetime, kind: Literal["heartbeat", "dream"]
) -> None:
    if _scheduler is None:
        scheduler = AutomationScheduler()
        await scheduler.trigger_pulse(scheduled_at, kind)
        return
    await _scheduler.trigger_pulse(scheduled_at, kind)
