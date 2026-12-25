"""Automations REST API (Phase 2): cron / dream / heartbeat job management.

Jobs are durable PG rows dispatched by every replica via
``FOR UPDATE SKIP LOCKED``; this router only manages their lifecycle. Cron
expressions are validated at the edge (422 on bad syntax), and the first
occurrence is computed here so ``scheduled_at`` is always a real timestamp.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated, Literal, cast

from fastapi import APIRouter, Body, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ovo_server.agent.runtime import AgentRuntime, RunRequest
from ovo_server.api.deps import Ctx, require_team_member
from ovo_server.api.schemas import (
    AutomationApproveRequest,
    AutomationCreateRequest,
    AutomationMarkReadRequest,
    AutomationOut,
    AutomationRunOut,
    AutomationUnreadCountOut,
    AutomationUpdateRequest,
)
from ovo_server.core.nats import team_session_events_subject
from ovo_server.models import AutomationJob, AutomationRun, Session, Team, User
from ovo_server.services import session_service
from ovo_server.services.audit import record_audit
from ovo_server.services.cron import is_valid_cron, next_after, parse_cron
from ovo_server.services.model_resolver import (
    ModelAccessDeniedError,
    NoModelConfiguredError,
    resolve_model_config,
)

router = APIRouter(prefix="/teams", tags=["automations"])

MemberGate = Annotated[None, Depends(require_team_member(None))]


async def _require_personal_space(
    db: AsyncSession, *, team_id: uuid.UUID
) -> Team:
    team = await db.get(Team, team_id)
    if team is None:
        raise HTTPException(status_code=404, detail="team not found")
    if not team.is_personal:
        raise HTTPException(
            status_code=403,
            detail="automations are personal-only",
        )
    return team


def _job_out(job: AutomationJob) -> AutomationOut:
    payload = job.payload if isinstance(job.payload, dict) else {}
    raw_prompt = payload.get("prompt")
    raw_permission = payload.get("permission_mode")
    permission_mode = (
        str(raw_permission)
        if raw_permission in ("read_only", "request_review", "turbo")
        else None
    )
    return AutomationOut(
        id=job.id,
        team_id=job.team_id,
        kind=job.kind,
        name=job.name,
        cron_expression=job.cron_expression,
        scheduled_at=job.scheduled_at,
        enabled=job.enabled,
        max_failures=job.max_failures,
        attempts=job.attempts,
        consecutive_failures=job.consecutive_failures,
        last_error=job.last_error,
        last_run_at=job.last_run_at,
        last_success_at=job.last_success_at,
        created_at=job.created_at,
        prompt=str(raw_prompt) if raw_prompt is not None else None,
        model_connection_id=job.model_connection_id,
        model_name=job.model_name,
        model_variant=job.model_variant,
        permission_mode=cast(
            Literal["read_only", "request_review", "turbo"] | None, permission_mode
        ),
    )


def _run_out(run: AutomationRun) -> AutomationRunOut:
    return AutomationRunOut(
        id=run.id,
        job_id=run.job_id,
        team_id=run.team_id,
        kind=run.kind,
        status=run.status,
        attempt=run.attempt,
        error=run.error,
        queued_at=run.queued_at,
        started_at=run.started_at,
        finished_at=run.finished_at,
        detail=run.detail,
    )


async def _load_job(ctx: Ctx, team_id: uuid.UUID, job_id: uuid.UUID) -> AutomationJob:
    async with ctx.database.session() as db:
        await _require_personal_space(db, team_id=team_id)
        job = await db.get(AutomationJob, job_id)
        if job is None or job.team_id != team_id:
            raise HTTPException(status_code=404, detail="automation not found")
        return job


async def _validate_job_model(
    db: AsyncSession,
    ctx: Ctx,
    *,
    team_id: uuid.UUID,
    connection_id: uuid.UUID | None,
    model_name: str | None,
    model_variant: str | None,
) -> None:
    if connection_id is None:
        return
    try:
        await resolve_model_config(
            db,
            ctx.settings,
            team_id=team_id,
            user_id=ctx.user.user_id,
            connection_id=connection_id,
            model_name=model_name,
            variant=model_variant,
        )
    except ModelAccessDeniedError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except NoModelConfiguredError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.post(
    "/{team_id}/automations",
    response_model=AutomationOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_automation(
    ctx: Ctx, team_id: uuid.UUID, payload: AutomationCreateRequest, _gate: MemberGate
) -> AutomationOut:
    """Create a cron / dream / heartbeat job (validated 5-field cron syntax)."""
    if not is_valid_cron(payload.cron_expression):
        raise HTTPException(
            status_code=422,
            detail={"error": "invalid_cron", "expression": payload.cron_expression},
        )
    if payload.kind == "cron" and not (payload.prompt or "").strip():
        raise HTTPException(
            status_code=422, detail={"error": "prompt_required", "kind": "cron"}
        )

    job_payload: dict[str, object] = dict(payload.payload)
    job_payload["user_id"] = str(ctx.user.user_id)
    if payload.prompt is not None:
        job_payload["prompt"] = payload.prompt
    if payload.permission_mode is not None:
        job_payload["permission_mode"] = payload.permission_mode

    async with ctx.database.session() as db:
        await _require_personal_space(db, team_id=team_id)
        await _validate_job_model(
            db,
            ctx,
            team_id=team_id,
            connection_id=payload.model_connection_id,
            model_name=payload.model_name,
            model_variant=payload.model_variant,
        )

        if payload.kind == "cron" and payload.session_id is not None:
            session = await db.get(Session, payload.session_id)
            if session is None or session.team_id != team_id:
                raise HTTPException(status_code=404, detail="session not found")
            job_payload["session_id"] = str(payload.session_id)

        job = AutomationJob(
            team_id=team_id,
            kind=payload.kind,
            name=payload.name,
            payload=job_payload,
            cron_expression=payload.cron_expression,
            scheduled_at=next_after(parse_cron(payload.cron_expression), datetime.now(UTC)),
            model_connection_id=payload.model_connection_id,
            model_name=payload.model_name,
            model_variant=payload.model_variant,
        )
        db.add(job)
        await db.flush()
        await record_audit(
            db,
            action="automations.create",
            resource=f"automations/{job.id}",
            user_id=ctx.user.user_id,
            team_id=team_id,
            detail={"kind": job.kind, "name": job.name, "cron": job.cron_expression},
        )
        await db.commit()
        out = _job_out(job)
    return out


@router.get("/{team_id}/automations", response_model=list[AutomationOut])
async def list_automations(ctx: Ctx, team_id: uuid.UUID, _gate: MemberGate) -> list[AutomationOut]:
    async with ctx.database.session() as db:
        await _require_personal_space(db, team_id=team_id)
        rows = list(
            (
                await db.execute(
                    select(AutomationJob)
                    .where(AutomationJob.team_id == team_id)
                    .order_by(AutomationJob.created_at.desc())
                )
            ).scalars().all()
        )
        if not any(job.kind == "dream" for job in rows):
            from ovo_server.services.auth_service import build_default_dream_job

            dream_job = build_default_dream_job(team_id=team_id, user_id=ctx.user.user_id)
            db.add(dream_job)
            await db.flush()
            rows.append(dream_job)
        if not any(job.kind == "heartbeat" for job in rows):
            from ovo_server.services.auth_service import build_default_heartbeat_job

            hb_job = build_default_heartbeat_job(
                team_id=team_id,
                user_id=ctx.user.user_id,
                enabled=False,
                cron_expression="0 */2 * * *",
                prompt="",
            )
            db.add(hb_job)
            await db.flush()
            rows.append(hb_job)
        out = [_job_out(job) for job in rows]
        await db.commit()
    return out


@router.get("/{team_id}/automations/unread-count", response_model=AutomationUnreadCountOut)
async def unread_count(
    ctx: Ctx, team_id: uuid.UUID, _gate: MemberGate
) -> AutomationUnreadCountOut:
    """Count finished cron/heartbeat runs with visible, unread output."""
    async with ctx.database.session() as db:
        await _require_personal_space(db, team_id=team_id)
        rows = (
            await db.execute(
                select(AutomationRun).where(
                    AutomationRun.team_id == team_id,
                    AutomationRun.kind.in_(("cron", "heartbeat")),
                    AutomationRun.status.in_(("succeeded", "failed", "dead_lettered")),
                    AutomationRun.detail.is_not(None),
                )
            )
        ).scalars().all()
        count = 0
        for run in rows:
            detail = run.detail if isinstance(run.detail, dict) else {}
            if detail.get("no_action") is True:
                continue
            if detail.get("read_at"):
                continue
            count += 1
        await db.commit()
    return AutomationUnreadCountOut(count=count)


@router.post("/{team_id}/automations/mark-read", response_model=AutomationUnreadCountOut)
async def mark_read(
    ctx: Ctx,
    team_id: uuid.UUID,
    payload: AutomationMarkReadRequest,
    _gate: MemberGate,
) -> AutomationUnreadCountOut:
    """Mark matching automation runs read (single run, one job, or all)."""
    async with ctx.database.session() as db:
        await _require_personal_space(db, team_id=team_id)
        stmt = select(AutomationRun).where(
            AutomationRun.team_id == team_id,
            AutomationRun.kind.in_(("cron", "heartbeat")),
            AutomationRun.status.in_(("succeeded", "failed", "dead_lettered")),
            AutomationRun.detail.is_not(None),
        )
        if payload.run_id is not None:
            stmt = stmt.where(AutomationRun.id == payload.run_id)
        elif payload.job_id is not None:
            stmt = stmt.where(AutomationRun.job_id == payload.job_id)
        rows = (await db.execute(stmt)).scalars().all()
        now_iso = datetime.now(UTC).isoformat()
        for run in rows:
            detail = dict(run.detail) if isinstance(run.detail, dict) else {}
            if detail.get("no_action") is True or detail.get("read_at"):
                continue
            detail["read_at"] = now_iso
            run.detail = detail
        await db.flush()
        remaining = (
            await db.execute(
                select(AutomationRun).where(
                    AutomationRun.team_id == team_id,
                    AutomationRun.kind.in_(("cron", "heartbeat")),
                    AutomationRun.status.in_(("succeeded", "failed", "dead_lettered")),
                    AutomationRun.detail.is_not(None),
                )
            )
        ).scalars().all()
        count = sum(
            1
            for run in remaining
            if isinstance(run.detail, dict)
            and run.detail.get("no_action") is not True
            and not run.detail.get("read_at")
        )
        await db.commit()
    return AutomationUnreadCountOut(count=count)


@router.post(
    "/{team_id}/automations/runs/{run_id}/approve", response_model=AutomationRunOut
)
async def approve_run(
    ctx: Ctx,
    team_id: uuid.UUID,
    run_id: uuid.UUID,
    _gate: MemberGate,
    payload: Annotated[AutomationApproveRequest | None, Body()] = None,
) -> AutomationRunOut:
    """Resume an interrupted ephemeral automation run from the Automations Hub."""
    from ovo_server.agent.mcp_tools import build_agent_mcp_package
    from ovo_server.agent.model_router import build_chat_model
    from ovo_server.agent.skills_loader import build_self_management_tools
    from ovo_server.services.agent_tools import (
        build_builtin_agent_tools,
        resolve_search_settings,
    )

    request_payload = payload or AutomationApproveRequest()
    run_team_id = team_id
    async with ctx.database.session() as db:
        await _require_personal_space(db, team_id=team_id)
        run = (
            await db.execute(
                select(AutomationRun)
                .where(AutomationRun.id == run_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if run is None or run.team_id != team_id:
            raise HTTPException(status_code=404, detail="automation run not found")
        detail = dict(run.detail) if isinstance(run.detail, dict) else None
        if detail is None:
            raise HTTPException(status_code=409, detail="no pending approval")
        pending_actions = detail.get("pending_actions") or detail.get("actions") or []
        if not detail.get("interrupted") or not isinstance(pending_actions, list):
            raise HTTPException(status_code=409, detail="no pending approval")

        allowed = detail.get("allowed_decisions") or []
        if (
            isinstance(allowed, list)
            and allowed
            and request_payload.decision not in allowed
        ):
            raise HTTPException(
                status_code=422,
                detail=(
                    f"decision '{request_payload.decision}' not allowed "
                    f"(allowed: {allowed})"
                ),
            )

        raw_thread = detail.get("thread_id")
        if raw_thread is None:
            raise HTTPException(status_code=409, detail="run has no ephemeral thread")
        try:
            thread_id = uuid.UUID(str(raw_thread))
        except ValueError:
            raise HTTPException(status_code=409, detail="invalid run thread") from None

        job: AutomationJob | None = None
        if run.job_id is not None:
            job = await db.get(AutomationJob, run.job_id)
        job_payload = (
            dict(job.payload or {})
            if job is not None and isinstance(job.payload, dict)
            else {}
        )
        raw_user = job_payload.get("user_id")
        try:
            user_id = uuid.UUID(str(raw_user)) if raw_user else ctx.user.user_id
        except ValueError:
            user_id = ctx.user.user_id
        owner = await db.get(User, user_id)
        raw_permission = job_payload.get("permission_mode")
        permission_mode = str(
            raw_permission
            or (owner.default_permission_mode if owner is not None else None)
            or "request_review"
        )
        raw_session = detail.get("session_id") or job_payload.get("session_id")
        session_row: Session | None = None
        if raw_session:
            try:
                candidate = await db.get(Session, uuid.UUID(str(raw_session)))
                if candidate is not None and candidate.team_id == run_team_id:
                    session_row = candidate
            except ValueError:
                session_row = None
        if session_row is None:
            session_row = await session_service.get_or_create_main_session(
                db, user_id=user_id, fallback_team_id=run_team_id
            )
        session_id = session_row.id
        override_conn_id = job.model_connection_id if job is not None else None
        override_model_name = job.model_name if job is not None else None
        override_variant = job.model_variant if job is not None else None
        try:
            resolved = await resolve_model_config(
                db,
                ctx.settings,
                team_id=run_team_id,
                user_id=user_id,
                connection_id=override_conn_id,
                model_name=override_model_name,
                variant=override_variant,
            )
        except NoModelConfiguredError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        # Atomically clear the pending-approval marker while holding the row lock
        # so concurrent /approve calls cannot double-resume the same run.
        previous_status = run.status
        run.status = "running"
        run.detail = {**detail, "interrupted": False, "resuming": True}
        await db.commit()

    model = build_chat_model(resolved)
    cleaned_secrets: dict[str, str] | None = None
    if request_payload.secrets:
        cleaned_secrets = {
            k: v
            for k, v in request_payload.secrets.items()
            if isinstance(k, str) and isinstance(v, str) and v.strip()
        } or None

    decisions: list[dict[str, object]] = []
    decision_type = request_payload.decision
    action_count = max(1, len(pending_actions))
    for _ in range(action_count):
        decision: dict[str, object] = {"type": decision_type}
        if decision_type in ("reject", "respond") and request_payload.message:
            decision["message"] = request_payload.message
        decisions.append(decision)

    async with ctx.database.session() as db:
        search_on, searxng_url = await resolve_search_settings(
            db, ctx.settings, team_id=run_team_id, user_id=user_id
        )
    builtin_tools = build_builtin_agent_tools(
        ctx.database,
        ctx.bus,
        ctx.settings,
        team_id=run_team_id,
        user_id=user_id,
        native_search_enabled=search_on,
        searxng_url=searxng_url,
    )
    self_mgmt_tools = build_self_management_tools(
        ctx.database,
        ctx.settings,
        team_id=run_team_id,
        user_id=user_id,
        ephemeral_secrets=cleaned_secrets,
    )
    mcp_tools = await build_agent_mcp_package(
        ctx.database,
        ctx.bus,
        ctx.settings,
        team_id=run_team_id,
        speaker_user_id=user_id,
    )

    runtime = AgentRuntime(ctx.database, ctx.bus, ctx.settings)
    request = RunRequest(
        team_id=run_team_id,
        session_id=session_id,
        user_id=user_id,
        content="",
        permission_mode=permission_mode,
        thread_id=thread_id,
    )
    try:
        outcome = await runtime.resume(
            request,
            model=model,
            decisions=decisions,
            tools=[*builtin_tools, *self_mgmt_tools, *mcp_tools],
        )
    except Exception:
        async with ctx.database.session() as rollback_db:
            rollback_run = await rollback_db.get(AutomationRun, run_id)
            if rollback_run is not None and rollback_run.team_id == team_id:
                rollback_run.status = previous_status
                rollback_run.detail = detail
                await rollback_db.commit()
        raise

    # Retrieve the ephemeral thread id without exposing secrets anywhere but memory.
    async with ctx.database.session() as db:
        run = await db.get(AutomationRun, run_id)
        if run is None or run.team_id != team_id:
            raise HTTPException(status_code=404, detail="automation run not found")
        current_detail = dict(run.detail) if isinstance(run.detail, dict) else {}
        new_pending_actions = (
            outcome.interrupt_payload.get("action_requests", [])
            if outcome.interrupted
            else []
        )
        new_allowed: list[str] = []
        review_configs = outcome.interrupt_payload.get("review_configs") or []
        if review_configs and isinstance(review_configs[0], dict):
            raw_allowed = review_configs[0].get("allowed_decisions")
            if isinstance(raw_allowed, list):
                new_allowed = [str(item) for item in raw_allowed]
        if not new_allowed and outcome.interrupted:
            new_allowed = ["approve", "reject"]
        new_detail: dict[str, object] = {
            **current_detail,
            "final_text": outcome.final_text or "",
            "work_trace": outcome.trace or [],
            "timeline": outcome.timeline or [],
            "interrupted": outcome.interrupted,
            "pending_actions": new_pending_actions,
            "allowed_decisions": new_allowed,
        }
        new_detail.pop("actions", None)
        new_detail.pop("resuming", None)
        if not outcome.interrupted:
            if (outcome.final_text or "").strip():
                new_detail["no_action"] = False
                new_detail["read_at"] = None
            else:
                new_detail["no_action"] = True
            run.finished_at = datetime.now(UTC)
        run.status = "succeeded"
        run.detail = new_detail
        await record_audit(
            db,
            action="automations.approve",
            resource=f"automations/runs/{run_id}",
            user_id=ctx.user.user_id,
            team_id=team_id,
            session_id=session_id,
            detail={
                "decision": decision_type,
                "interrupted": outcome.interrupted,
                "actions": [a.get("name") for a in pending_actions if isinstance(a, dict)],
            },
        )
        await db.commit()
        out = _run_out(run)

    # Best-effort event for any open Automations Hub / SSE clients.
    await ctx.bus.publish_event(
        team_session_events_subject(str(team_id), str(session_id)),
        {
            "type": "automation.run.completed",
            "team_id": str(team_id),
            "session_id": str(session_id),
            "run_id": str(run_id),
            "no_action": bool(new_detail.get("no_action")),
        },
    )
    return out


@router.get("/{team_id}/automations/{job_id}", response_model=AutomationOut)
async def get_automation(
    ctx: Ctx, team_id: uuid.UUID, job_id: uuid.UUID, _gate: MemberGate
) -> AutomationOut:
    job = await _load_job(ctx, team_id, job_id)
    return _job_out(job)


@router.patch("/{team_id}/automations/{job_id}", response_model=AutomationOut)
async def update_automation(
    ctx: Ctx,
    team_id: uuid.UUID,
    job_id: uuid.UUID,
    payload: AutomationUpdateRequest,
    _gate: MemberGate,
) -> AutomationOut:
    """Rename / toggle / reschedule a job (changing the cron recomputes the next run)."""
    async with ctx.database.session() as db:
        await _require_personal_space(db, team_id=team_id)
        job = await db.get(AutomationJob, job_id)
        if job is None or job.team_id != team_id:
            raise HTTPException(status_code=404, detail="automation not found")

        changed: dict[str, object] = {}
        if payload.name is not None:
            job.name = payload.name
            changed["name"] = payload.name
        if payload.enabled is not None:
            job.enabled = payload.enabled
            changed["enabled"] = payload.enabled
        if payload.cron_expression is not None:
            if not is_valid_cron(payload.cron_expression):
                raise HTTPException(
                    status_code=422,
                    detail={"error": "invalid_cron", "expression": payload.cron_expression},
                )
            job.cron_expression = payload.cron_expression
            job.scheduled_at = next_after(
                parse_cron(payload.cron_expression), datetime.now(UTC)
            )
            changed["cron_expression"] = payload.cron_expression
        if payload.prompt is not None:
            job_payload = dict(job.payload or {})
            job_payload["prompt"] = payload.prompt
            job.payload = job_payload
            changed["prompt"] = True
        if "permission_mode" in payload.model_fields_set:
            job_payload = dict(job.payload or {})
            if payload.permission_mode is None:
                job_payload.pop("permission_mode", None)
            else:
                job_payload["permission_mode"] = payload.permission_mode
            job.payload = job_payload
            changed["permission_mode"] = payload.permission_mode
        if "model_connection_id" in payload.model_fields_set:
            if payload.model_connection_id is None:
                job.model_connection_id = None
                job.model_name = None
                job.model_variant = None
                changed["model"] = None
            else:
                next_name = (
                    payload.model_name
                    if "model_name" in payload.model_fields_set
                    else job.model_name
                )
                next_variant = (
                    payload.model_variant
                    if "model_variant" in payload.model_fields_set
                    else job.model_variant
                )
                await _validate_job_model(
                    db,
                    ctx,
                    team_id=team_id,
                    connection_id=payload.model_connection_id,
                    model_name=next_name,
                    model_variant=next_variant,
                )
                job.model_connection_id = payload.model_connection_id
                job.model_name = next_name
                job.model_variant = next_variant
                changed["model"] = str(payload.model_connection_id)
        else:
            if "model_name" in payload.model_fields_set:
                job.model_name = payload.model_name
            if "model_variant" in payload.model_fields_set:
                job.model_variant = payload.model_variant

        await record_audit(
            db,
            action="automations.update",
            resource=f"automations/{job.id}",
            user_id=ctx.user.user_id,
            team_id=team_id,
            detail={"changed": changed},
        )
        await db.commit()
        out = _job_out(job)
    return out


@router.delete("/{team_id}/automations/{job_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_automation(
    ctx: Ctx, team_id: uuid.UUID, job_id: uuid.UUID, _gate: MemberGate
) -> None:
    async with ctx.database.session() as db:
        await _require_personal_space(db, team_id=team_id)
        job = await db.get(AutomationJob, job_id)
        if job is None or job.team_id != team_id:
            raise HTTPException(status_code=404, detail="automation not found")
        await record_audit(
            db,
            action="automations.delete",
            resource=f"automations/{job.id}",
            user_id=ctx.user.user_id,
            team_id=team_id,
            detail={"name": job.name},
        )
        await db.delete(job)
        await db.commit()


@router.get("/{team_id}/automations/{job_id}/runs", response_model=list[AutomationRunOut])
async def list_runs(
    ctx: Ctx, team_id: uuid.UUID, job_id: uuid.UUID, _gate: MemberGate
) -> list[AutomationRunOut]:
    """Run history for one job (newest first, capped at 50)."""
    await _load_job(ctx, team_id, job_id)
    async with ctx.database.session() as db:
        rows = (
            await db.execute(
                select(AutomationRun)
                .where(AutomationRun.job_id == job_id)
                .order_by(AutomationRun.queued_at.desc())
                .limit(50)
            )
        ).scalars().all()
        out = [_run_out(run) for run in rows]
        await db.commit()
    return out
