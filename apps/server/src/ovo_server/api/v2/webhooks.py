"""Inbound webhook REST API (Phase 2).

Two surfaces:

- **Management** (``/api/v2/teams/{team_id}/webhooks``, member/admin gated):
  create / list / patch / delete hooks. The signing secret is generated when
  not supplied, AES-256-GCM encrypted at rest, and its plaintext is shown
  exactly once at creation — every GET carries ``secret_set`` +
  ``secret_masked`` only.
- **Ingress** (``POST /api/v2/webhooks/in/{hook_id}``, PUBLIC — the HMAC
  signature is the credential): verify ``X-OvO-Signature`` (``sha256=<hex>``
  or bare hex, constant-time), then queue a durable run and publish a JetStream
  job that wakes the agent asynchronously. Valid -> 202; invalid/missing ->
  401. Rejections are audited WITHOUT the secret.
"""

from __future__ import annotations

import secrets
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import select

from ovo_server.api.deps import AppCtx, Ctx, require_team_member
from ovo_server.api.schemas import (
    WebhookCreatedResponse,
    WebhookCreateRequest,
    WebhookIngressAccepted,
    WebhookOut,
    WebhookUpdateRequest,
)
from ovo_server.core.nats import jobs_subject
from ovo_server.core.security import decrypt_secret, encrypt_secret, mask_secret
from ovo_server.models import AutomationRun, InboundWebhook, Session, Team
from ovo_server.services.audit import record_audit
from ovo_server.services.webhooks import (
    SIGNATURE_HEADER,
    hook_secret,
    verify_signature,
)

router = APIRouter(prefix="/teams", tags=["webhooks"])
ingress_router = APIRouter(prefix="/webhooks", tags=["webhooks-ingress"])

MemberGate = Annotated[None, Depends(require_team_member(None))]

#: Hard ceiling on ingress payload size (bytes).
_MAX_BODY_BYTES = 1 * 1024 * 1024

#: PAT-style prefix for generated webhook secrets (informational only).
_SECRET_PREFIX = "ovo_wh_"


def _webhook_out(hook: InboundWebhook, settings: Any) -> WebhookOut:
    """GET-safe form: ``secret_set`` + masked tail — never the plaintext."""
    try:
        plaintext = decrypt_secret(hook.secret, settings)
    except Exception:  # noqa: BLE001 — legacy/unencrypted value
        plaintext = hook.secret
    return WebhookOut(
        id=hook.id,
        team_id=hook.team_id,
        session_id=hook.session_id,
        name=hook.name,
        events=list(hook.events or ["*"]),
        enabled=hook.enabled,
        secret_set=bool(hook.secret),
        secret_masked=mask_secret(plaintext),
        last_triggered_at=hook.last_triggered_at,
        created_at=hook.created_at,
    )


async def _require_admin(ctx: Ctx, team_id: uuid.UUID) -> None:
    from ovo_server.models import TeamRole
    from ovo_server.services.team_service import require_membership

    async with ctx.database.session() as db:
        team = await db.get(Team, team_id)
        if team is None:
            raise HTTPException(status_code=404, detail="team not found")
        try:
            await require_membership(
                db, team_id=team_id, user_id=ctx.user.user_id, minimum_role=TeamRole.ADMIN
            )
        except Exception:  # noqa: BLE001 — mapped to 403
            raise HTTPException(status_code=403, detail="admin role required") from None


@router.post(
    "/{team_id}/webhooks",
    response_model=WebhookCreatedResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_webhook(
    ctx: Ctx, team_id: uuid.UUID, payload: WebhookCreateRequest, _gate: MemberGate
) -> WebhookCreatedResponse:
    """Create an inbound hook; the plaintext secret is shown exactly once."""
    await _require_admin(ctx, team_id)

    plaintext_secret = payload.secret or (_SECRET_PREFIX + secrets.token_hex(24))

    async with ctx.database.session() as db:
        team = await db.get(Team, team_id)
        if team is None:
            raise HTTPException(status_code=404, detail="team not found")

        if payload.session_id is not None:
            session = await db.get(Session, payload.session_id)
            if session is None or session.team_id != team_id:
                raise HTTPException(status_code=404, detail="session not found")

        hook = InboundWebhook(
            team_id=team_id,
            session_id=payload.session_id,
            name=payload.name,
            secret=encrypt_secret(plaintext_secret, ctx.settings),
            events=list(payload.events or ["*"]),
            created_by=ctx.user.user_id,
        )
        db.add(hook)
        await db.flush()
        await record_audit(
            db,
            action="webhooks.create",
            resource=f"inbound_webhooks/{hook.id}",
            user_id=ctx.user.user_id,
            team_id=team_id,
            detail={"name": hook.name, "session_scoped": hook.session_id is not None},
        )
        await db.commit()

        out = WebhookCreatedResponse(
            id=hook.id,
            team_id=hook.team_id,
            session_id=hook.session_id,
            name=hook.name,
            events=list(hook.events or ["*"]),
            enabled=hook.enabled,
            secret_set=True,
            secret_masked=mask_secret(plaintext_secret),
            last_triggered_at=hook.last_triggered_at,
            created_at=hook.created_at,
            secret=plaintext_secret,
        )
    return out


@router.get("/{team_id}/webhooks", response_model=list[WebhookOut])
async def list_webhooks(ctx: Ctx, team_id: uuid.UUID, _gate: MemberGate) -> list[WebhookOut]:
    async with ctx.database.session() as db:
        rows = (
            await db.execute(
                select(InboundWebhook)
                .where(InboundWebhook.team_id == team_id)
                .order_by(InboundWebhook.created_at.desc())
            )
        ).scalars().all()
        out = [_webhook_out(hook, ctx.settings) for hook in rows]
        await db.commit()
    return out


@router.patch("/{team_id}/webhooks/{hook_id}", response_model=WebhookOut)
async def update_webhook(
    ctx: Ctx,
    team_id: uuid.UUID,
    hook_id: uuid.UUID,
    _gate: MemberGate,
    payload: WebhookUpdateRequest | None = None,
    enabled: bool | None = None,
) -> WebhookOut:
    """Update a hook's name, events, or enabled flag (admin)."""
    await _require_admin(ctx, team_id)
    next_enabled = (
        payload.enabled if payload is not None and payload.enabled is not None else enabled
    )
    next_name = payload.name.strip() if payload is not None and payload.name is not None else None
    next_events = (
        [e.strip() for e in payload.events if e.strip()] or ["*"]
        if payload is not None and payload.events is not None
        else None
    )
    if next_enabled is None and next_name is None and next_events is None:
        raise HTTPException(status_code=422, detail="no webhook fields provided")
    async with ctx.database.session() as db:
        hook = await db.get(InboundWebhook, hook_id)
        if hook is None or hook.team_id != team_id:
            raise HTTPException(status_code=404, detail="webhook not found")
        detail: dict[str, Any] = {}
        if next_name is not None:
            hook.name = next_name
            detail["name"] = next_name
        if next_events is not None:
            hook.events = next_events
            detail["events"] = next_events
        if next_enabled is not None:
            hook.enabled = next_enabled
            detail["enabled"] = next_enabled
        await record_audit(
            db,
            action="webhooks.update",
            resource=f"inbound_webhooks/{hook.id}",
            user_id=ctx.user.user_id,
            team_id=team_id,
            detail=detail,
        )
        await db.commit()
        out = _webhook_out(hook, ctx.settings)
    return out


@router.delete("/{team_id}/webhooks/{hook_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_webhook(ctx: Ctx, team_id: uuid.UUID, hook_id: uuid.UUID) -> None:
    await _require_admin(ctx, team_id)
    async with ctx.database.session() as db:
        hook = await db.get(InboundWebhook, hook_id)
        if hook is None or hook.team_id != team_id:
            raise HTTPException(status_code=404, detail="webhook not found")
        await record_audit(
            db,
            action="webhooks.delete",
            resource=f"inbound_webhooks/{hook.id}",
            user_id=ctx.user.user_id,
            team_id=team_id,
            detail={"name": hook.name},
        )
        await db.delete(hook)
        await db.commit()


# -- public ingress --------------------------------------------------------------------


@ingress_router.post("/in/{hook_id}", response_model=WebhookIngressAccepted, status_code=202)
async def webhook_ingress(ctx: AppCtx, hook_id: uuid.UUID, request: Request) -> JSONResponse:
    """HMAC-verified ingress: 202 + queued JetStream run, or 401."""
    body = await request.body()
    if len(body) > _MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="payload too large")

    async with ctx.database.session() as db:
        hook = await db.get(InboundWebhook, hook_id)
        if hook is None or not hook.enabled:
            raise HTTPException(status_code=404, detail="webhook not found")

        secret = hook_secret(hook, ctx.settings)
        verification = verify_signature(secret, body, request.headers.get(SIGNATURE_HEADER))

        if not verification.valid:
            await record_audit(
                db,
                action="webhooks.signature.rejected",
                resource=f"inbound_webhooks/{hook.id}",
                user_id=None,
                team_id=hook.team_id,
                detail={"reason": verification.reason, "name": hook.name},
            )
            await db.commit()
            return JSONResponse(
                status_code=401,
                content={"error": "invalid_signature", "reason": verification.reason},
            )

        run = AutomationRun(
            team_id=hook.team_id,
            kind="webhook",
            status="queued",
            attempt=1,
            detail={"hook_id": str(hook.id), "body_bytes": len(body)},
        )
        db.add(run)
        await db.flush()
        hook.last_triggered_at = datetime.now(UTC)
        await record_audit(
            db,
            action="webhooks.trigger",
            resource=f"inbound_webhooks/{hook.id}",
            user_id=None,
            team_id=hook.team_id,
            detail={"session_id": str(hook.session_id) if hook.session_id else None},
        )
        await db.commit()
        run_id = run.id

    await ctx.bus.publish_job(
        jobs_subject("webhook"),
        {
            "run_id": str(run_id),
            "hook_id": str(hook_id),
            "team_id": str(hook.team_id),
            "session_id": str(hook.session_id) if hook.session_id else None,
            "body": body.decode("utf-8", errors="replace"),
        },
    )

    return JSONResponse(
        status_code=202,
        content={"accepted": True, "run_id": str(run_id), "hook_id": str(hook_id)},
    )
