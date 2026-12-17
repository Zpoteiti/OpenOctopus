from __future__ import annotations

import asyncio
import logging
from typing import Any, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import RedirectResponse
from mcp.shared.auth import AuthorizationCodeResult
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.async_utils import await_future_cancellation_safe
from openctopus_server.auth.cookies import COOKIE_NAME
from openctopus_server.auth.dependencies import get_current_user, require_admin
from openctopus_server.db.advisory import (
    lock_global_mcp_catalog_write,
    lock_server_mcp_config_write,
)
from openctopus_server.db.engine import get_engine
from openctopus_server.db.models import McpConnection, User
from openctopus_server.db.session import get_db
from openctopus_server.devices.dependencies import get_device_registry
from openctopus_server.dto.device import GrantSubjectKind
from openctopus_server.dto.mcp_connections import (
    AuthorizationStarted,
    AuthorizationView,
    BrowserReply,
    ConnectionCredentials,
    ConnectionRevision,
    ConnectionUpdate,
    ConnectionView,
    ConnectionWrite,
    DisconnectResult,
    McpConnectionGrantRequest,
    McpConnectionGrantResponse,
)
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import ConfigError
from openctopus_server.mcp.connections import ConnectionManager
from openctopus_server.mcp.supervisor import ServerMcpSupervisor
from openctopus_server.services import device_connections, server_mcp
from openctopus_server.services import mcp_connections as store

router = APIRouter(prefix="/api/mcp", tags=["Connections"])
_mutation_guard = asyncio.Lock()


class _CallbackAccessFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Uvicorn normally includes query strings, which contain OAuth codes/state.
        if isinstance(record.args, tuple) and len(record.args) == 5:
            client, method, path, version, status = record.args
            if isinstance(path, str) and path.startswith("/api/mcp/oauth/callback"):
                record.args = (client, method, "/api/mcp/oauth/callback", version, status)
        return True


logging.getLogger("uvicorn.access").addFilter(_CallbackAccessFilter())


def manager(request: Request) -> ConnectionManager:
    supervisor = getattr(request.app.state, "server_mcp_supervisor", None)
    if supervisor is None or supervisor.connections is None:
        raise ConfigError(ErrorCode.TOOL_MCP_UNAVAILABLE, "Connection runtime is unavailable")
    return cast(ConnectionManager, supervisor.connections)


async def _revision(
    db: AsyncSession, user: User, connection_id: UUID, revision: int, *, manage: bool = False
) -> McpConnection:
    row = await store.get_connection(db, connection_id, user, manage=manage)
    if row.revision != revision:
        raise ConfigError(ErrorCode.SERVER_MCP_CONFIG_CONFLICT, "Connection changed; reload it")
    return row


async def _publish(
    request: Request,
    db: AsyncSession,
    device_id: UUID | None = None,
    owner_user_id: UUID | None = None,
) -> None:
    async def transition() -> None:
        if device_id:
            await device_connections.publish_device(db, get_device_registry(), device_id)
            return
        if owner_user_id is not None:
            await db.commit()
            return
        authority = request.app.state.server_mcp_authority
        supervisor: ServerMcpSupervisor | None = getattr(
            request.app.state, "server_mcp_supervisor", None
        )
        async with authority.transition():
            try:
                envelope = await store.rebuild_server_authority(db)
                if supervisor:
                    await supervisor.reconcile(envelope)
                authority.publish(envelope)
            except BaseException:
                # The same database transaction owns definitions, grants and projection.
                # Read after the writer boundary before restoring a usable local fence.
                authority.invalidate()
                await db.rollback()
                try:
                    async with asyncio.timeout(30), AsyncSession(get_engine()) as recovery:
                        durable = await server_mcp.load_envelope_after_commit_boundary(recovery)
                    if supervisor:
                        await supervisor.reconcile(durable)
                    authority.publish(durable)
                except BaseException:
                    authority.invalidate()
                    raise
                raise ConfigError(
                    ErrorCode.SERVER_MCP_CONFIG_CONFLICT,
                    "Connection update outcome changed; reload the connection",
                ) from None

    await await_future_cancellation_safe(asyncio.create_task(transition()))


@router.get("/connections", response_model=list[ConnectionView])
async def list_connections(
    request: Request, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
) -> list[dict[str, Any]]:
    return [
        await _view(request, db, row, user) for row in await store.visible_connections(db, user)
    ]


async def _view(
    request: Request, db: AsyncSession, row: McpConnection, user: User
) -> dict[str, Any]:
    view = await store.connection_view(db, row, user)
    runtime = getattr(request.app.state, "server_mcp_supervisor", None)
    if user.is_admin and row.device_id is None and row.owner_user_id is None and runtime:
        slot = runtime.runtime_snapshot(await server_mcp.load_envelope(db)).get(row.name)
        view["runtime"] = slot.model_dump() if slot else None
    return view


@router.post("/connections", status_code=201, response_model=ConnectionView)
async def add_connection(
    body: ConnectionWrite,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    async with _mutation_guard:
        row = await store.write_connection(db, user, body)
        await _publish(request, db, row.device_id, row.owner_user_id)
        return await store.connection_view(db, row, user)


@router.get("/connections/{connection_id}", response_model=ConnectionView)
async def read_connection(
    connection_id: UUID,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    row = await store.get_connection(db, connection_id, user)
    return await _view(request, db, row, user)


@router.put("/connections/{connection_id}", response_model=ConnectionView)
async def update_connection(
    connection_id: UUID,
    body: ConnectionUpdate,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    async with _mutation_guard:
        row = await store.write_connection(
            db, user, body, connection_id=connection_id, revision=body.revision
        )
        await _publish(request, db, row.device_id, row.owner_user_id)
        runtime = getattr(request.app.state, "server_mcp_supervisor", None)
        if runtime and runtime.connections:
            await runtime.connections.cancel_connection(connection_id)
            await runtime.invalidate_connection(connection_id)
            await runtime.connections.prune_stdio(connection_id)
        return await store.connection_view(db, row, user)


@router.delete("/connections/{connection_id}", status_code=204)
async def delete_connection(
    connection_id: UUID,
    body: ConnectionRevision,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    async with _mutation_guard:
        await lock_global_mcp_catalog_write(db)
        await lock_server_mcp_config_write(db)
        row = await _revision(db, user, connection_id, body.revision, manage=True)
        await db.refresh(row, with_for_update=True)
        if row.revision != body.revision:
            raise ConfigError(ErrorCode.SERVER_MCP_CONFIG_CONFLICT, "Connection changed; reload it")
        await db.delete(row)
        await _publish(request, db, row.device_id, row.owner_user_id)
        runtime = getattr(request.app.state, "server_mcp_supervisor", None)
        if runtime and runtime.connections:
            await runtime.connections.cancel_connection(connection_id)
            await runtime.invalidate_connection(connection_id)
            await runtime.connections.prune_stdio(connection_id)
    return Response(status_code=204)


@router.put("/connections/{connection_id}/credentials", response_model=ConnectionView)
async def credentials(
    connection_id: UUID,
    body: ConnectionCredentials,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    async with _mutation_guard:
        row = await _revision(db, user, connection_id, body.revision)
        await store.change_credentials(db, row, user, body.secrets)
        if row.device_id:
            await device_connections.publish_device(db, get_device_registry(), row.device_id)
        else:
            await db.commit()
        runtime = getattr(request.app.state, "server_mcp_supervisor", None)
        if runtime:
            await runtime.invalidate_connection(row.id, store.subject_for(row, user.id))
            if runtime.connections:
                await runtime.connections.cancel_connection(row.id, user.id)
                await runtime.connections.prune_stdio(row.id)
        return await store.connection_view(db, row, user)


@router.post("/connections/{connection_id}/check", response_model=ConnectionView)
async def check_connection(
    connection_id: UUID,
    body: ConnectionRevision,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    row = await _revision(db, user, connection_id, body.revision)
    user_id = user.id
    if row.device_id:
        await device_connections.action(
            db, get_device_registry(), row, user, request.cookies.get(COOKIE_NAME, ""), "check"
        )
        return await store.connection_view(db, row, user)
    await db.commit()
    await manager(request).check(row, user)
    db.expire_all()
    fresh_user = await db.get(User, user_id)
    assert fresh_user is not None
    fresh = await store.get_connection(db, connection_id, fresh_user)
    return await store.connection_view(db, fresh, fresh_user)


@router.post(
    "/connections/{connection_id}/authorize", status_code=202, response_model=AuthorizationStarted
)
async def authorize(
    connection_id: UUID,
    body: ConnectionRevision,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    async with _mutation_guard:
        row = await _revision(db, user, connection_id, body.revision)
        if row.device_id:
            attempt_id = await device_connections.action(
                db,
                get_device_registry(),
                row,
                user,
                request.cookies.get(COOKIE_NAME, ""),
                "authorize",
            )
            return {"attempt_id": str(attempt_id)}
        await db.commit()
        attempt_id = await manager(request).authorize(
            row, user, request.cookies.get(COOKIE_NAME, "")
        )
        return {"attempt_id": str(attempt_id)}


@router.get("/authorizations/{attempt_id}", response_model=AuthorizationView)
async def authorization(
    attempt_id: UUID, request: Request, user: User = Depends(get_current_user)
) -> dict[str, Any]:
    return await manager(request).authorization_view(
        attempt_id, user, request.cookies.get(COOKIE_NAME, "")
    )


@router.delete("/connections/{connection_id}/authorization", status_code=204)
async def cancel_authorization(
    connection_id: UUID,
    body: ConnectionRevision,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    async with _mutation_guard:
        row = await _revision(db, user, connection_id, body.revision)
        store.require_credential_owner(row, user)
        if row.device_id:
            await device_connections.cancel(db, get_device_registry(), row, user)
            return Response(status_code=204)
        await db.commit()
        await manager(request).cancel_connection(row.id, user.id)
    return Response(status_code=204)


@router.post("/connections/{connection_id}/disconnect", response_model=DisconnectResult)
async def disconnect(
    connection_id: UUID,
    body: ConnectionRevision,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    async with _mutation_guard:
        row = await _revision(db, user, connection_id, body.revision)
        if row.device_id:
            from openctopus_server.dto.mcp_connections import SecretChange

            await device_connections.cancel(db, get_device_registry(), row, user)
            grant = await store.change_credentials(db, row, user, SecretChange(action="clear"))
            grant.device_state = "clear_pending"
            grant.provider_revocation = "pending"
            await device_connections.publish_device(db, get_device_registry(), row.device_id)
            return {"local": "pending", "provider_revocation": "pending"}
        await db.commit()
        outcome = await manager(request).disconnect(row, user)
        cleared_grant = await store.get_grant(db, row, user.id)
        if cleared_grant:
            cleared_grant.provider_revocation = outcome
            await db.commit()
    return {"local": "cleared", "provider_revocation": outcome}


@router.get("/oauth/callback")
async def oauth_callback(
    request: Request, user: User = Depends(get_current_user)
) -> RedirectResponse:
    params = request.query_params
    await manager(request).receive_callback(
        user,
        request.cookies.get(COOKIE_NAME, ""),
        AuthorizationCodeResult(
            code=params.get("code", ""),
            state=params.get("state"),
            iss=params.get("iss"),
        ),
    )
    return RedirectResponse(
        "/connections",
        status_code=303,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


@router.post("/authorizations/{attempt_id}/reply", status_code=204)
async def reply_browser(
    attempt_id: UUID, body: BrowserReply, request: Request, user: User = Depends(get_current_user)
) -> Response:
    await manager(request).browser_reply(
        attempt_id, user, request.cookies.get(COOKIE_NAME, ""), body.accepted
    )
    return Response(status_code=204)


@router.get(
    "/connections/{connection_id}/grants",
    response_model=list[McpConnectionGrantResponse],
)
async def list_connection_grants(
    connection_id: UUID,
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    grants = await store.list_shared_grants(db, connection_id=connection_id)
    await db.commit()
    return grants


@router.put(
    "/connections/{connection_id}/grants",
    response_model=McpConnectionGrantResponse,
)
async def upsert_connection_grant(
    connection_id: UUID,
    body: McpConnectionGrantRequest,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    return await store.upsert_shared_grant(
        db,
        connection_id=connection_id,
        subject_kind=body.subject_kind,
        subject_id=body.subject_id,
        granted_by=admin.id,
    )


@router.delete(
    "/connections/{connection_id}/grants/{subject_kind}/{subject_id}",
    status_code=204,
)
async def delete_connection_grant(
    connection_id: UUID,
    subject_kind: GrantSubjectKind,
    subject_id: UUID,
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> Response:
    await store.delete_shared_grant(
        db,
        connection_id=connection_id,
        subject_kind=subject_kind,
        subject_id=subject_id,
    )
    return Response(status_code=204)
