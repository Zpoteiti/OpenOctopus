"""Unified Plugins API: catalog, one-click enable, patch, and uninstall."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.auth.dependencies import get_current_user
from openctopus_server.db.models import User
from openctopus_server.db.session import get_db
from openctopus_server.dto.plugins import (
    PluginCatalogItem,
    PluginEnableRequest,
    PluginEnableResult,
    PluginPatchRequest,
)
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import ConfigError
from openctopus_server.mcp.supervisor import ServerMcpSupervisor
from openctopus_server.plugins.catalog import get_plugin_spec
from openctopus_server.services import plugins

router = APIRouter(prefix="/api/plugins", tags=["Plugins"])


async def _invalidate(
    request: Request, connection_ids: list[UUID], user_id: UUID
) -> None:
    runtime: ServerMcpSupervisor | None = getattr(
        request.app.state, "server_mcp_supervisor", None
    )
    if runtime is None:
        return
    for connection_id in connection_ids:
        await runtime.invalidate_connection(connection_id)
        if runtime.connections:
            await runtime.connections.cancel_connection(connection_id, user_id)
            await runtime.connections.prune_stdio(connection_id)


@router.get("", response_model=list[PluginCatalogItem])
async def list_catalog(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[PluginCatalogItem]:
    return await plugins.catalog_items(db, user)


@router.post("/{plugin_id}/enable", response_model=PluginEnableResult)
async def enable_plugin(
    plugin_id: str,
    body: PluginEnableRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PluginEnableResult:
    result = await plugins.enable_plugin(db, user, plugin_id, body)
    await _invalidate(request, result.connection_ids, user.id)
    return result


@router.patch("/{plugin_id}", response_model=PluginCatalogItem)
async def patch_plugin(
    plugin_id: str,
    body: PluginPatchRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PluginCatalogItem:
    item = await plugins.patch_plugin(db, user, plugin_id, body)
    await _invalidate(request, item.connection_ids, user.id)
    return item


@router.delete("/{plugin_id}", status_code=204)
async def delete_plugin(
    plugin_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    spec = get_plugin_spec(plugin_id)
    if spec is None:
        raise ConfigError(ErrorCode.NOT_FOUND, "Unknown plugin")
    connection_ids = await plugins.delete_plugin(db, user, plugin_id)
    await _invalidate(request, connection_ids, user.id)
    return Response(status_code=204)
