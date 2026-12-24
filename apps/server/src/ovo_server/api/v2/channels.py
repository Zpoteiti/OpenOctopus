"""IM channel REST API (Phase 2): connections, identities, public webhooks.

- Management (member/admin gated): connection CRUD (credentials AES-GCM at
  rest, shown masked), identity linking (speaker -> OpenOctopus user, which
  drives per-speaker Personal Remote MCP isolation), outbound test send.
- **Public ingress** (``POST /api/v2/channels/in/{connection_id}/webhook``):
  the platform calls this; the adapter's PURE verifier authenticates the
  payload (signature/secret), then ``ChannelIngressService`` handles it
  statelessly. Any replica can serve any channel.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select, update

from ovo_server.api.deps import AppCtx, Ctx, require_team_member
from ovo_server.api.schemas import (
    ChannelBindRedeemRequest,
    ChannelConnectionCreateRequest,
    ChannelConnectionOut,
    ChannelConnectionUpdateRequest,
    ChannelIdentityLinkRequest,
    ChannelIdentityOut,
    ChannelOutboundRequest,
    PersonalWeChatQRPollOut,
    PersonalWeChatQRStartOut,
    PersonalWeChatStatusOut,
)
from ovo_server.channels.adapters import (
    get_adapter,
    register_discord_commands,
    register_telegram_commands,
)
from ovo_server.channels.ingress import ChannelIngressService
from ovo_server.core.security import encrypt_secret
from ovo_server.models import (
    ChannelBindToken,
    ChannelConnection,
    ChannelIdentity,
    Team,
    TeamMember,
    TeamRole,
)
from ovo_server.services.audit import record_audit
from ovo_server.services.team_service import get_membership, require_membership

router = APIRouter(prefix="/teams", tags=["channels"])
bind_router = APIRouter(prefix="/channels", tags=["channels-bind"])
ingress_router = APIRouter(prefix="/channels", tags=["channels-ingress"])

MemberGate = Annotated[None, Depends(require_team_member(None))]


def _connection_out(connection: ChannelConnection) -> ChannelConnectionOut:
    return ChannelConnectionOut(
        id=connection.id,
        team_id=connection.team_id,
        user_id=connection.user_id,
        kind=connection.kind,
        name=connection.name,
        group_policy=connection.group_policy,
        enabled=connection.enabled,
        credentials_set=bool(connection.credentials),
        last_inbound_at=connection.last_inbound_at,
        created_at=connection.created_at,
    )


def _identity_out(identity: ChannelIdentity) -> ChannelIdentityOut:
    return ChannelIdentityOut(
        id=identity.id,
        connection_id=identity.connection_id,
        external_id=identity.external_id,
        display_name=identity.display_name,
        is_group=identity.is_group,
        ovo_user_id=identity.ovo_user_id,
        last_seen_at=identity.last_seen_at,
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


@router.post(
    "/{team_id}/channels/connections",
    response_model=ChannelConnectionOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_connection(
    ctx: Ctx,
    team_id: uuid.UUID,
    payload: ChannelConnectionCreateRequest,
    _gate: MemberGate,
) -> ChannelConnectionOut:
    """Register an IM integration; credentials are AES-GCM encrypted at rest."""
    await _require_admin(ctx, team_id)
    try:
        get_adapter(payload.kind)
    except KeyError:
        raise HTTPException(
            status_code=422, detail={"error": "unknown_channel_kind", "kind": payload.kind}
        ) from None

    async with ctx.database.session() as db:
        team = await db.get(Team, team_id)
        if team is None:
            raise HTTPException(status_code=404, detail="team not found")

        connection = ChannelConnection(
            team_id=team_id,
            user_id=ctx.user.user_id,
            kind=payload.kind,
            name=payload.name,
            credentials=encrypt_secret(json.dumps(payload.credentials), ctx.settings),
            group_policy=payload.group_policy,
        )
        db.add(connection)
        await db.flush()
        await record_audit(
            db,
            action="channels.connection.create",
            resource=f"channel_connections/{connection.id}",
            user_id=ctx.user.user_id,
            team_id=team_id,
            detail={"kind": connection.kind, "name": connection.name,
                    "group_policy": connection.group_policy},
        )
        await db.commit()
        out = _connection_out(connection)

    bot_token = str(payload.credentials.get("bot_token") or "")
    if bot_token:
        if connection.kind == "telegram":
            await register_telegram_commands(bot_token)
        elif connection.kind == "discord":
            await register_discord_commands(bot_token)
    return out


@router.get("/{team_id}/channels/connections", response_model=list[ChannelConnectionOut])
async def list_connections(
    ctx: Ctx, team_id: uuid.UUID, _gate: MemberGate
) -> list[ChannelConnectionOut]:
    async with ctx.database.session() as db:
        rows = (
            await db.execute(
                select(ChannelConnection)
                .where(ChannelConnection.team_id == team_id)
                .order_by(ChannelConnection.created_at.desc())
            )
        ).scalars().all()
        out = [_connection_out(connection) for connection in rows]
        await db.commit()
    return out


@router.patch(
    "/{team_id}/channels/connections/{connection_id}",
    response_model=ChannelConnectionOut,
)
async def update_connection(
    ctx: Ctx,
    team_id: uuid.UUID,
    connection_id: uuid.UUID,
    payload: ChannelConnectionUpdateRequest,
    _gate: MemberGate,
) -> ChannelConnectionOut:
    """Toggle or re-gate a connection (admin)."""
    await _require_admin(ctx, team_id)
    enabled = payload.enabled
    group_policy = payload.group_policy
    async with ctx.database.session() as db:
        connection = await db.get(ChannelConnection, connection_id)
        if connection is None or connection.team_id != team_id:
            raise HTTPException(status_code=404, detail="connection not found")
        changed: dict[str, object] = {}
        if enabled is not None:
            connection.enabled = enabled
            changed["enabled"] = enabled
        if group_policy is not None:
            if group_policy not in ("mention", "all", "ai_decides"):
                raise HTTPException(status_code=422, detail="invalid group_policy")
            connection.group_policy = group_policy
            changed["group_policy"] = group_policy
        await record_audit(
            db,
            action="channels.connection.update",
            resource=f"channel_connections/{connection.id}",
            user_id=ctx.user.user_id,
            team_id=team_id,
            detail={"changed": changed},
        )
        await db.commit()
        out = _connection_out(connection)
    return out


@router.delete(
    "/{team_id}/channels/connections/{connection_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_connection(ctx: Ctx, team_id: uuid.UUID, connection_id: uuid.UUID) -> None:
    await _require_admin(ctx, team_id)
    async with ctx.database.session() as db:
        connection = await db.get(ChannelConnection, connection_id)
        if connection is None or connection.team_id != team_id:
            raise HTTPException(status_code=404, detail="connection not found")
        await record_audit(
            db,
            action="channels.connection.delete",
            resource=f"channel_connections/{connection.id}",
            user_id=ctx.user.user_id,
            team_id=team_id,
            detail={"name": connection.name},
        )
        await db.delete(connection)
        await db.commit()


@router.get(
    "/{team_id}/channels/connections/{connection_id}/identities",
    response_model=list[ChannelIdentityOut],
)
async def list_identities(
    ctx: Ctx, team_id: uuid.UUID, connection_id: uuid.UUID, _gate: MemberGate
) -> list[ChannelIdentityOut]:
    async with ctx.database.session() as db:
        connection = await db.get(ChannelConnection, connection_id)
        if connection is None or connection.team_id != team_id:
            raise HTTPException(status_code=404, detail="connection not found")
        rows = (
            await db.execute(
                select(ChannelIdentity)
                .where(ChannelIdentity.connection_id == connection_id)
                .order_by(ChannelIdentity.last_seen_at.desc())
            )
        ).scalars().all()
        out = [_identity_out(identity) for identity in rows]
        await db.commit()
    return out


@router.post(
    "/{team_id}/channels/identities/link",
    response_model=ChannelIdentityOut,
)
async def link_identity(
    ctx: Ctx, team_id: uuid.UUID, payload: ChannelIdentityLinkRequest, _gate: MemberGate
) -> ChannelIdentityOut:
    """Link an observed platform speaker to the calling OpenOctopus user.

    This link is what makes Personal Remote MCP speaker-isolated: once linked,
    the speaker's group messages mount only their own personal servers.
    """
    async with ctx.database.session() as db:
        connection = await db.get(ChannelConnection, payload.connection_id)
        if connection is None or connection.team_id != team_id:
            raise HTTPException(status_code=404, detail="connection not found")

        identity = (
            await db.execute(
                select(ChannelIdentity).where(
                    ChannelIdentity.connection_id == payload.connection_id,
                    ChannelIdentity.external_id == payload.external_id,
                )
            )
        ).scalar_one_or_none()
        if (
            identity is not None
            and identity.ovo_user_id is not None
            and identity.ovo_user_id != ctx.user.user_id
        ):
            from ovo_server.services.team_service import get_membership

            membership = await get_membership(db, team_id=team_id, user_id=ctx.user.user_id)
            if membership is None or membership.role not in (TeamRole.ADMIN, TeamRole.OWNER):
                raise HTTPException(
                    status_code=409,
                    detail="identity already linked to another user",
                )
        if identity is None:
            identity = ChannelIdentity(
                connection_id=payload.connection_id,
                external_id=payload.external_id,
                display_name=payload.display_name[:255],
            )
            db.add(identity)
        identity.ovo_user_id = ctx.user.user_id
        await db.flush()
        await record_audit(
            db,
            action="channels.identity.link",
            resource=f"channel_identities/{identity.id}",
            user_id=ctx.user.user_id,
            team_id=team_id,
            detail={"external_id": identity.external_id},
        )
        await db.commit()
        out = _identity_out(identity)
    return out


@router.post(
    "/{team_id}/channels/connections/{connection_id}/send",
    status_code=status.HTTP_202_ACCEPTED,
)
async def send_outbound(
    ctx: Ctx,
    team_id: uuid.UUID,
    connection_id: uuid.UUID,
    payload: ChannelOutboundRequest,
    _gate: MemberGate,
) -> dict[str, object]:
    """Push a message out through the connection (manual/test send)."""
    async with ctx.database.session() as db:
        connection = await db.get(ChannelConnection, connection_id)
        if connection is None or connection.team_id != team_id:
            raise HTTPException(status_code=404, detail="connection not found")
        credentials = _decrypt_credentials(connection.credentials, ctx.settings)

    adapter = get_adapter(connection.kind)
    sent_status = await adapter.send(credentials, payload.chat_id, payload.text)
    return {"delivered": sent_status < 300, "status": sent_status}


# -- stranger DM bind-token redemption (Step 5 Wave 5B Item 8) ----------------------


@bind_router.post("/bind-token/redeem", response_model=ChannelIdentityOut)
async def redeem_bind_token(
    ctx: Ctx, payload: ChannelBindRedeemRequest
) -> ChannelIdentityOut:
    """Atomically redeem a DM bind token, linking the IM identity to this user."""
    token_hash = hashlib.sha256(payload.token.strip().encode("utf-8")).hexdigest()
    now = datetime.now(UTC)
    async with ctx.database.session() as db:
        token_row = (
            await db.execute(
                update(ChannelBindToken)
                .where(
                    ChannelBindToken.token_hash == token_hash,
                    ChannelBindToken.used_at.is_(None),
                    ChannelBindToken.expires_at > now,
                )
                .values(used_at=now)
                .returning(ChannelBindToken)
            )
        ).scalar_one_or_none()
        if token_row is None:
            raise HTTPException(
                status_code=404, detail="invalid, used, or expired bind token"
            )
        identity = await db.get(ChannelIdentity, token_row.identity_id)
        if identity is None:
            raise HTTPException(status_code=404, detail="channel identity not found")
        identity.ovo_user_id = ctx.user.user_id

        membership = await get_membership(
            db, team_id=token_row.team_id, user_id=ctx.user.user_id
        )
        if membership is None:
            db.add(
                TeamMember(
                    team_id=token_row.team_id,
                    user_id=ctx.user.user_id,
                    role=TeamRole.MEMBER,
                )
            )
        await record_audit(
            db,
            action="channels.bind_token.redeem",
            resource=f"channel_identities/{identity.id}",
            user_id=ctx.user.user_id,
            team_id=token_row.team_id,
            detail={"external_id": identity.external_id},
        )
        await db.commit()
        out = _identity_out(identity)
    return out


# -- personal WeChat (iLink QR onboarding) ------------------------------------------


def _get_wechat_manager(request: Request) -> Any:
    manager = getattr(request.app.state, "wechat_manager", None)
    if manager is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="personal WeChat manager unavailable",
        )
    return manager


@bind_router.get("/wechat/personal", response_model=PersonalWeChatStatusOut)
async def get_personal_wechat_status(ctx: Ctx, request: Request) -> PersonalWeChatStatusOut:
    manager = _get_wechat_manager(request)
    status_out: PersonalWeChatStatusOut = await manager.get_status(ctx.user.user_id)
    return status_out


@bind_router.post("/wechat/personal/qr", response_model=PersonalWeChatQRStartOut)
async def start_personal_wechat_qr(ctx: Ctx, request: Request) -> PersonalWeChatQRStartOut:
    from ovo_server.channels.wechat_ilink import ILinkRequestError

    manager = _get_wechat_manager(request)
    try:
        started: PersonalWeChatQRStartOut = await manager.start_qr(ctx.user.user_id)
        return started
    except ILinkRequestError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None


@bind_router.get("/wechat/personal/qr/{session_id}", response_model=PersonalWeChatQRPollOut)
async def poll_personal_wechat_qr(
    ctx: Ctx, session_id: uuid.UUID, request: Request
) -> PersonalWeChatQRPollOut:
    from ovo_server.channels.wechat_ilink import (
        ILinkRequestError,
        WeChatQRSessionNotFoundError,
    )

    manager = _get_wechat_manager(request)
    try:
        polled: PersonalWeChatQRPollOut = await manager.poll_qr(ctx.user.user_id, session_id)
        return polled
    except WeChatQRSessionNotFoundError:
        raise HTTPException(status_code=404, detail="QR session not found") from None
    except ILinkRequestError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None


@bind_router.delete("/wechat/personal", status_code=status.HTTP_204_NO_CONTENT)
async def disconnect_personal_wechat(ctx: Ctx, request: Request) -> None:
    manager = _get_wechat_manager(request)
    await manager.disconnect(ctx.user.user_id)


# -- public ingress --------------------------------------------------------------------


@ingress_router.post("/in/{connection_id}/webhook", status_code=status.HTTP_202_ACCEPTED)
async def channel_ingress(ctx: AppCtx, connection_id: uuid.UUID, request: Request) -> Any:
    """Platform webhook endpoint: verify (pure) -> ingress service (stateless)."""
    from ovo_server.channels.ingress import ChannelOutcome

    content_length = request.headers.get("content-length")
    if content_length and content_length.isdigit() and int(content_length) > 2 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="webhook payload too large")
    body = await request.body()
    if len(body) > 2 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="webhook payload too large")

    async with ctx.database.session() as db:
        connection = await db.get(ChannelConnection, connection_id)
        if connection is None or not connection.enabled:
            raise HTTPException(status_code=404, detail="connection not found")

    adapter = get_adapter(connection.kind)
    headers = {key.lower(): value for key, value in request.headers.items()}
    creds = _decrypt_credentials(connection.credentials, ctx.settings)
    if connection.kind == "discord":
        # Verify signature strictly before handling PING / Slash Commands / Components.
        if not adapter.verify_signature(creds, headers, body):  # type: ignore[attr-defined]
            raise HTTPException(
                status_code=401,
                detail={"error": "signature_invalid", "reason": "discord signature invalid"},
            )
        try:
            dc_payload = json.loads(body.decode("utf-8"))
        except json.JSONDecodeError:
            raise HTTPException(status_code=422, detail="malformed payload") from None
        dc_type = dc_payload.get("type")
        if dc_type == 1:
            return {"type": 1}
        if dc_type in (2, 3):
            return await _handle_discord_interaction(ctx, connection, dc_payload)

    try:
        event = adapter.verify_inbound(creds, headers, body)
    except ValueError as exc:
        raise HTTPException(
            status_code=401,
            detail={"error": "signature_invalid", "reason": str(exc)},
        ) from None
    except json.JSONDecodeError:
        raise HTTPException(status_code=422, detail="malformed payload") from None

    # Stamp last_inbound_at ONLY after signature verification succeeds.
    async with ctx.database.session() as db:
        row = await db.get(ChannelConnection, connection_id)
        if row is not None:
            from datetime import UTC, datetime

            row.last_inbound_at = datetime.now(UTC)
            await db.commit()

    if event is None:
        # Challenge / ping / ignored event types: acknowledge, do nothing.
        if connection.kind == "slack":
            try:
                payload = json.loads(body.decode("utf-8"))
                if payload.get("type") == "url_verification":
                    return {"challenge": payload.get("challenge", "")}
            except json.JSONDecodeError:
                pass
        if connection.kind == "discord" and adapter.is_ping(body):
            return {"type": 1}
        return {"accepted": False, "reason": "ignored"}

    service = ChannelIngressService(ctx.database, ctx.bus, ctx.settings)
    outcome: ChannelOutcome = await service.handle(connection, event)
    return {
        "accepted": True,
        "handled": outcome.handled,
        "reason": outcome.reason,
        "session_id": str(outcome.session_id) if outcome.session_id else None,
        "sent": outcome.sent_status,
    }


async def _handle_discord_interaction(
    ctx: AppCtx, connection: ChannelConnection, payload: dict[str, Any]
) -> dict[str, Any]:
    """Respond to Discord Application Commands (type 2) & Components (type 3) ephemerally."""
    from fastapi.responses import JSONResponse

    from ovo_server.channels.adapters import ChannelInboundEvent
    from ovo_server.channels.commands import handle_callback_action, handle_channel_command

    member_obj = payload.get("member") or {}
    user_obj = member_obj.get("user") or payload.get("user") or {}
    ext_user_id = str(user_obj.get("id") or "")
    display_name = str(user_obj.get("username") or user_obj.get("global_name") or "user")
    channel_id = str(payload.get("channel_id") or "")
    is_group = bool(payload.get("guild_id"))

    service = ChannelIngressService(ctx.database, ctx.bus, ctx.settings)
    fake_event = ChannelInboundEvent(
        kind="discord",
        external_chat_id=channel_id,
        is_group=is_group,
        external_user_id=ext_user_id,
        display_name=display_name,
        text="",
        mentioned_bot=True,
    )
    session_id, _ = await service._resolve_binding(connection, fake_event)
    _, speaker_user_id = await service._resolve_identity(connection, fake_event)
    if speaker_user_id is None:
        return JSONResponse(  # type: ignore[return-value]
            status_code=200,
            content={
                "type": 4,
                "data": {
                    "content": (
                        "请先绑定你的 OpenOctopus 账号后再使用控制指令 "
                        f"({ctx.settings.public_base_url.rstrip('/')}/#/settings)。"
                    ),
                    "flags": 64,
                },
            },
        )

    dc_data = payload.get("data") or {}
    if payload.get("type") == 2:
        cmd_name = str(dc_data.get("name") or "").lower()
        res = await handle_channel_command(
            ctx.database,
            team_id=connection.team_id,
            session_id=session_id,
            user_id=speaker_user_id,
            channel_kind="discord",
            text=f"/{cmd_name}",
            bus=ctx.bus,
            settings=ctx.settings,
        )
        return JSONResponse(  # type: ignore[return-value]
            status_code=200,
            content={
                "type": 4,
                "data": {
                    "content": res.reply if res else "未知指令。",
                    "components": res.discord_components or [] if res else [],
                    "flags": 64,
                },
            },
        )

    # type == 3: Message Component (String Select / Button)
    values = dc_data.get("values")
    selected_data = (
        str(values[0])
        if isinstance(values, list) and values
        else str(dc_data.get("custom_id") or "")
    )
    cb_res = await handle_callback_action(
        ctx.database,
        session_id=session_id,
        user_id=speaker_user_id,
        data=selected_data,
        team_id=connection.team_id,
        channel_kind="discord",
    )
    return JSONResponse(  # type: ignore[return-value]
        status_code=200,
        content={
            "type": 7,
            "data": {
                "content": cb_res.reply,
                "components": cb_res.discord_components or [],
                "flags": 64,
            },
        },
    )


def _decrypt_credentials(stored: str, settings: Any) -> dict[str, Any]:
    from ovo_server.core.security import decrypt_secret

    try:
        parsed = json.loads(decrypt_secret(stored, settings))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:  # noqa: BLE001 — legacy/unparseable
        return {}
