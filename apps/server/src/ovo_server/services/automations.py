"""JetStream distributed automations worker (Phase 2 core).

Architecture — zero in-process state; N replicas behave identically:

1. **DISPATCH** (every replica, every ``automation_dispatch_interval_seconds``):
   ``SELECT ... FROM automation_jobs WHERE enabled AND scheduled_at <= now()
   FOR UPDATE SKIP LOCKED`` — PostgreSQL arbitrates, so exactly ONE replica
   claims each due job. The claim increments ``attempts``, stamps
   ``locked_by``/``locked_at``, inserts an ``automation_runs`` row
   (status ``queued``) and **advances ``scheduled_at`` to the next cron
   occurrence inside the same transaction** — a claimed job can never be
   re-dispatched while its run is in flight. The message
   ``{run_id, job_id, kind, ...}`` is published to ``ovo.jobs.{kind}``.
   A stale-run reaper marks runs stuck ``running`` beyond
   ``automation_stale_run_seconds`` as ``failed`` (their worker died).

2. **CONSUME** (every replica, one JetStream PULL consumer per kind):
   all replicas share the SAME durable consumer name per kind
   (``ovo-{kind}-workers``), so JetStream COMPETES — each message reaches
   exactly one replica; ``max_deliver=5`` is the transport backstop.
   On top of that, execution is arbitrated by PostgreSQL: the worker claims
   the run with ``UPDATE automation_runs SET status='running' WHERE id=:id
   AND status='queued'`` — rowcount 1 wins and executes, rowcount 0 means
   another replica already claimed it (acked, not executed). Exactly-once
   holds even if JetStream ever redelivers.

3. **OUTCOME**:
   - success -> run ``succeeded``; job ``consecutive_failures=0``, lock
     released. One-shot jobs (no cron expression) are disabled.
   - failure -> run ``failed``; job ``consecutive_failures += 1`` with
     exponential backoff (``base * 2**(n-1)``, capped). At ``max_failures``
     (default 5) the job is DEAD-LETTERED: an envelope is published to
     ``ovo.dlq.{kind}`` (OVO_DLQ stream), the run becomes ``dead_lettered``
     and the job is disabled — it never spins burning tokens again.

Handlers: ``cron`` -> one agent turn; ``dream`` -> memory consolidation
(``services.dream``); ``heartbeat`` -> no-op tick proving the pipeline;
``webhook`` -> inbound-hook wake-up (message persisted + agent turn).
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import nats.errors
from langchain_core.language_models.chat_models import BaseChatModel
from sqlalchemy import func, select, update

from ovo_server.agent.runtime import AgentRuntime, RunRequest
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus, dlq_subject, jobs_subject, team_session_events_subject
from ovo_server.models import (
    AutomationJob,
    AutomationRun,
    InboundWebhook,
    MessageKind,
    MessageRole,
    Session,
    Team,
    User,
)
from ovo_server.services import session_service
from ovo_server.services.cron import next_after
from ovo_server.services.dream import run_dream
from ovo_server.services.model_resolver import (
    NoModelConfiguredError,
    ResolvedModelConfig,
    resolve_model_config,
)

logger = logging.getLogger(__name__)

JOB_KINDS: tuple[str, ...] = ("cron", "dream", "heartbeat", "webhook")

#: Model factory seam: tests inject a deterministic model, production builds
#: the real one from the resolved team/personal config.
ModelFactory = Callable[[ResolvedModelConfig], BaseChatModel]


def _now() -> datetime:
    return datetime.now(UTC)


class AutomationsWorker:
    """Per-replica dispatcher + JetStream consumers (infrastructure, not state)."""

    def __init__(
        self,
        settings: Settings,
        database: Database,
        bus: NatsBus,
        model_factory: ModelFactory | None = None,
    ) -> None:
        self._settings = settings
        self._database = database
        self._bus = bus
        self._model_factory = model_factory
        self._replica_id = uuid.uuid4()
        self._tasks: list[asyncio.Task[None]] = []
        self._stopping = asyncio.Event()

    @property
    def replica_id(self) -> uuid.UUID:
        return self._replica_id

    # -- lifecycle ---------------------------------------------------------------

    async def start(self) -> None:
        if not self._settings.automation_enabled:
            logger.info("automations worker disabled by configuration")
            return
        self._tasks.append(
            asyncio.create_task(self._dispatch_loop(), name="ovo-automations-dispatch")
        )
        for kind in JOB_KINDS:
            self._tasks.append(
                asyncio.create_task(self._consume_loop(kind), name=f"ovo-automations-{kind}")
            )
        logger.info("automations worker started (replica=%s)", self._replica_id)

    async def stop(self) -> None:
        self._stopping.set()
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        logger.info("automations worker stopped")

    # -- dispatch ------------------------------------------------------------------

    async def _dispatch_loop(self) -> None:
        interval = max(self._settings.automation_dispatch_interval_seconds, 0.05)
        while True:
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=interval)
                break  # stop requested
            except TimeoutError:
                pass
            try:
                await self._dispatch_once()
            except Exception:  # noqa: BLE001 — keep the loop alive
                logger.exception("dispatch tick failed")

    async def _dispatch_once(self) -> None:
        published: list[dict[str, Any]] = []
        async with self._database.session() as db:
            # PG arbitrates: FOR UPDATE SKIP LOCKED -> one replica per job.
            result = await db.execute(
                select(AutomationJob)
                .where(
                    AutomationJob.enabled.is_(True),
                    AutomationJob.scheduled_at <= func.now(),
                )
                .with_for_update(skip_locked=True)
                .limit(20)
            )
            for job in result.scalars().all():
                job.attempts += 1
                job.locked_by = self._replica_id
                job.locked_at = _now()
                run = AutomationRun(
                    job_id=job.id,
                    team_id=job.team_id,
                    kind=job.kind,
                    status="queued",
                    attempt=job.attempts,
                )
                db.add(run)
                await db.flush()

                # Advance the schedule NOW (inside the claim transaction) so a
                # job in flight can never be re-dispatched by another tick.
                if job.cron_expression:
                    job.scheduled_at = next_after(job.cron_expression, _now())

                published.append(
                    {
                        "run_id": str(run.id),
                        "job_id": str(job.id),
                        "team_id": str(job.team_id),
                        "kind": job.kind,
                        "name": job.name,
                        "payload": dict(job.payload or {}),
                        "attempt": run.attempt,
                    }
                )

            # Stale-run reaper: a worker died mid-run OR a queued run was never
            # picked up after JetStream exhaustion / publish failure; release the
            # lock and mark the run failed so the job is not wedged forever.
            stale_cutoff = func.now() - timedelta(
                seconds=self._settings.automation_stale_run_seconds
            )
            stale_result = await db.execute(
                select(AutomationRun).where(
                    (
                        (AutomationRun.status == "running")
                        & (AutomationRun.started_at <= stale_cutoff)
                    )
                    | (
                        (AutomationRun.status == "queued")
                        & (AutomationRun.queued_at <= stale_cutoff)
                    )
                )
            )
            for stale in stale_result.scalars().all():
                was_queued = stale.status == "queued"
                stale.status = "failed"
                stale.error = (
                    "worker lost (stale queued run reaped)"
                    if was_queued
                    else "worker lost (stale running run reaped)"
                )
                stale.finished_at = _now()
                if stale.job_id is not None:
                    locked_job = await db.get(AutomationJob, stale.job_id)
                    if locked_job is not None and locked_job.locked_by is not None:
                        locked_job.locked_by = None
                        locked_job.locked_at = None

            await db.commit()

        # Publish outside the transaction (JetStream durability takes over).
        for message in published:
            await self._bus.publish_job(
                jobs_subject(str(message["kind"]), prefix=self._bus.prefix), message
            )

    # -- consume -------------------------------------------------------------------

    async def _consume_loop(self, kind: str) -> None:
        from nats.js.api import ConsumerConfig

        subject = jobs_subject(kind, prefix=self._bus.prefix)
        durable = f"{self._bus.prefix}-{kind}-workers"
        stream = self._bus.jobs_stream

        subscription = None
        try:
            subscription = await self._bus.jetstream.pull_subscribe(
                subject,
                durable=durable,
                stream=stream,
                config=ConsumerConfig(max_deliver=5),
            )
        except Exception:  # noqa: BLE001 — broker not ready yet; retry below
            logger.warning("consumer setup failed for %s (will retry)", kind)

        fetch_timeout = max(self._settings.automation_fetch_timeout_seconds, 0.1)
        try:
            while not self._stopping.is_set():
                if subscription is None:
                    await asyncio.sleep(0.5)
                    try:
                        subscription = await self._bus.jetstream.pull_subscribe(
                            subject,
                            durable=durable,
                            stream=stream,
                            config=ConsumerConfig(max_deliver=5),
                        )
                    except Exception:  # noqa: BLE001
                        continue

                try:
                    messages = await subscription.fetch(batch=1, timeout=fetch_timeout)
                except nats.errors.TimeoutError:
                    continue
                except Exception:  # noqa: BLE001 — transient fetch failure
                    if self._stopping.is_set():
                        break
                    await asyncio.sleep(0.5)
                    continue

                for msg in messages:
                    handled_ok = False
                    try:
                        await self._handle_message(kind, msg)
                        handled_ok = True
                    except Exception:  # noqa: BLE001 — nack so JetStream retries up to max_deliver
                        logger.exception("message handling failed for %s", kind)
                    try:
                        if handled_ok:
                            await msg.ack()
                        else:
                            await msg.nak()
                    except Exception:  # noqa: BLE001 — best-effort ack/nak
                        logger.debug("ack/nak failed for %s", kind)
        finally:
            # Explicit unsubscribe: without it, a stopped worker leaves a
            # zombie subscription on the shared NATS client that swallows
            # deliveries nobody reads (critical when several workers share
            # one bus client, e.g. tests or graceful replica restarts).
            if subscription is not None:
                try:
                    await subscription.unsubscribe()
                except Exception:  # noqa: BLE001 — best-effort cleanup
                    logger.debug("pull subscription unsubscribe failed for %s", kind)

    async def _handle_message(self, kind: str, msg: Any) -> None:
        payload: dict[str, Any] = json.loads(msg.data.decode("utf-8"))
        run_id = uuid.UUID(str(payload["run_id"]))

        # EXACTLY-ONCE arbitration: claim the queued run (rowcount 1 wins).
        # The UPDATE ... WHERE status='queued' is atomic in PostgreSQL; a
        # rowcount of 0 means another replica already claimed this run.
        async with self._database.session() as db:
            result = await db.execute(
                update(AutomationRun)
                .where(AutomationRun.id == run_id, AutomationRun.status == "queued")
                .values(status="running", started_at=_now())
            )
            rowcount = int(getattr(result, "rowcount", 0) or 0)
            await db.commit()
            if rowcount == 0:
                logger.debug("run %s already claimed elsewhere; skipping", run_id)
                return
            logger.info(
                "run %s claimed by replica %s (kind=%s)",
                run_id,
                self._replica_id,
                kind,
            )

            job_data: dict[str, Any] | None = None
            job_id = payload.get("job_id")
            if job_id:
                job = await db.get(AutomationJob, uuid.UUID(str(job_id)))
                if job is not None:
                    job_data = {
                        "id": str(job.id),
                        "team_id": str(job.team_id),
                        "kind": job.kind,
                        "name": job.name,
                        "payload": dict(job.payload or {}),
                        "cron_expression": job.cron_expression,
                        "max_failures": job.max_failures,
                        "model_connection_id": (
                            str(job.model_connection_id)
                            if job.model_connection_id is not None
                            else None
                        ),
                        "model_name": job.model_name,
                        "model_variant": job.model_variant,
                    }

        try:
            await self._execute(kind, payload, job_data, run_id)
        except Exception as exc:  # noqa: BLE001 — recorded as a failed run
            logger.warning("automation %s failed: run=%s error=%s", kind, run_id, exc)
            await self._record_failure(payload, run_id, str(exc))
        else:
            await self._record_success(payload, run_id)

    # -- handlers --------------------------------------------------------------------

    async def _execute(
        self,
        kind: str,
        payload: dict[str, Any],
        job_data: dict[str, Any] | None,
        run_id: uuid.UUID | None = None,
    ) -> None:
        if kind == "cron":
            await self._run_cron(payload, job_data, run_id)
        elif kind == "dream":
            await self._run_dream(payload, job_data)
        elif kind == "heartbeat":
            hb_prompt = str(((job_data or {}).get("payload") or {}).get("prompt") or "").strip()
            if hb_prompt:
                await self._run_cron(payload, job_data, run_id)
            return  # no-op tick when no prompt is configured
        elif kind == "webhook":
            await self._run_webhook(payload)
        else:
            raise KeyError(f"unknown job kind: {kind}")

    def _build_model(self, resolved: ResolvedModelConfig) -> BaseChatModel:
        if self._model_factory is not None:
            return self._model_factory(resolved)
        from ovo_server.agent.model_router import build_chat_model

        return build_chat_model(resolved)

    async def _resolve_model(
        self,
        team_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        connection_id: uuid.UUID | None = None,
        model_name: str | None = None,
        variant: str | None = None,
    ) -> ResolvedModelConfig:
        async with self._database.session() as db:
            eff_conn_id = connection_id
            eff_model = model_name
            eff_variant = variant
            used_user_default = False
            if eff_conn_id is None and not (eff_model or "").strip():
                user = await db.get(User, user_id)
                if user is not None and (
                    user.last_model_connection_id is not None or user.last_model_name
                ):
                    eff_conn_id = user.last_model_connection_id
                    eff_model = user.last_model_name
                    eff_variant = eff_variant or user.last_model_variant
                    used_user_default = True
            return await resolve_model_config(
                db,
                self._settings,
                team_id=team_id,
                user_id=user_id,
                connection_id=eff_conn_id,
                model_name=eff_model,
                variant=eff_variant,
                required_capability="chat",
                fallback_on_stale_connection=(connection_id is None or used_user_default),
            )

    @staticmethod
    def _job_model_overrides(
        job_data: dict[str, Any] | None,
    ) -> tuple[uuid.UUID | None, str | None, str | None]:
        raw_conn = (job_data or {}).get("model_connection_id")
        conn_id = uuid.UUID(str(raw_conn)) if raw_conn else None
        raw_name = (job_data or {}).get("model_name")
        model_name = str(raw_name).strip() if raw_name else None
        raw_variant = (job_data or {}).get("model_variant")
        variant = str(raw_variant).strip() if raw_variant else None
        return conn_id, model_name, variant

    async def _run_cron(
        self,
        payload: dict[str, Any],
        job_data: dict[str, Any] | None,
        run_id: uuid.UUID | None = None,
    ) -> None:
        team_id = uuid.UUID(str(payload["team_id"]))
        job_payload: dict[str, Any] = (job_data or {}).get("payload") or {}
        prompt = str(job_payload.get("prompt") or payload.get("prompt") or "")
        user_id = uuid.UUID(str(job_payload.get("user_id") or payload.get("user_id")))
        session_id_raw = job_payload.get("session_id") or payload.get("session_id")
        job_name = str((job_data or {}).get("name") or payload.get("name") or "cron")

        job_kind = str((job_data or {}).get("kind") or payload.get("kind") or "cron")
        target_team_id = team_id
        async with self._database.session() as db:
            team = await db.get(Team, team_id)
            if team is None:
                raise RuntimeError(f"team {team_id} vanished")
            owner = await db.get(User, user_id)
            permission_mode = (
                job_payload.get("permission_mode")
                or (owner.default_permission_mode if owner else None)
                or "request_review"
            )

            if session_id_raw:
                session_row = await db.get(Session, uuid.UUID(str(session_id_raw)))
                if session_row is None or session_row.team_id != team_id:
                    raise RuntimeError("cron session vanished")
                session_id = session_row.id
            else:
                main_session = await session_service.get_or_create_main_session(
                    db, user_id=user_id, fallback_team_id=team_id
                )
                session_id = main_session.id
                target_team_id = main_session.team_id
                await db.commit()

            override_conn_id, override_model_name, override_variant = self._job_model_overrides(
                job_data
            )
            try:
                resolved = await resolve_model_config(
                    db,
                    self._settings,
                    team_id=target_team_id,
                    user_id=user_id,
                    connection_id=override_conn_id,
                    model_name=override_model_name,
                    variant=override_variant,
                )
            except NoModelConfiguredError:
                if job_kind == "heartbeat":
                    logger.info(
                        "heartbeat %s skipped: no model configured for user %s",
                        job_name,
                        user_id,
                    )
                    return
                raise

        from ovo_server.agent.mcp_tools import build_agent_mcp_package
        from ovo_server.agent.skills_loader import build_self_management_tools
        from ovo_server.services.agent_tools import (
            build_builtin_agent_tools,
            resolve_search_settings,
        )

        async with self._database.session() as db:
            search_on, searxng_url = await resolve_search_settings(
                db, self._settings, team_id=target_team_id, user_id=user_id
            )
        builtin_tools = build_builtin_agent_tools(
            self._database,
            self._bus,
            self._settings,
            team_id=target_team_id,
            user_id=user_id,
            native_search_enabled=search_on,
            searxng_url=searxng_url,
        )
        self_mgmt_tools = build_self_management_tools(
            self._database,
            self._settings,
            team_id=target_team_id,
            user_id=user_id,
        )
        mcp_tools = await build_agent_mcp_package(
            self._database,
            self._bus,
            self._settings,
            team_id=target_team_id,
            speaker_user_id=user_id,
        )
        if job_kind == "heartbeat":
            effective_prompt = (
                "[Autonomous run — default silent. Your output is saved to the "
                "Automations Hub. Only notify the user via "
                "`message(channel='ovo', content=...)` if something genuinely needs "
                "attention. If everything is normal, call "
                "`message(channel='NO_ACTION', "
                "content='everything normal, nothing to report')` or "
                "`message(channel='NO_REPLY', content='nothing to report')`.]\n\n"
                f"{prompt}"
            )
        elif job_kind == "cron":
            effective_prompt = (
                f"[Scheduled task '{job_name}'. Your final response is saved to the "
                "Automations Hub. To deliver a report or notification to the user's "
                "main OvO chat, call `message(channel='ovo', content=...)`; for an "
                "external channel (Slack/Discord/WeChat/Telegram), call "
                "`message(channel=..., content=...)`. If this is a quiet check and "
                "nothing needs attention, call "
                "`message(channel='NO_ACTION', "
                "content='everything normal, nothing to report')` or "
                "`message(channel='NO_REPLY', content='nothing to report')`.]\n\n"
                f"{prompt}"
            )
        else:
            effective_prompt = prompt

        # Execute autonomous runs on an isolated ephemeral thread so background
        # crons never corrupt an active user turn or HITL interrupt on OvO.
        ephemeral_thread_id = uuid.uuid4()
        model = self._build_model(resolved)
        runtime = AgentRuntime(self._database, self._bus, self._settings)
        request = RunRequest(
            team_id=target_team_id,
            session_id=session_id,
            user_id=user_id,
            content=effective_prompt,
            permission_mode=permission_mode,
            thread_id=ephemeral_thread_id,
        )
        outcome = await runtime.run(
            request,
            model=model,
            tools=[*builtin_tools, *self_mgmt_tools, *mcp_tools],
        )

        silent_channels = {"NO_ACTION", "NO_REPLY"}
        no_action_called = any(
            r.get("tool") == "message"
            and str((r.get("args") or {}).get("channel") or "").strip().upper()
            in silent_channels
            for r in outcome.tool_results
        )
        real_message_sent = any(
            r.get("tool") == "message"
            and str((r.get("args") or {}).get("channel") or "").strip().upper()
            not in silent_channels
            for r in outcome.tool_results
        )
        final_text = outcome.final_text or ""
        silent_text = final_text.strip().upper() in {
            "NO_ACTION",
            "NO_REPLY",
            "[NO_REPLY]",
            "[NO_ACTION]",
        }
        if outcome.interrupted:
            no_action = False
        elif (
            silent_text
            or (no_action_called and not real_message_sent)
            or (not final_text.strip() and not real_message_sent)
        ):
            no_action = True
        else:
            no_action = False

        if no_action:
            logger.info(
                "autonomous %s %s stayed silent (session=%s)",
                job_kind,
                job_name,
                session_id,
            )

        raw_pending = outcome.interrupt_payload.get("action_requests", [])
        pending_actions = raw_pending if isinstance(raw_pending, list) else []
        allowed_decisions: list[str] = []
        review_configs = outcome.interrupt_payload.get("review_configs") or []
        if review_configs and isinstance(review_configs[0], dict):
            raw_allowed = review_configs[0].get("allowed_decisions")
            if isinstance(raw_allowed, list):
                allowed_decisions = [str(item) for item in raw_allowed]
        if not allowed_decisions and outcome.interrupted:
            allowed_decisions = ["approve", "reject"]

        detail: dict[str, Any] = {
            "thread_id": str(ephemeral_thread_id),
            "session_id": str(session_id),
            "final_text": final_text,
            "work_trace": outcome.trace or [],
            "timeline": outcome.timeline or [],
            "interrupted": outcome.interrupted,
            "pending_actions": pending_actions if outcome.interrupted else [],
            "allowed_decisions": allowed_decisions,
            "no_action": no_action,
            "read_at": None,
        }

        if run_id is not None:
            async with self._database.session() as db:
                run = await db.get(AutomationRun, run_id)
                if run is not None:
                    run.detail = detail
                await db.commit()

        await self._bus.publish_event(
            team_session_events_subject(str(target_team_id), str(session_id)),
            {
                "type": "automation.run.completed",
                "team_id": str(target_team_id),
                "session_id": str(session_id),
                "run_id": str(run_id) if run_id is not None else None,
                "job_id": (job_data or {}).get("id"),
                "job_name": job_name,
                "kind": job_kind,
                "no_action": no_action,
                "interrupted": outcome.interrupted,
            },
        )

    async def _run_dream(self, payload: dict[str, Any], job_data: dict[str, Any] | None) -> None:
        team_id = uuid.UUID(str(payload["team_id"]))
        job_payload: dict[str, Any] = (job_data or {}).get("payload") or {}
        user_id = uuid.UUID(str(job_payload.get("user_id") or payload.get("user_id")))

        override_conn_id, override_model_name, override_variant = self._job_model_overrides(
            job_data
        )
        try:
            resolved = await self._resolve_model(
                team_id,
                user_id,
                connection_id=override_conn_id,
                model_name=override_model_name,
                variant=override_variant,
            )
        except NoModelConfiguredError:
            logger.info("dream skipped: no model configured for user %s", user_id)
            return
        model = self._build_model(resolved)
        outcome = await run_dream(
            self._database,
            self._bus,
            self._settings,
            team_id=team_id,
            user_id=user_id,
            model=model,
        )
        logger.info(
            "dream cycle done: team=%s version=%d notes=%d",
            team_id,
            outcome.memory_version,
            outcome.notes_saved,
        )

    async def _run_webhook(self, payload: dict[str, Any]) -> None:
        hook_id = uuid.UUID(str(payload["hook_id"]))
        team_id = uuid.UUID(str(payload["team_id"]))
        body = str(payload.get("body", ""))

        target_team_id = team_id
        async with self._database.session() as db:
            hook = await db.get(InboundWebhook, hook_id)
            if hook is None or hook.team_id != team_id:
                raise RuntimeError("webhook vanished")
            team = await db.get(Team, team_id)
            if team is None:
                raise RuntimeError("team vanished")
            owner = await db.get(User, hook.created_by)
            permission_mode = (owner.default_permission_mode if owner else None) or "request_review"

            if hook.session_id is not None:
                session_row = await db.get(Session, hook.session_id)
                if session_row is None or session_row.team_id != team_id:
                    raise RuntimeError("webhook session vanished")
                session_id = session_row.id
            else:
                main_session = await session_service.get_or_create_main_session(
                    db, user_id=hook.created_by, fallback_team_id=team_id
                )
                session_id = main_session.id
                target_team_id = main_session.team_id

            await session_service.store_message(
                db,
                team_id=target_team_id,
                session_id=session_id,
                author_id=None,
                role=MessageRole.USER,
                kind=MessageKind.MESSAGE,
                content=f"[webhook:{hook.name}]\n{body}",
                detail={
                    "automation": {
                        "job_id": str(hook.id),
                        "job_name": hook.name,
                        "kind": "webhook",
                    }
                },
            )
            await db.commit()

        resolved = await self._resolve_model(target_team_id, hook.created_by)
        model = self._build_model(resolved)
        runtime = AgentRuntime(self._database, self._bus, self._settings)
        request = RunRequest(
            team_id=target_team_id,
            session_id=session_id,
            user_id=hook.created_by,
            content=body,
            permission_mode=permission_mode,
            thread_id=uuid.uuid4(),
        )
        outcome = await runtime.run(request, model=model)

        async with self._database.session() as db:
            await session_service.store_message(
                db,
                team_id=target_team_id,
                session_id=session_id,
                author_id=None,
                role=MessageRole.ASSISTANT,
                kind=MessageKind.MESSAGE,
                content=outcome.final_text or "(webhook produced no text)",
                detail={
                    "automation": {
                        "job_id": str(hook.id),
                        "job_name": hook.name,
                        "kind": "webhook",
                    }
                },
            )
            await db.commit()

        await self._bus.publish_event(
            team_session_events_subject(str(target_team_id), str(session_id)),
            {
                "type": "message.created",
                "team_id": str(target_team_id),
                "session_id": str(session_id),
                "role": "assistant",
            },
        )

    # -- outcomes -------------------------------------------------------------------

    async def _record_success(self, payload: dict[str, Any], run_id: uuid.UUID) -> None:
        async with self._database.session() as db:
            run = await db.get(AutomationRun, run_id)
            if run is not None and run.status == "running":
                run.status = "succeeded"
                run.finished_at = _now()

            job_id = payload.get("job_id")
            if job_id:
                job = await db.get(AutomationJob, uuid.UUID(str(job_id)))
                if job is not None:
                    job.consecutive_failures = 0
                    job.last_error = None
                    job.locked_by = None
                    job.locked_at = None
                    job.last_run_at = _now()
                    job.last_success_at = _now()
                    if not job.cron_expression:
                        # One-shot job: done.
                        job.enabled = False
            await db.commit()

    async def _record_failure(
        self, payload: dict[str, Any], run_id: uuid.UUID, error: str
    ) -> None:
        dead_letter_payload: dict[str, Any] | None = None
        async with self._database.session() as db:
            run = await db.get(AutomationRun, run_id)
            if run is not None and run.status == "running":
                run.status = "failed"
                run.error = error[:2000]
                run.finished_at = _now()

            job_id = payload.get("job_id")
            if job_id:
                job_result = await db.execute(
                    select(AutomationJob)
                    .where(AutomationJob.id == uuid.UUID(str(job_id)))
                    .with_for_update()
                )
                job = job_result.scalar_one_or_none()
                if job is not None:
                    job.consecutive_failures += 1
                    job.last_error = error[:2000]
                    job.locked_by = None
                    job.locked_at = None
                    job.last_run_at = _now()

                    if job.consecutive_failures >= job.max_failures:
                        # Dead-letter + halt: never spin burning tokens again.
                        job.enabled = False
                        if run is not None:
                            run.status = "dead_lettered"
                        dead_letter_payload = {
                            "kind": str(payload.get("kind") or job.kind),
                            "job_id": str(job.id),
                            "run_id": str(run_id),
                            "team_id": str(job.team_id),
                            "name": job.name,
                            "error": error[:2000],
                            "consecutive_failures": job.consecutive_failures,
                            "max_failures": job.max_failures,
                            "dead_lettered_at": _now().isoformat(),
                        }
                    else:
                        backoff = min(
                            self._settings.automation_backoff_base_seconds
                            * (2 ** (job.consecutive_failures - 1)),
                            self._settings.automation_backoff_cap_seconds,
                        )
                        job.scheduled_at = _now() + timedelta(seconds=backoff)
            await db.commit()

        if dead_letter_payload is not None:
            kind = str(dead_letter_payload["kind"])
            await self._bus.publish_job(
                dlq_subject(kind, prefix=self._bus.prefix), dead_letter_payload
            )
            logger.warning(
                "automation dead-lettered: job=%s kind=%s after %d failures",
                dead_letter_payload["job_id"],
                kind,
                dead_letter_payload["consecutive_failures"],
            )
