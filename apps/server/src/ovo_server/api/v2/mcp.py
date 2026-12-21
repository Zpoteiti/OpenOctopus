"""Three-tier MCP REST API (Phase 2).

- ``server`` tier: Admin-managed, shared by the whole team.
- ``personal_remote`` tier: per-user remote MCP; speakers mount only their own.
- ``device`` tier: bound to a paired device, reached via the NATS bridge.

Every remote URL passes the SSRF guard at creation/update time (422 on refusal);
remote credentials are AES-256-GCM encrypted at rest and surfaced masked only.
"""

from __future__ import annotations

import html
import json
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select

from ovo_server.api.deps import AppCtx, Ctx, require_team_member
from ovo_server.api.schemas import (
    McpOAuthStartOut,
    McpOAuthStatusOut,
    McpServerCreateRequest,
    McpServerOut,
    McpServerUpdateRequest,
)
from ovo_server.core.security import decrypt_secret, encrypt_secret, mask_secret
from ovo_server.models import Device, McpServer, McpTier, McpTransport, Team, TeamRole
from ovo_server.services.audit import record_audit
from ovo_server.services.mcp_oauth import (
    McpOAuthError,
    complete_oauth_callback,
    get_oauth_status,
    revoke_oauth_tokens,
    start_oauth_flow,
)
from ovo_server.services.ssrf import SsrfRefusedError, validate_mcp_url
from ovo_server.services.team_service import require_membership

router = APIRouter(prefix="/teams", tags=["mcp"])
oauth_callback_router = APIRouter(prefix="/mcp", tags=["mcp-oauth"])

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
        auth_mode=server.auth_mode,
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
    if server_payload.transport == "stdio":
        raise HTTPException(
            status_code=422, detail={"error": "stdio_transport_forbidden"}
        )
    if server_payload.transport not in (
        McpTransport.HTTP.value,
        McpTransport.SSE.value,
        McpTransport.DEVICE.value,
    ):
        raise HTTPException(
            status_code=422, detail={"error": "invalid_transport"}
        )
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
    # Members may manage their own personal_remote MCP servers; server/device tiers require admin.
    if payload.tier != McpTier.PERSONAL_REMOTE.value:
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
            auth_mode=payload.auth_mode,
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
    async with ctx.database.session() as db:
        server = await db.get(McpServer, server_id)
        if server is None or server.team_id != team_id:
            raise HTTPException(status_code=404, detail="mcp server not found")
        if server.tier == McpTier.PERSONAL_REMOTE.value:
            if server.user_id != ctx.user.user_id:
                await _require_admin(ctx, team_id)
        else:
            await _require_admin(ctx, team_id)

        changed: dict[str, object] = {}
        if payload.enabled is not None:
            server.enabled = payload.enabled
            changed["enabled"] = payload.enabled
        if payload.auth_mode is not None:
            server.auth_mode = payload.auth_mode
            changed["auth_mode"] = payload.auth_mode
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
async def delete_mcp_server(
    ctx: Ctx, team_id: uuid.UUID, server_id: uuid.UUID, _gate: MemberGate
) -> None:
    async with ctx.database.session() as db:
        server = await db.get(McpServer, server_id)
        if server is None or server.team_id != team_id:
            raise HTTPException(status_code=404, detail="mcp server not found")
        if server.tier == McpTier.PERSONAL_REMOTE.value:
            if server.user_id != ctx.user.user_id:
                await _require_admin(ctx, team_id)
        else:
            await _require_admin(ctx, team_id)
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


# -- per-user OAuth (Step 5 Wave 5B Item 11) -----------------------------------------


@router.post(
    "/{team_id}/mcp/servers/{server_id}/oauth/start",
    response_model=McpOAuthStartOut,
)
async def start_mcp_oauth(
    ctx: Ctx, team_id: uuid.UUID, server_id: uuid.UUID, _gate: MemberGate
) -> McpOAuthStartOut:
    """Begin per-user OAuth PKCE (+ DCR) authorization for a remote MCP server."""
    async with ctx.database.session() as db:
        server = await db.get(McpServer, server_id)
        if server is None or server.team_id != team_id:
            raise HTTPException(status_code=404, detail="mcp server not found")
        if server.tier == McpTier.PERSONAL_REMOTE.value and server.user_id != ctx.user.user_id:
            raise HTTPException(status_code=403, detail="not owner of personal mcp server")
        if server.tier == McpTier.DEVICE.value or not server.url:
            raise HTTPException(
                status_code=422, detail="oauth requires a remote http/sse mcp server"
            )
        server_url = server.url

    redirect_uri = f"{ctx.settings.public_base_url.rstrip('/')}/api/v2/mcp/oauth/callback"
    try:
        result = await start_oauth_flow(
            ctx.database,
            ctx.settings,
            server_id=server_id,
            user_id=ctx.user.user_id,
            server_url=server_url,
            redirect_uri=redirect_uri,
        )
    except SsrfRefusedError as exc:
        raise HTTPException(
            status_code=422, detail={"error": "ssrf_refused", "reason": exc.reason}
        ) from None
    except McpOAuthError as exc:
        raise HTTPException(
            status_code=502, detail={"error": "oauth_start_failed", "reason": str(exc)}
        ) from None
    return McpOAuthStartOut(
        authorization_url=result["authorization_url"], state=result["state"]
    )


@router.get(
    "/{team_id}/mcp/servers/{server_id}/oauth/status",
    response_model=McpOAuthStatusOut,
)
async def mcp_oauth_status(
    ctx: Ctx, team_id: uuid.UUID, server_id: uuid.UUID, _gate: MemberGate
) -> McpOAuthStatusOut:
    """Check whether the calling user has authorized this OAuth MCP server."""
    async with ctx.database.session() as db:
        server = await db.get(McpServer, server_id)
        if server is None or server.team_id != team_id:
            raise HTTPException(status_code=404, detail="mcp server not found")
    authorized = await get_oauth_status(
        ctx.database, ctx.settings, server_id=server_id, user_id=ctx.user.user_id
    )
    return McpOAuthStatusOut(
        server_id=server_id, user_id=ctx.user.user_id, authorized=authorized
    )


@router.delete(
    "/{team_id}/mcp/servers/{server_id}/oauth",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def revoke_mcp_oauth(
    ctx: Ctx, team_id: uuid.UUID, server_id: uuid.UUID, _gate: MemberGate
) -> None:
    """Revoke (delete) the calling user's OAuth tokens for this MCP server."""
    async with ctx.database.session() as db:
        server = await db.get(McpServer, server_id)
        if server is None or server.team_id != team_id:
            raise HTTPException(status_code=404, detail="mcp server not found")
    await revoke_oauth_tokens(ctx.database, server_id=server_id, user_id=ctx.user.user_id)


def _oauth_callback_html(
    *,
    title: str,
    message: str,
    mcp_url: str,
    ok: bool,
    server_id: str | None = None,
) -> str:
    """Render a minimal Abyssal Slate HTML landing page for browser OAuth redirects."""
    accent = "#14b8a6" if ok else "#fb7185"
    safe_title = html.escape(title)
    safe_message = html.escape(message)
    safe_url = html.escape(mcp_url, quote=True)
    script = ""
    if ok:
        payload = json.dumps({"type": "authorized", "server_id": server_id}).replace("</", "<\\/")
        redirect_url = json.dumps(mcp_url).replace("</", "<\\/")
        script = (
            "<script>"
            "try{if(typeof BroadcastChannel!=='undefined'){"
            f"const ch=new BroadcastChannel('ovo-mcp-oauth');ch.postMessage({payload});ch.close();"
            "}}catch(e){}"
            "setTimeout(()=>{try{window.close();}catch(e){}},400);"
            f"setTimeout(()=>{{window.location.replace({redirect_url});}},1200);"
            "</script>"
        )
    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>{safe_title} — OpenOctopus</title>"
        "<style>"
        "body{margin:0;min-height:100vh;display:grid;place-items:center;"
        "background:#0e1113;color:#eceeeb;"
        "font-family:ui-sans-serif,system-ui,-apple-system,Segoe UI,Roboto,sans-serif;}"
        ".card{width:min(90vw,420px);background:#1a1f23;border:1px solid rgba(255,255,255,.1);"
        "border-radius:14px;padding:28px 24px;text-align:center;"
        "box-shadow:0 20px 50px rgba(0,0,0,.35);}"
        f".dot{{width:10px;height:10px;border-radius:999px;background:{accent};"
        "display:inline-block;margin-right:8px;vertical-align:middle;}"
        "h1{margin:0 0 10px;font-size:18px;font-weight:650;}"
        "p{margin:0 0 18px;font-size:14px;line-height:1.5;color:#9ba5a0;}"
        f"a{{display:inline-block;padding:8px 14px;border-radius:9px;background:{accent};"
        "color:#06231f;text-decoration:none;font-size:13px;font-weight:600;}"
        "</style></head><body><main class=\"card\">"
        f"<h1><span class=\"dot\"></span>{safe_title}</h1>"
        f"<p>{safe_message}</p>"
        f"<a href=\"{safe_url}\">Return to OpenOctopus</a>"
        f"</main>{script}</body></html>"
    )


@oauth_callback_router.get("/oauth/callback", response_model=None)
async def mcp_oauth_callback(
    request: Request, ctx: AppCtx, code: str = "", state: str = ""
) -> Response | dict[str, str]:
    """OAuth redirect callback: exchanges authorization code + PKCE verifier."""
    wants_html = "text/html" in request.headers.get("accept", "").lower()
    mcp_url = f"{ctx.settings.public_base_url.rstrip('/')}/#/mcp"
    try:
        server_id, user_id = await complete_oauth_callback(
            ctx.database, ctx.settings, code=code, state=state
        )
    except SsrfRefusedError as exc:
        if wants_html:
            return HTMLResponse(
                _oauth_callback_html(
                    title="Authorization blocked",
                    message=f"Endpoint refused by SSRF guard: {exc.reason}",
                    mcp_url=mcp_url,
                    ok=False,
                ),
                status_code=422,
            )
        raise HTTPException(
            status_code=422, detail={"error": "ssrf_refused", "reason": exc.reason}
        ) from None
    except McpOAuthError as exc:
        if wants_html:
            return HTMLResponse(
                _oauth_callback_html(
                    title="Authorization failed",
                    message=str(exc),
                    mcp_url=mcp_url,
                    ok=False,
                ),
                status_code=400,
            )
        raise HTTPException(
            status_code=400, detail={"error": "oauth_callback_failed", "reason": str(exc)}
        ) from None
    if wants_html:
        return HTMLResponse(
            _oauth_callback_html(
                title="Connected",
                message="Connected — returning to OpenOctopus…",
                mcp_url=mcp_url,
                ok=True,
                server_id=str(server_id),
            ),
            status_code=200,
        )
    return {"status": "authorized", "server_id": str(server_id), "user_id": str(user_id)}
