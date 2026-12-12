from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import and_, delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.db.advisory import (
    lock_global_mcp_catalog_write,
    lock_server_mcp_config_write,
)
from openctopus_server.db.models import Device, McpAuthAttempt, McpConnection, McpGrant, User
from openctopus_server.devices.dependencies import get_device_registry
from openctopus_server.devices.mcp_models import SourceMcpCatalog, SourceMcpServerCatalog
from openctopus_server.devices.protocol import new_uuid7
from openctopus_server.dto.mcp_connections import ConnectionAuth, ConnectionWrite, SecretChange
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import AuthError, ConfigError
from openctopus_server.mcp.catalog import build_server_persisted_catalog
from openctopus_server.mcp.models import (
    ServerMcpEnvelope,
    ServerMcpServerConfig,
    parse_server_mcp_configs,
)
from openctopus_server.mcp.secrets import decrypt, encrypt
from openctopus_server.services import server_mcp


def auth_config(connection: McpConnection) -> ConnectionAuth:
    return ConnectionAuth.model_validate(connection.definition["auth"])


def runtime_config(connection: McpConnection) -> ServerMcpServerConfig:
    return parse_server_mcp_configs([connection.definition["config"]])[0]


def subject_for(connection: McpConnection, user_id: UUID | None) -> str:
    if auth_config(connection).ownership == "shared":
        return "shared"
    if user_id is None:
        raise ValueError("Personal MCP grant requires a user_id")
    return f"user:{user_id}"


def credential_owner(connection: McpConnection, grant: McpGrant) -> str:
    target = hashlib.sha256(
        json.dumps(credential_target(connection.definition), sort_keys=True).encode()
    ).hexdigest()
    return f"mcp:{connection.id}:{target}:{grant.subject}:{grant.revision}"


def credential_target(value: dict[str, Any]) -> dict[str, Any]:
    config = dict(value.get("config", {}))
    for key in ("name", "enabled_capabilities", "max_concurrent_calls"):
        config.pop(key, None)
    auth = dict(value.get("auth", {}))
    auth.pop("allow_in_channels", None)
    return {"config": config, "auth": auth}


def grant_data(connection: McpConnection, grant: McpGrant) -> dict[str, Any]:
    return (
        decrypt(grant.encrypted, owner=credential_owner(connection, grant))
        if grant.encrypted
        else {}
    )


def set_grant_data(connection: McpConnection, grant: McpGrant, data: dict[str, Any]) -> None:
    grant.encrypted = encrypt(data, owner=credential_owner(connection, grant)) if data else None


async def lock_grant(db: AsyncSession, connection_id: UUID, subject: str) -> None:
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"mcp-grant:{connection_id}:{subject}"},
    )


async def get_connection(
    db: AsyncSession, connection_id: UUID, user: User, *, manage: bool = False
) -> McpConnection:
    row = await db.get(McpConnection, connection_id)
    if row is None:
        raise ConfigError(ErrorCode.NOT_FOUND, "Connection not found")
    if row.device_id is not None:
        device = await db.get(Device, row.device_id)
        if device is None or (device.scope == "personal" and device.user_id != user.id):
            raise ConfigError(ErrorCode.NOT_FOUND, "Connection not found")
        if device.scope == "shared":
            if device.shared_access == "bound_channels_only" and not user.is_admin:
                raise ConfigError(ErrorCode.NOT_FOUND, "Connection not found")
            if manage and not user.is_admin:
                raise AuthError(
                    ErrorCode.AUTH_FORBIDDEN,
                    "An administrator manages shared device connections",
                )
    elif manage and not user.is_admin:
        raise AuthError(ErrorCode.AUTH_FORBIDDEN, "An administrator manages Server connections")
    return row


def require_credential_owner(connection: McpConnection, user: User) -> None:
    if auth_config(connection).ownership == "shared" and not user.is_admin:
        raise AuthError(ErrorCode.AUTH_FORBIDDEN, "An administrator manages the shared account")


async def get_grant(
    db: AsyncSession, connection: McpConnection, user_id: UUID | None, *, create: bool = False
) -> McpGrant | None:
    subject = subject_for(connection, user_id)
    grant = await db.get(McpGrant, (connection.id, subject))
    if grant is None and create:
        grant = McpGrant(
            connection_id=connection.id,
            subject=subject,
            user_id=user_id if subject != "shared" else None,
            revision=1,
        )
        db.add(grant)
        await db.flush()
    return grant


async def visible_connections(db: AsyncSession, user: User) -> list[McpConnection]:
    shared_filter = (
        Device.scope == "shared"
        if user.is_admin
        else and_(Device.scope == "shared", Device.shared_access == "all_users")
    )
    return list(
        await db.scalars(
            select(McpConnection)
            .outerjoin(Device, Device.id == McpConnection.device_id)
            .where(
                (McpConnection.device_id.is_(None))
                | shared_filter
                | (Device.user_id == user.id)
            )
            .order_by(McpConnection.name, McpConnection.id)
        )
    )


async def connection_view(db: AsyncSession, row: McpConnection, user: User) -> dict[str, Any]:
    grant = await get_grant(db, row, user.id)
    auth = auth_config(row)
    attempt = await db.scalar(
        select(McpAuthAttempt).where(
            McpAuthAttempt.connection_id == row.id,
            McpAuthAttempt.subject == subject_for(row, user.id),
            McpAuthAttempt.user_id == user.id,
            McpAuthAttempt.expires_at > datetime.now(UTC),
        )
    )
    capabilities = []
    if grant and grant.catalog:
        source = SourceMcpServerCatalog.model_validate_json(
            json.dumps({**grant.catalog, "name": row.name})
        )
        catalog = build_server_persisted_catalog(
            [runtime_config(row).model_copy(update={"enabled_capabilities": []})],
            SourceMcpCatalog(version=1, servers=[source]),
            entry_id_factory=new_uuid7,
        )
        capabilities = [
            {
                "surface": entry.surface,
                "raw_name": entry.raw_name,
                "final_name": entry.final_name,
                "enabled": row.definition["config"].get("enabled_capabilities") is not None
                and (
                    not row.definition["config"]["enabled_capabilities"]
                    or entry.final_name in row.definition["config"]["enabled_capabilities"]
                ),
            }
            for server in catalog.servers
            for entry in server.entries
        ]
    online = (
        row.device_id is None
        or await get_device_registry().get_handle(row.device_id, user_id=user.id) is not None
    )
    device = await db.get(Device, row.device_id) if row.device_id else None
    is_personal_device_site = device is not None and device.scope == "personal"
    # Only the caller's catalog is queried, even for administrators.
    return {
        "id": str(row.id),
        "device_id": str(row.device_id) if row.device_id else None,
        "name": row.name,
        "revision": row.revision,
        "enabled": row.enabled,
        "config": row.definition["config"],
        "auth": auth.model_dump(),
        "has_client_secret": row.app_secret is not None,
        "can_manage": bool(is_personal_device_site or user.is_admin),
        "can_authorize": auth.ownership == "personal" or user.is_admin,
        "authorization": "authorizing"
        if attempt
        else "not_required"
        if auth.method == "none"
        else (
            "authorized"
            if grant and (grant.encrypted or grant.device_state == "authorized")
            else "login_required"
        ),
        "availability": "offline"
        if not online
        else "checking"
        if attempt
        else "unavailable"
        if grant and grant.error
        else ("ready" if grant and grant.catalog is not None else "unchecked"),
        "clear_pending": bool(grant and grant.device_state == "clear_pending"),
        "provider_revocation": grant.provider_revocation if grant else None,
        "checked_at": grant.checked_at.isoformat() if grant and grant.checked_at else None,
        "error": grant.error if grant else None,
        "catalog": grant.catalog if grant else None,
        "capabilities": capabilities,
        "attempt_id": str(attempt.id) if attempt else None,
    }


async def rebuild_server_authority(db: AsyncSession) -> ServerMcpEnvelope:
    """Definitions reserve names; discovery belongs exclusively to each grant."""
    await db.flush()
    current = await server_mcp.load_envelope(db)
    rows = list(await db.scalars(select(McpConnection).where(McpConnection.device_id.is_(None))))
    configs = [
        runtime_config(row).model_copy(update={"enabled_capabilities": None}) for row in rows
    ]
    sources = SourceMcpCatalog(
        version=1,
        servers=[
            SourceMcpServerCatalog(
                name=config.name, tools=[], resources=[], resource_templates=[], prompts=[]
            )
            for config in configs
        ],
    )
    catalog = build_server_persisted_catalog(configs, sources, entry_id_factory=new_uuid7)
    candidate = ServerMcpEnvelope(
        version=1,
        config_revision=current.config_revision + 1,
        mcp_servers=configs,
        mcp_catalog=catalog,
        connection_ids={row.name: row.id for row in rows},
    )
    return await server_mcp.commit_candidate(
        db, base_config_revision=current.config_revision, candidate=candidate
    )


async def write_connection(
    db: AsyncSession,
    user: User,
    body: ConnectionWrite,
    *,
    connection_id: UUID | None = None,
    revision: int | None = None,
) -> McpConnection:
    await lock_global_mcp_catalog_write(db)
    await lock_server_mcp_config_write(db)
    if connection_id:
        row = await get_connection(db, connection_id, user, manage=True)
        await db.refresh(row, with_for_update=True)
        if row.revision != revision:
            raise ConfigError(ErrorCode.SERVER_MCP_CONFIG_CONFLICT, "Connection changed; reload it")
        if body.device_id != row.device_id:
            raise ConfigError(
                ErrorCode.INVALID_REQUEST, "A connection cannot move between execution sites"
            )
    else:
        count = await db.scalar(
            select(func.count())
            .select_from(McpConnection)
            .where(McpConnection.device_id == body.device_id)
        )
        if count is not None and count >= 16:
            raise ConfigError(
                ErrorCode.CONFIG_VALIDATION_FAILED,
                "Each execution site supports at most 16 connections",
            )
        if body.device_id:
            device = await db.get(Device, body.device_id)
            if device is None or (device.scope == "personal" and device.user_id != user.id):
                raise ConfigError(ErrorCode.NOT_FOUND, "Device not found")
            if device.scope == "shared":
                if not user.is_admin:
                    raise AuthError(
                        ErrorCode.AUTH_FORBIDDEN,
                        "An administrator installs shared device connections",
                    )
                if body.auth.ownership != "shared":
                    raise ConfigError(
                        ErrorCode.INVALID_REQUEST,
                        "Shared device connections must use shared ownership",
                    )
            elif body.auth.ownership == "shared":
                raise ConfigError(
                    ErrorCode.INVALID_REQUEST,
                    "Personal device connections belong to their device owner",
                )
        elif not user.is_admin:
            raise AuthError(
                ErrorCode.AUTH_FORBIDDEN, "An administrator installs Server connections"
            )
        row = McpConnection(
            id=new_uuid7(),
            device_id=body.device_id,
            name=body.config.name,
            revision=1,
            enabled=False,
            definition={},
        )
        db.add(row)

    duplicate = await db.scalar(
        select(McpConnection.id).where(
            McpConnection.device_id == body.device_id,
            McpConnection.name == body.config.name,
            McpConnection.id != row.id,
        )
    )
    if duplicate:
        raise ConfigError(
            ErrorCode.SERVER_MCP_CONFIG_CONFLICT, "Connection name is already used at this site"
        )
    definition = {"config": body.config.storage_dict(), "auth": body.auth.model_dump()}
    old = row.definition
    # Cosmetic/allowlist/enable changes retain credentials. Changes to their target or
    # identity invalidate every grant and outstanding callback in the same transaction.
    changing_target = bool(old) and (
        credential_target(old) != credential_target(definition)
        or body.client_secret.action != "keep"
    )
    if changing_target and body.client_secret.action == "keep" and row.app_secret:
        raise ConfigError(
            ErrorCode.INVALID_REQUEST,
            "Replace or clear the application secret when changing its target",
        )
    old_secret = decrypt(row.app_secret, owner=f"mcp-app:{row.id}") if row.app_secret else {}
    if old:
        row.revision += 1
    row.name, row.enabled, row.definition = body.config.name, body.enabled, definition
    await db.execute(delete(McpAuthAttempt).where(McpAuthAttempt.connection_id == row.id))
    if changing_target:
        await db.execute(delete(McpGrant).where(McpGrant.connection_id == row.id))
    app_values = (
        old_secret
        if body.client_secret.action == "keep"
        else (
            {key: value.get_secret_value() for key, value in body.client_secret.values.items()}
            if body.client_secret.action == "replace"
            else {}
        )
    )
    if set(app_values) - {"client_secret"}:
        raise ConfigError(
            ErrorCode.INVALID_REQUEST, "Only client_secret is accepted for application credentials"
        )
    row.app_secret = encrypt(app_values, owner=f"mcp-app:{row.id}") if app_values else None
    await db.flush()
    return row


async def change_credentials(
    db: AsyncSession, row: McpConnection, user: User, change: SecretChange
) -> McpGrant:
    if row.device_id:
        await lock_global_mcp_catalog_write(db)
    expected_revision = row.revision
    fresh = await db.scalar(
        select(McpConnection)
        .where(McpConnection.id == row.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if fresh is None or fresh.revision != expected_revision:
        raise ConfigError(ErrorCode.SERVER_MCP_CONFIG_CONFLICT, "Connection changed; reload it")
    row = fresh
    require_credential_owner(row, user)
    await lock_grant(db, row.id, subject_for(row, user.id))
    grant = await get_grant(db, row, user.id, create=True)
    assert grant is not None
    if change.action == "keep":
        return grant
    if change.action == "replace" and auth_config(row).method != "static":
        raise ConfigError(
            ErrorCode.INVALID_REQUEST, "This connection does not use static credentials"
        )
    grant.revision += 1
    grant.catalog, grant.checked_at, grant.error, grant.device_state = None, None, None, None
    grant.provider_revocation = None
    values = {key: value.get_secret_value() for key, value in change.values.items()}
    if change.action == "replace":
        config = row.definition["config"]
        allowed = auth_config(row).credential_keys
        if (config["transport"] == "stdio" or allowed) and set(values) != set(allowed):
            raise ConfigError(
                ErrorCode.INVALID_REQUEST,
                "Supply exactly the credential names declared for this connection",
            )
        field = "env" if config["transport"] == "stdio" else "headers"
        parse_server_mcp_configs([{**config, field: values}])
    set_grant_data(row, grant, {"static": values} if change.action == "replace" else {})
    await db.execute(
        delete(McpAuthAttempt).where(
            McpAuthAttempt.connection_id == row.id,
            McpAuthAttempt.subject == grant.subject,
        )
    )
    await db.flush()
    return grant
