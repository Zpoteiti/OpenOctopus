"""Automations REST API (Phase 2): cron / dream / heartbeat job management.

Jobs are durable PG rows dispatched by every replica via
``FOR UPDATE SKIP LOCKED``; this router only manages their lifecycle. Cron
expressions are validated at the edge (422 on bad syntax), and the first
occurrence is computed here so ``scheduled_at`` is always a real timestamp.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select

from ovo_server.api.deps import Ctx, require_team_member
from ovo_server.api.schemas import (
    AutomationCreateRequest,
    AutomationOut,
    AutomationRunOut,
    AutomationUpdateRequest,
)
from ovo_server.models import AutomationJob, AutomationRun, Session, Team
from ovo_server.services.audit import record_audit
from ovo_server.services.cron import is_valid_cron, next_after, parse_cron

router = APIRouter(prefix="/teams", tags=["automations"])

MemberGate = Annotated[None, Depends(require_team_member(None))]


def _job_out(job: AutomationJob) -> AutomationOut:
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
    )


async def _load_job(ctx: Ctx, team_id: uuid.UUID, job_id: uuid.UUID) -> AutomationJob:
    async with ctx.database.session() as db:
        job = await db.get(AutomationJob, job_id)
        if job is None or job.team_id != team_id:
            raise HTTPException(status_code=404, detail="automation not found")
        return job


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
    if payload.kind == "cron":
        job_payload["prompt"] = payload.prompt

    async with ctx.database.session() as db:
        team = await db.get(Team, team_id)
        if team is None:
            raise HTTPException(status_code=404, detail="team not found")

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
        rows = (
            await db.execute(
                select(AutomationJob)
                .where(AutomationJob.team_id == team_id)
                .order_by(AutomationJob.created_at.desc())
            )
        ).scalars().all()
        out = [_job_out(job) for job in rows]
        await db.commit()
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
        out = [
            AutomationRunOut(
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
            )
            for run in rows
        ]
        await db.commit()
    return out
