"""Three-tier MCP REST API (Phase 2).

- ``server`` tier: Admin-managed, shared by the whole team.
- ``personal_remote`` tier: per-user remote MCP; speakers mount only their own.
- ``device`` tier: bound to a paired device, reached via the NATS bridge.

Every remote URL passes the SSRF guard at creation/update time (422 on refusal);
remote credentials are AES-256-GCM encrypted at rest and surfaced masked only.
"""

from __future__ import annotations

import json
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select

from ovo_server.api.deps import Ctx, require_team_member
from ovo_server.api.schemas import (
    McpServerCreateRequest,
    McpServerOut,
    McpServerUpdateRequest,
)
from ovo_server.core.security import decrypt_secret, encrypt_secret, mask_secret
from ovo_server.models import Device, McpServer, McpTier, McpTransport, Team, TeamRole
from ovo_server.services.audit import record_audit
from ovo_server.services.ssrf import SsrfRefusedError, validate_mcp_url
from ovo_server.services.team_service import require_membership

router = APIRouter(prefix="/teams", tags=["mcp"])

MemberGate = Annotated[None, Depends(require_team_member(None))]


def _server_out(server: McpServer, settings: Any) -> McpServerOut:
    credentials_masked = ""
    if server.credentials:
        try:
            parsed = json.loads(decrypt_secret(server.credentials, settings))
            headers = parsed.get("headers") if isinstance(parsed, dict) else None
            if isinstance(headers, dict) and headers:
                first_value = next(iter(headers.values()), "")
                credentials_masked = mask_secret(str(first_value))
        except Exception:  # noqa: BLE001 — legacy/unparseable
            credentials_masked = "••••"
    return McpServerOut(
        id=server.id,
        team_id=server.team_id,
        user_id=server.user_id,
        tier=server.tier,
        name=server.name,
        transport=server.transport,
        url=server.url,
        device_id=server.device_id,
        credentials_set=bool(server.credentials),
        credentials_masked=credentials_masked,
        enabled=server.enabled,
        created_at=server.created_at,
    )


async def _require_admin(ctx: Ctx, team_id: uuid.UUID) -> None:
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


def _validate_remote(
    server_payload: McpServerCreateRequest, settings: Any
) -> None:
    """SSRF-guard a remote URL at the edge (422 on refusal)."""
    if server_payload.tier == McpTier.DEVICE.value:
        if server_payload.transport != McpTransport.DEVICE.value:
            raise HTTPException(
                status_code=422, detail={"error": "device_tier_requires_device_transport"}
            )
        if server_payload.device_id is None:
            raise HTTPException(status_code=422, detail={"error": "device_tier_requires_device_id"})
        return
    if server_payload.transport == McpTransport.DEVICE.value:
        raise HTTPException(
            status_code=422, detail={"error": "device_transport_requires_device_tier"}
        )
    if not server_payload.url:
        raise HTTPException(status_code=422, detail={"error": "url_required"})
    try:
        validate_mcp_url(server_payload.url, allow_private=settings.mcp_allow_private_urls)
    except SsrfRefusedError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "ssrf_refused",
                "message": (
                    f"This MCP URL was refused by the SSRF guard: {exc.reason}. "
                    "Private, loopback, link-local and CGNAT addresses are blocked "
                    "by default (self-hosted deployments may opt in with "
                    "OVO_MCP_ALLOW_PRIVATE_URLS=1)."
                ),
                "reason": exc.reason,
                "url": server_payload.url,
            },
        ) from None


@router.post(
    "/{team_id}/mcp/servers",
    response_model=McpServerOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_mcp_server(
    ctx: Ctx,
    team_id: uuid.UUID,
    payload: McpServerCreateRequest,
    _gate: MemberGate,
) -> McpServerOut:
    """Register a three-tier MCP server (SSRF-guarded, credentials encrypted)."""
    await _require_admin(ctx, team_id)
    _validate_remote(payload, ctx.settings)

    credentials_blob = (
        encrypt_secret(json.dumps(payload.credentials), ctx.settings)
        if payload.credentials
        else None
    )

    async with ctx.database.session() as db:
        team = await db.get(Team, team_id)
        if team is None:
            raise HTTPException(status_code=404, detail="team not found")

        if payload.tier == McpTier.DEVICE.value:
            device = await db.get(Device, payload.device_id)
            if device is None or device.team_id != team_id:
                raise HTTPException(status_code=404, detail="device not found")

        if payload.tier == McpTier.PERSONAL_REMOTE.value:
            user_id: uuid.UUID | None = ctx.user.user_id
        else:
            user_id = None

        server = McpServer(
            team_id=team_id,
            user_id=user_id,
            tier=payload.tier,
            name=payload.name,
            transport=payload.transport,
            url=payload.url,
            device_id=payload.device_id if payload.tier == McpTier.DEVICE.value else None,
            credentials=credentials_blob,
            created_by=ctx.user.user_id,
        )
        db.add(server)
        await db.flush()
        await record_audit(
            db,
            action="mcp.servers.create",
            resource=f"mcp_servers/{server.id}",
            user_id=ctx.user.user_id,
            team_id=team_id,
            detail={"tier": server.tier, "name": server.name, "transport": server.transport},
        )
        await db.commit()
        out = _server_out(server, ctx.settings)
    return out


@router.get("/{team_id}/mcp/servers", response_model=list[McpServerOut])
async def list_mcp_servers(ctx: Ctx, team_id: uuid.UUID, _gate: MemberGate) -> list[McpServerOut]:
    async with ctx.database.session() as db:
        rows = (
            await db.execute(
                select(McpServer)
                .where(
                    McpServer.team_id == team_id,
                    (McpServer.tier != McpTier.PERSONAL_REMOTE.value)
                    | (McpServer.user_id == ctx.user.user_id),
                )
                .order_by(McpServer.created_at.desc())
            )
        ).scalars().all()
        out = [_server_out(server, ctx.settings) for server in rows]
        await db.commit()
    return out


@router.patch("/{team_id}/mcp/servers/{server_id}", response_model=McpServerOut)
async def update_mcp_server(
    ctx: Ctx,
    team_id: uuid.UUID,
    server_id: uuid.UUID,
    payload: McpServerUpdateRequest,
    _gate: MemberGate,
) -> McpServerOut:
    """Toggle / re-point / rotate credentials (SSRF-guarded on URL change)."""
    await _require_admin(ctx, team_id)
    async with ctx.database.session() as db:
        server = await db.get(McpServer, server_id)
        if server is None or server.team_id != team_id:
            raise HTTPException(status_code=404, detail="mcp server not found")

        changed: dict[str, object] = {}
        if payload.enabled is not None:
            server.enabled = payload.enabled
            changed["enabled"] = payload.enabled
        if payload.url is not None:
            if server.tier != McpTier.DEVICE.value:
                try:
                    validate_mcp_url(
                        payload.url, allow_private=ctx.settings.mcp_allow_private_urls
                    )
                except SsrfRefusedError as exc:
                    raise HTTPException(
                        status_code=422,
                        detail={
                            "error": "ssrf_refused",
                            "message": (
                                f"This MCP URL was refused by the SSRF guard: {exc.reason}. "
                                "Private, loopback, link-local and CGNAT addresses are blocked "
                                "by default (self-hosted deployments may opt in with "
                                "OVO_MCP_ALLOW_PRIVATE_URLS=1)."
                            ),
                            "reason": exc.reason,
                        },
                    ) from None
            server.url = payload.url
            changed["url"] = payload.url
        if payload.credentials is not None:
            server.credentials = encrypt_secret(json.dumps(payload.credentials), ctx.settings)
            changed["credentials"] = True

        await record_audit(
            db,
            action="mcp.servers.update",
            resource=f"mcp_servers/{server.id}",
            user_id=ctx.user.user_id,
            team_id=team_id,
            detail={"changed": changed},
        )
        await db.commit()
        out = _server_out(server, ctx.settings)
    return out


@router.delete("/{team_id}/mcp/servers/{server_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_mcp_server(ctx: Ctx, team_id: uuid.UUID, server_id: uuid.UUID) -> None:
    await _require_admin(ctx, team_id)
    async with ctx.database.session() as db:
        server = await db.get(McpServer, server_id)
        if server is None or server.team_id != team_id:
            raise HTTPException(status_code=404, detail="mcp server not found")
        await record_audit(
            db,
            action="mcp.servers.delete",
            resource=f"mcp_servers/{server.id}",
            user_id=ctx.user.user_id,
            team_id=team_id,
            detail={"name": server.name},
        )
        await db.delete(server)
        await db.commit()
