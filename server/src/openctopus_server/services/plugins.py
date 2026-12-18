"""Unified plugin service: catalog state, one-click enable, patch, and uninstall.

Remote MCP presets reuse the existing ``mcp_connections`` machinery (per-user
OAuth DCR or encrypted static credentials). Native plugins store their
enablement and encrypted keys in ``plugin_installations``. Guardrails live in
``system_config`` and are managed by administrators.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.config import get_settings
from openctopus_server.db.models import McpConnection, PluginInstallation, SystemConfig, User
from openctopus_server.devices.protocol import new_uuid7
from openctopus_server.dto.mcp_connections import (
    ConnectionAuth,
    ConnectionWrite,
    SecretChange,
)
from openctopus_server.dto.plugins import (
    PluginCatalogItem,
    PluginEnableRequest,
    PluginEnableResult,
    PluginOptionView,
    PluginPatchRequest,
    PluginStatus,
)
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import AuthError, ConfigError
from openctopus_server.mcp.models import ServerStreamableHttpMcpServerConfig
from openctopus_server.mcp.secrets import decrypt, encrypt
from openctopus_server.plugins.catalog import (
    GUARDRAIL_PLUGINS,
    NATIVE_PLUGINS,
    PLUGIN_CATALOG,
    PluginSpec,
    connection_name_for,
    endpoint_for,
    get_plugin_spec,
)
from openctopus_server.services import mcp_connections as store
from openctopus_server.services import system_config


def _secret_owner(plugin_id: str, scope: str, owner_user_id: UUID | None) -> str:
    return f"plugin:{plugin_id}:{scope}:{owner_user_id if owner_user_id else 'org'}"


def _options_for(spec: PluginSpec) -> list[PluginOptionView]:
    options: list[PluginOptionView] = []
    if spec.kind == "remote_mcp":
        if spec.auth_kind == "oauth":
            options.append(
                PluginOptionView(
                    key="api_key",
                    label="API key or token",
                    kind="secret",
                    required=False,
                )
            )
        else:
            options.append(
                PluginOptionView(
                    key="api_key",
                    label="API key or token",
                    kind="secret",
                    required=True,
                )
            )
        if spec.plugin_id == "google_workspace":
            options.append(
                PluginOptionView(
                    key="services",
                    label="Google services",
                    kind="multiselect",
                    choices=[service.key for service in spec.services],
                    default=list(spec.default_services),
                    required=True,
                )
            )
        if spec.regions:
            options.append(
                PluginOptionView(
                    key="region",
                    label="Region",
                    kind="choice",
                    choices=[region.key for region in spec.regions],
                    default=spec.regions[0].key,
                    required=False,
                )
            )
        if spec.supports_read_only:
            options.append(
                PluginOptionView(
                    key="read_only",
                    label="Read-only tools",
                    kind="bool",
                    default=False,
                    required=False,
                )
            )
    elif spec.plugin_id in {"exa", "youdotcom"}:
        options.append(
            PluginOptionView(
                key="api_key",
                label="API key",
                kind="secret",
                required=False,
            )
        )
    return options


async def _user_mcp_connections(
    db: AsyncSession, user: User, plugin_id: str
) -> list[McpConnection]:
    rows = list(
        await db.scalars(
            select(McpConnection).where(
                McpConnection.owner_user_id == user.id,
                McpConnection.device_id.is_(None),
                McpConnection.definition.op("->>")("plugin_id") == plugin_id,
            )
        )
    )
    rows.sort(key=lambda row: row.name)
    return rows


async def _installation(
    db: AsyncSession,
    plugin_id: str,
    *,
    owner_user_id: UUID | None,
    scope: str,
) -> PluginInstallation | None:
    statement = select(PluginInstallation).where(
        PluginInstallation.plugin_id == plugin_id,
        PluginInstallation.scope == scope,
        PluginInstallation.owner_user_id.is_(None)
        if owner_user_id is None
        else PluginInstallation.owner_user_id == owner_user_id,
    )
    return await db.scalar(statement)


def _mcp_preset_state(
    spec: PluginSpec,
    connections: list[McpConnection],
    grants: dict[UUID, Any],
) -> tuple[bool, bool, PluginStatus, list[UUID], str | None]:
    """Return (enabled, installed, status, connection_ids, detail)."""
    if not connections:
        return False, False, "not_installed", [], None
    connection_ids = [row.id for row in connections]
    enabled = any(row.enabled for row in connections)
    if not enabled:
        return False, True, "disabled", connection_ids, None
    needs_login = False
    needs_key = False
    for row in connections:
        auth = store.auth_config(row)
        grant = grants.get(row.id)
        if auth.method == "oauth" and not (grant and grant.encrypted):
            needs_login = True
        elif auth.method == "static" and not (grant and grant.encrypted):
            needs_key = True
    if spec.plugin_id == "google_workspace":
        detail = f"{sum(1 for row in connections if row.enabled)}/{len(connections)} services enabled"
    else:
        detail = None
    if needs_login:
        return True, True, "login_required", connection_ids, detail
    if needs_key:
        return True, True, "needs_key", connection_ids, detail
    return True, True, "ready", connection_ids, detail


async def catalog_items(db: AsyncSession, user: User) -> list[PluginCatalogItem]:
    """Build the catalog merged with this user's enablement and authorization state."""
    settings = get_settings()
    browser_enabled = await system_config.load_browser_enabled(db)
    defender_enabled = await system_config.load_prompt_injection_defender_enabled(db)
    defender_available = system_config._defender_installed()
    spend = await system_config.load_spend_limits(db)
    shared_exa = await system_config.load_shared_search_key(db, "exa")
    shared_you = await system_config.load_shared_search_key(db, "youdotcom")

    items: list[PluginCatalogItem] = []
    for spec in _catalog_specs():
        if spec.kind == "remote_mcp":
            connections = await _user_mcp_connections(db, user, spec.plugin_id)
            grants = {
                row.id: await store.get_grant(db, row, user.id) for row in connections
            }
            enabled, installed, status, connection_ids, detail = _mcp_preset_state(
                spec, connections, grants
            )
            items.append(
                PluginCatalogItem(
                    plugin_id=spec.plugin_id,
                    display_name=spec.display_name,
                    kind=spec.kind,
                    category=spec.category,
                    summary=spec.summary,
                    auth_kind=spec.auth_kind,
                    admin_only=spec.admin_only,
                    options=_options_for(spec),
                    enabled=enabled,
                    installed=installed,
                    status=status,
                    available=True,
                    connection_ids=connection_ids,
                    detail=detail,
                )
            )
        elif spec.plugin_id == "browser":
            available = bool(settings.browser_cdp_url) and browser_enabled
            row = await _installation(db, "browser", owner_user_id=user.id, scope="user")
            enabled = available and (row.enabled if row is not None else True)
            if not available:
                status = "unavailable"
                detail = (
                    "The cloud browser sidecar is not configured or disabled by an admin."
                )
            elif row is not None and not row.enabled:
                status = "disabled"
                detail = None
            else:
                status = "ready"
                detail = None
            items.append(
                PluginCatalogItem(
                    plugin_id=spec.plugin_id,
                    display_name=spec.display_name,
                    kind=spec.kind,
                    category=spec.category,
                    summary=spec.summary,
                    auth_kind=spec.auth_kind,
                    admin_only=spec.admin_only,
                    options=[],
                    enabled=enabled,
                    installed=row is not None,
                    status=status,
                    available=available,
                    connection_ids=[],
                    detail=detail,
                )
            )
        elif spec.plugin_id in {"exa", "youdotcom"}:
            row = await _installation(db, spec.plugin_id, owner_user_id=user.id, scope="user")
            shared = shared_exa if spec.plugin_id == "exa" else shared_you
            has_key = bool(row and row.encrypted_secret) or shared is not None
            installed = row is not None
            enabled = bool(installed and row is not None and row.enabled and has_key)
            if not installed:
                status = "not_installed"
            elif not (row is not None and row.enabled):
                status = "disabled"
            elif not has_key:
                status = "needs_key"
            else:
                status = "ready"
            items.append(
                PluginCatalogItem(
                    plugin_id=spec.plugin_id,
                    display_name=spec.display_name,
                    kind=spec.kind,
                    category=spec.category,
                    summary=spec.summary,
                    auth_kind=spec.auth_kind,
                    admin_only=spec.admin_only,
                    options=_options_for(spec),
                    enabled=enabled,
                    installed=installed,
                    status=status,
                    available=True,
                    connection_ids=[],
                    detail=None,
                )
            )
        elif spec.plugin_id == "planning":
            items.append(
                PluginCatalogItem(
                    plugin_id=spec.plugin_id,
                    display_name=spec.display_name,
                    kind=spec.kind,
                    category=spec.category,
                    summary=spec.summary,
                    auth_kind=spec.auth_kind,
                    admin_only=spec.admin_only,
                    options=[],
                    enabled=True,
                    installed=True,
                    status="ready",
                    available=True,
                    connection_ids=[],
                    detail=None,
                )
            )
        elif spec.plugin_id == "prompt_injection_defender":
            status = (
                "unavailable" if not defender_available else "ready" if defender_enabled else "disabled"
            )
            items.append(
                PluginCatalogItem(
                    plugin_id=spec.plugin_id,
                    display_name=spec.display_name,
                    kind=spec.kind,
                    category=spec.category,
                    summary=spec.summary,
                    auth_kind=spec.auth_kind,
                    admin_only=spec.admin_only,
                    options=[],
                    enabled=defender_enabled,
                    installed=True,
                    status=status,
                    available=defender_available,
                    connection_ids=[],
                    detail=(
                        None
                        if defender_available
                        else "The optional stackone-defender dependency is not installed."
                    ),
                )
            )
        elif spec.plugin_id == "spend_limits":
            items.append(
                PluginCatalogItem(
                    plugin_id=spec.plugin_id,
                    display_name=spec.display_name,
                    kind=spec.kind,
                    category=spec.category,
                    summary=spec.summary,
                    auth_kind=spec.auth_kind,
                    admin_only=spec.admin_only,
                    options=[],
                    enabled=spend.configured,
                    installed=True,
                    status="ready" if spend.configured else "disabled",
                    available=True,
                    connection_ids=[],
                    detail=None,
                )
            )
    return items


def _catalog_specs() -> list[PluginSpec]:
    return list(PLUGIN_CATALOG)


async def _write_preset_connection(
    db: AsyncSession,
    user: User,
    spec: PluginSpec,
    *,
    service: str | None,
    api_key: str | None,
    read_only: bool | None,
    region: str | None,
    enabled: bool,
) -> McpConnection:
    name = connection_name_for(spec, service)
    existing = await db.scalar(
        select(McpConnection).where(
            McpConnection.owner_user_id == user.id,
            McpConnection.name == name,
        )
    )
    if existing is not None:
        return existing
    if spec.plugin_id == "google_workspace":
        assert service is not None
        url = next(item.endpoint for item in spec.services if item.key == service)
    elif spec.plugin_id == "logfire" and region:
        url = endpoint_for(spec, region=region)
    elif spec.endpoint:
        url = endpoint_for(spec, read_only=bool(read_only))
    else:
        raise ConfigError(ErrorCode.INVALID_REQUEST, "Plugin has no MCP endpoint")

    if api_key:
        auth = ConnectionAuth(
            method="static",
            ownership="personal",
            credential_keys=[spec.credential_header],
        )
        credential_values = {spec.credential_header: SecretStr(_bearer(spec, api_key))}
    else:
        auth = ConnectionAuth(
            method="oauth" if spec.auth_kind == "oauth" else "static",
            ownership="personal",
        )
        if auth.method == "static":
            auth.credential_keys = [spec.credential_header]
        credential_values = None

    config = ServerStreamableHttpMcpServerConfig(
        name=name,
        transport="streamable_http",
        url=url,
    )
    body = ConnectionWrite(
        config=config,
        auth=auth,
        enabled=enabled,
        personal_server=True,
        credential_values=credential_values,
    )
    row = await store.write_connection(db, user, body)
    # Reassign the definition dict so SQLAlchemy tracks the plugin metadata;
    # in-place JSONB mutation alone would not mark the column dirty.
    definition = dict(row.definition)
    definition["plugin_id"] = spec.plugin_id
    if service is not None:
        definition["plugin_service"] = service
    if read_only and spec.read_only_header:
        # ConnectionWrite rejects inline headers, so stamp the server-side
        # read-only marker into the stored definition after the write.
        stored_config = dict(definition.get("config", {}))
        headers = dict(stored_config.get("headers", {}))
        headers[spec.read_only_header] = "true"
        stored_config["headers"] = headers
        definition["config"] = stored_config
    row.definition = definition
    await db.flush()
    if credential_values is not None:
        # The credential owner hashes the definition target, which just
        # changed; re-stamp the same secret under the new target so it stays
        # decryptable.
        await store.change_credentials(
            db, row, user, SecretChange(action="replace", values=credential_values)
        )
    await db.flush()
    return row


def _bearer(spec: PluginSpec, token: str) -> str:
    if spec.bearer_token and not token.lower().startswith("bearer "):
        return f"Bearer {token}"
    return token


async def enable_plugin(
    db: AsyncSession, user: User, plugin_id: str, body: PluginEnableRequest
) -> PluginEnableResult:
    spec = get_plugin_spec(plugin_id)
    if spec is None:
        raise ConfigError(ErrorCode.NOT_FOUND, "Unknown plugin")
    if spec.kind == "remote_mcp":
        return await _enable_mcp_preset(db, user, spec, body)
    if plugin_id in NATIVE_PLUGINS:
        return await _enable_native(db, user, spec, body)
    if plugin_id == "planning":
        return PluginEnableResult(
            plugin_id=plugin_id,
            enabled=True,
            installed=True,
            status="ready",
            detail="Task planning is always on.",
        )
    if plugin_id in GUARDRAIL_PLUGINS:
        return await _enable_guardrail(db, user, plugin_id, body)
    raise ConfigError(ErrorCode.NOT_FOUND, "Unknown plugin")


async def _enable_mcp_preset(
    db: AsyncSession, user: User, spec: PluginSpec, body: PluginEnableRequest
) -> PluginEnableResult:
    if spec.plugin_id == "google_workspace":
        services = body.services or list(spec.default_services)
        known = {service.key for service in spec.services}
        unknown = [service for service in services if service not in known]
        if unknown:
            raise ConfigError(
                ErrorCode.CONFIG_VALIDATION_FAILED,
                f"Unknown Google Workspace services: {', '.join(unknown)}",
            )
        created: list[McpConnection] = []
        for service in services:
            created.append(
                await _write_preset_connection(
                    db,
                    user,
                    spec,
                    service=service,
                    api_key=body.api_key.get_secret_value() if body.api_key else None,
                    read_only=body.read_only,
                    region=body.region,
                    enabled=body.enabled,
                )
            )
        await db.commit()
        requires_login = spec.auth_kind == "oauth" and body.api_key is None and body.enabled
        return PluginEnableResult(
            plugin_id=spec.plugin_id,
            enabled=body.enabled,
            installed=True,
            status="login_required" if requires_login else ("ready" if body.enabled else "disabled"),
            connection_ids=[row.id for row in created],
            requires_login=requires_login,
            detail=f"{len(created)} service connection(s) ready.",
        )

    row = await _write_preset_connection(
        db,
        user,
        spec,
        service=None,
        api_key=body.api_key.get_secret_value() if body.api_key else None,
        read_only=body.read_only,
        region=body.region,
        enabled=body.enabled,
    )
    await db.commit()
    auth = store.auth_config(row)
    requires_login = auth.method == "oauth" and body.enabled
    if not body.enabled:
        status: PluginStatus = "disabled"
    elif auth.method == "oauth":
        status = "login_required"
    elif auth.method == "static" and body.api_key is None:
        status = "needs_key"
    else:
        status = "ready"
    return PluginEnableResult(
        plugin_id=spec.plugin_id,
        enabled=body.enabled,
        installed=True,
        status=status,
        connection_ids=[row.id],
        requires_login=requires_login,
        detail=None,
    )


async def _enable_native(
    db: AsyncSession, user: User, spec: PluginSpec, body: PluginEnableRequest
) -> PluginEnableResult:
    row = await _installation(db, spec.plugin_id, owner_user_id=user.id, scope="user")
    if row is None:
        row = PluginInstallation(
            id=new_uuid7(),
            plugin_id=spec.plugin_id,
            scope="user",
            owner_user_id=user.id,
            enabled=body.enabled,
            settings={},
        )
        db.add(row)
    row.enabled = body.enabled
    if body.api_key is not None:
        row.encrypted_secret = encrypt(
            {"api_key": body.api_key.get_secret_value()},
            owner=_secret_owner(spec.plugin_id, "user", user.id),
        )
    has_key = row.encrypted_secret is not None
    if not has_key:
        shared = await system_config.load_shared_search_key(db, spec.plugin_id)
        has_key = shared is not None
    row.updated_at = datetime.now(UTC)
    await db.flush()
    await db.commit()
    if not body.enabled:
        status: PluginStatus = "disabled"
    elif not has_key:
        status = "needs_key"
    else:
        status = "ready"
    return PluginEnableResult(
        plugin_id=spec.plugin_id,
        enabled=body.enabled and has_key,
        installed=True,
        status=status,
        connection_ids=[],
        requires_login=False,
        detail=None,
    )


async def _enable_guardrail(
    db: AsyncSession, user: User, plugin_id: str, body: PluginEnableRequest
) -> PluginEnableResult:
    if not user.is_admin:
        raise AuthError(ErrorCode.AUTH_FORBIDDEN, "An administrator manages guardrails")
    if plugin_id == "prompt_injection_defender":
        await _set_system_config(db, "prompt_injection_defender_enabled", body.enabled)
        await db.commit()
        return PluginEnableResult(
            plugin_id=plugin_id,
            enabled=bool(body.enabled),
            installed=True,
            status="ready" if body.enabled else "disabled",
        )
    # spend_limits: enabling without limits only reports the current state.
    spend = await system_config.load_spend_limits(db)
    return PluginEnableResult(
        plugin_id=plugin_id,
        enabled=spend.configured,
        installed=True,
        status="ready" if spend.configured else "disabled",
        detail="Configure daily or monthly limits with PATCH /api/plugins/spend_limits.",
    )


async def _set_system_config(db: AsyncSession, key: str, value: Any) -> None:
    row = await db.scalar(select(SystemConfig).where(SystemConfig.key == key))
    if row is None:
        db.add(SystemConfig(key=key, value=value))
    else:
        row.value = value


async def patch_plugin(
    db: AsyncSession, user: User, plugin_id: str, body: PluginPatchRequest
) -> PluginCatalogItem:
    spec = get_plugin_spec(plugin_id)
    if spec is None:
        raise ConfigError(ErrorCode.NOT_FOUND, "Unknown plugin")
    if spec.kind == "remote_mcp":
        await _patch_mcp_preset(db, user, spec, body)
    elif plugin_id in NATIVE_PLUGINS:
        await _patch_native(db, user, spec, body)
    elif plugin_id == "planning":
        pass
    elif plugin_id in GUARDRAIL_PLUGINS:
        await _patch_guardrail(db, user, plugin_id, body)
    await db.commit()
    items = await catalog_items(db, user)
    item = next(item for item in items if item.plugin_id == plugin_id)
    return item


async def _patch_mcp_preset(
    db: AsyncSession, user: User, spec: PluginSpec, body: PluginPatchRequest
) -> None:
    connections = await _user_mcp_connections(db, user, spec.plugin_id)
    if not connections:
        raise ConfigError(ErrorCode.NOT_FOUND, "Plugin is not installed for this user")
    if body.enabled is not None:
        for row in connections:
            row.enabled = body.enabled
            row.revision += 1
    if body.api_key is not None:
        for row in connections:
            auth = store.auth_config(row)
            if auth.method == "static":
                await store.change_credentials(
                    db,
                    row,
                    user,
                    SecretChange(
                        action="replace",
                        values={
                            key: SecretStr(_bearer(spec, body.api_key.get_secret_value()))
                            for key in auth.credential_keys
                        },
                    ),
                )
            else:
                raise ConfigError(
                    ErrorCode.INVALID_REQUEST,
                    "This connection uses OAuth; replace its API key by re-authorizing",
                )


async def _patch_native(
    db: AsyncSession, user: User, spec: PluginSpec, body: PluginPatchRequest
) -> None:
    row = await _installation(db, spec.plugin_id, owner_user_id=user.id, scope="user")
    if row is None:
        raise ConfigError(ErrorCode.NOT_FOUND, "Plugin is not installed for this user")
    if body.enabled is not None:
        row.enabled = body.enabled
    if body.api_key is not None:
        row.encrypted_secret = encrypt(
            {"api_key": body.api_key.get_secret_value()},
            owner=_secret_owner(spec.plugin_id, "user", user.id),
        )
    row.updated_at = datetime.now(UTC)


async def _patch_guardrail(
    db: AsyncSession, user: User, plugin_id: str, body: PluginPatchRequest
) -> None:
    if not user.is_admin:
        raise AuthError(ErrorCode.AUTH_FORBIDDEN, "An administrator manages guardrails")
    if plugin_id == "prompt_injection_defender":
        if body.enabled is not None:
            await _set_system_config(db, "prompt_injection_defender_enabled", body.enabled)
        return
    # spend_limits patches go through the admin config endpoint; accept enabled here.
    if body.enabled is not None and not body.enabled:
        for key in (
            "spend_daily_usd_limit",
            "spend_daily_token_limit",
            "spend_monthly_usd_limit",
            "spend_monthly_token_limit",
        ):
            await _set_system_config(db, key, None)


async def delete_plugin(db: AsyncSession, user: User, plugin_id: str) -> list[UUID]:
    """Uninstall a plugin; returns deleted MCP connection ids for runtime cleanup."""
    spec = get_plugin_spec(plugin_id)
    if spec is None:
        raise ConfigError(ErrorCode.NOT_FOUND, "Unknown plugin")
    if spec.kind == "remote_mcp":
        connections = await _user_mcp_connections(db, user, spec.plugin_id)
        connection_ids = [row.id for row in connections]
        for row in connections:
            await db.delete(row)
        await db.commit()
        return connection_ids
    if plugin_id in NATIVE_PLUGINS:
        installation = await _installation(db, plugin_id, owner_user_id=user.id, scope="user")
        if installation is not None:
            await db.delete(installation)
            await db.commit()
        return []
    if plugin_id == "planning":
        raise ConfigError(ErrorCode.INVALID_REQUEST, "Task planning cannot be uninstalled")
    if plugin_id in GUARDRAIL_PLUGINS:
        if not user.is_admin:
            raise AuthError(ErrorCode.AUTH_FORBIDDEN, "An administrator manages guardrails")
        if plugin_id == "prompt_injection_defender":
            await _set_system_config(db, "prompt_injection_defender_enabled", False)
        else:
            for key in (
                "spend_daily_usd_limit",
                "spend_daily_token_limit",
                "spend_monthly_usd_limit",
                "spend_monthly_token_limit",
            ):
                await _set_system_config(db, key, None)
        await db.commit()
        return []
    raise ConfigError(ErrorCode.NOT_FOUND, "Unknown plugin")


async def user_plugin_secret(
    db: AsyncSession, plugin_id: str, user_id: UUID
) -> str | None:
    """Return the user's own API key for a native plugin, else the org-shared key."""
    row = await _installation(db, plugin_id, owner_user_id=user_id, scope="user")
    if row is not None and row.enabled and row.encrypted_secret:
        data = decrypt(row.encrypted_secret, owner=_secret_owner(plugin_id, "user", user_id))
        value = data.get("api_key")
        if isinstance(value, str) and value:
            return value
    shared = await system_config.load_shared_search_key(db, plugin_id)
    return shared


async def user_plugin_enabled(
    db: AsyncSession, plugin_id: str, user_id: UUID
) -> bool:
    """Whether a user has a native plugin enabled. Browser defaults to enabled."""
    row = await _installation(db, plugin_id, owner_user_id=user_id, scope="user")
    if row is None:
        return plugin_id == "browser"
    return row.enabled
