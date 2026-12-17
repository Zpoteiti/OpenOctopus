from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any, Literal, cast
from uuid import UUID

from pydantic import SecretStr
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.db.advisory import (
    lock_global_mcp_catalog_write,
    lock_server_mcp_config_write,
)
from openctopus_server.db.models import (
    ChannelBinding,
    Device,
    McpAuthAttempt,
    McpConnection,
    McpConnectionGrant,
    McpGrant,
    User,
)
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
    ServerStdioMcpServerConfig,
    parse_server_mcp_configs,
)
from openctopus_server.mcp.net_guard import enforce_personal_remote_target
from openctopus_server.mcp.secrets import decrypt, encrypt
from openctopus_server.services import acl, server_mcp


def auth_config(connection: McpConnection) -> ConnectionAuth:
    return ConnectionAuth.model_validate(connection.definition["auth"])


def runtime_config(connection: McpConnection) -> ServerMcpServerConfig:
    return parse_server_mcp_configs([connection.definition["config"]])[0]


def connection_scope(connection: McpConnection) -> Literal["org_server", "personal_server", "device"]:
    if connection.device_id is not None:
        return "device"
    if connection.owner_user_id is not None:
        return "personal_server"
    return "org_server"


def subject_for(connection: McpConnection, user_id: UUID | None) -> str:
    if connection.device_id is not None or auth_config(connection).ownership == "shared":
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
        if device is None:
            raise ConfigError(ErrorCode.NOT_FOUND, "Connection not found")
        role = await acl.resolve_device_role(db, device=device, user_id=user.id)
        if role not in {"owner", "editor"}:
            raise ConfigError(ErrorCode.NOT_FOUND, "Connection not found")
    elif row.owner_user_id is not None:
        if row.owner_user_id != user.id:
            raise ConfigError(ErrorCode.NOT_FOUND, "Connection not found")
    elif manage and not user.is_admin:
        raise AuthError(ErrorCode.AUTH_FORBIDDEN, "An administrator manages Server connections")
    elif auth_config(row).ownership == "shared":
        allowed = await acl.can_use_shared_mcp_connection(
            db,
            connection_id=row.id,
            user_id=user.id,
            is_admin=user.is_admin,
        )
        if not allowed:
            raise ConfigError(ErrorCode.NOT_FOUND, "Connection not found")
    return row


def require_credential_owner(connection: McpConnection, user: User) -> None:
    if connection.device_id is not None:
        return
    if connection.owner_user_id is not None:
        if connection.owner_user_id != user.id:
            raise AuthError(
                ErrorCode.AUTH_FORBIDDEN,
                "Only the connection owner manages its credentials",
            )
        return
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
    visible_shared_ids = await acl.list_visible_shared_mcp_connection_ids(
        db,
        user_id=user.id,
        is_admin=user.is_admin,
    )
    server_rows = list(
        await db.scalars(
            select(McpConnection).where(
                McpConnection.device_id.is_(None),
                McpConnection.owner_user_id.is_(None),
            )
        )
    )
    filtered_server = [
        row
        for row in server_rows
        if visible_shared_ids is None
        or auth_config(row).ownership != "shared"
        or row.id in visible_shared_ids
    ]
    personal_server_rows = list(
        await db.scalars(
            select(McpConnection).where(
                McpConnection.device_id.is_(None),
                McpConnection.owner_user_id == user.id,
            )
        )
    )
    device_rows = list(
        await db.scalars(
            select(McpConnection)
            .join(Device, Device.id == McpConnection.device_id)
            .where(acl.device_access_predicate(user.id, min_role="editor"))
        )
    )
    combined = filtered_server + personal_server_rows + device_rows
    combined.sort(key=lambda row: (row.name, row.id))
    return combined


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
    device = await db.get(Device, row.device_id) if row.device_id else None
    online = (
        row.device_id is None
        or (
            device is not None
            and await get_device_registry().get_handle(row.device_id, user_id=device.user_id)
            is not None
        )
    )
    is_device_site = device is not None
    is_personal_server = row.owner_user_id is not None
    # Only the caller's catalog is queried, even for administrators.
    return {
        "id": str(row.id),
        "device_id": str(row.device_id) if row.device_id else None,
        "owner_user_id": str(row.owner_user_id) if row.owner_user_id else None,
        "scope": connection_scope(row),
        "name": row.name,
        "revision": row.revision,
        "enabled": row.enabled,
        "config": row.definition["config"],
        "auth": auth.model_dump(),
        "has_client_secret": row.app_secret is not None,
        "can_manage": bool(
            is_device_site
            or (is_personal_server and row.owner_user_id == user.id)
            or (not is_personal_server and user.is_admin)
        ),
        "can_authorize": bool(
            is_device_site
            or (is_personal_server and row.owner_user_id == user.id)
            or (not is_personal_server and (auth.ownership == "personal" or user.is_admin))
        ),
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
    rows = list(
        await db.scalars(
            select(McpConnection).where(
                McpConnection.device_id.is_(None),
                McpConnection.owner_user_id.is_(None),
            )
        )
    )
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


async def _guard_personal_remote_targets(body: ConnectionWrite) -> None:
    """Personal Server connections may only reach public HTTPS endpoints."""
    if isinstance(body.config, ServerStdioMcpServerConfig):
        return
    await enforce_personal_remote_target(body.config.url)
    if body.auth.issuer:
        await enforce_personal_remote_target(
            body.auth.issuer, label="Personal Remote MCP OAuth issuer"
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
        owner_id = row.owner_user_id
        if owner_id is not None:
            if body.auth.ownership == "shared":
                raise AuthError(
                    ErrorCode.AUTH_FORBIDDEN,
                    "Only an administrator installs shared Server connections",
                )
            if isinstance(body.config, ServerStdioMcpServerConfig):
                raise ConfigError(
                    ErrorCode.INVALID_REQUEST,
                    "Personal Server connections only support remote HTTP/SSE transports",
                )
    else:
        owner_id = (
            user.id
            if body.device_id is None and (not user.is_admin or body.personal_server)
            else None
        )
        count_stmt = (
            select(func.count())
            .select_from(McpConnection)
            .where(McpConnection.device_id == body.device_id)
        )
        if owner_id is None:
            count_stmt = count_stmt.where(McpConnection.owner_user_id.is_(None))
        else:
            count_stmt = count_stmt.where(McpConnection.owner_user_id == owner_id)
        count = await db.scalar(count_stmt)
        if count is not None and count >= 16:
            raise ConfigError(
                ErrorCode.CONFIG_VALIDATION_FAILED,
                "Each execution site supports at most 16 connections",
            )
        if body.device_id:
            device = await db.get(Device, body.device_id)
            if device is None:
                raise ConfigError(ErrorCode.NOT_FOUND, "Device not found")
            role = await acl.resolve_device_role(db, device=device, user_id=user.id)
            if role == "none":
                raise ConfigError(ErrorCode.NOT_FOUND, "Device not found")
            if role == "viewer":
                raise AuthError(
                    ErrorCode.AUTH_FORBIDDEN,
                    "Viewers cannot install Device connections",
                )
            if body.auth.ownership == "shared":
                raise ConfigError(
                    ErrorCode.INVALID_REQUEST,
                    "Device connections belong to the device site",
                )
        elif owner_id is not None:
            if body.auth.ownership == "shared":
                raise AuthError(
                    ErrorCode.AUTH_FORBIDDEN,
                    "Only an administrator installs shared Server connections",
                )
            if isinstance(body.config, ServerStdioMcpServerConfig):
                raise ConfigError(
                    ErrorCode.INVALID_REQUEST,
                    "Personal Server connections only support remote HTTP/SSE transports",
                )
        elif not user.is_admin:
            raise AuthError(
                ErrorCode.AUTH_FORBIDDEN, "An administrator installs Server connections"
            )
        row = McpConnection(
            id=new_uuid7(),
            device_id=body.device_id,
            owner_user_id=owner_id,
            name=body.config.name,
            revision=1,
            enabled=False,
            definition={},
        )
        db.add(row)

    if owner_id is not None:
        await _guard_personal_remote_targets(body)

    dup_stmt = select(McpConnection.id).where(
        McpConnection.device_id == body.device_id,
        McpConnection.name == body.config.name,
        McpConnection.id != row.id,
    )
    if owner_id is None:
        dup_stmt = dup_stmt.where(McpConnection.owner_user_id.is_(None))
    else:
        dup_stmt = dup_stmt.where(McpConnection.owner_user_id == owner_id)
    duplicate = await db.scalar(dup_stmt)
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
    if body.credential_values is not None:
        if row.device_id is not None:
            raise ConfigError(
                ErrorCode.INVALID_REQUEST,
                "Device connections store credentials through the device credential flow",
            )
        await _write_inline_static_credentials(
            db, row=row, user=user, values=body.credential_values
        )
    return row


async def _write_inline_static_credentials(
    db: AsyncSession,
    *,
    row: McpConnection,
    user: User,
    values: dict[str, SecretStr],
) -> None:
    """Encrypt one-step static credentials into the caller's grant."""
    if auth_config(row).method != "static":
        raise ConfigError(
            ErrorCode.INVALID_REQUEST, "This connection does not use static credentials"
        )
    plain = {key: value.get_secret_value() for key, value in values.items()}
    subject = subject_for(row, user.id)
    await lock_grant(db, row.id, subject)
    grant = await get_grant(db, row, user.id, create=True)
    assert grant is not None
    config = row.definition["config"]
    allowed = auth_config(row).credential_keys
    if (config["transport"] == "stdio" or allowed) and set(plain) != set(allowed):
        raise ConfigError(
            ErrorCode.INVALID_REQUEST,
            "Supply exactly the credential names declared for this connection",
        )
    field = "env" if config["transport"] == "stdio" else "headers"
    parse_server_mcp_configs([{**config, field: plain}])
    grant.revision += 1
    grant.catalog, grant.checked_at, grant.error, grant.device_state = None, None, None, None
    grant.provider_revocation = None
    set_grant_data(row, grant, {"static": plain})
    await db.execute(
        delete(McpAuthAttempt).where(
            McpAuthAttempt.connection_id == row.id,
            McpAuthAttempt.subject == grant.subject,
        )
    )
    await db.flush()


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


async def _require_shared_server_connection(
    db: AsyncSession,
    connection_id: UUID,
) -> McpConnection:
    row = await db.get(McpConnection, connection_id)
    if row is None or row.device_id is not None or row.owner_user_id is not None:
        raise ConfigError(ErrorCode.NOT_FOUND, "Connection not found")
    if auth_config(row).ownership != "shared":
        raise ConfigError(
            ErrorCode.INVALID_REQUEST,
            "Only shared server connections support grants",
        )
    return row


async def list_shared_grants(
    db: AsyncSession,
    *,
    connection_id: UUID,
) -> list[dict[str, Any]]:
    await _require_shared_server_connection(db, connection_id)
    rows = list(
        (
            await db.scalars(
                select(McpConnectionGrant)
                .where(McpConnectionGrant.connection_id == connection_id)
                .order_by(McpConnectionGrant.created_at)
            )
        ).all()
    )
    labels = await _shared_grant_labels(db, [(row.subject_kind, row.subject_id) for row in rows])
    return [
        {
            "subject_kind": cast(acl.GrantSubjectKind, row.subject_kind),
            "subject_id": row.subject_id,
            "subject_label": labels.get((row.subject_kind, row.subject_id)),
            "granted_by": row.granted_by,
            "created_at": row.created_at,
        }
        for row in rows
    ]


async def upsert_shared_grant(
    db: AsyncSession,
    *,
    connection_id: UUID,
    subject_kind: acl.GrantSubjectKind,
    subject_id: UUID,
    granted_by: UUID,
) -> dict[str, Any]:
    await _require_shared_server_connection(db, connection_id)
    if subject_kind == "user":
        if await db.get(User, subject_id) is None:
            raise AuthError(ErrorCode.USER_NOT_FOUND, "User not found")
    elif subject_kind == "channel":
        if await db.get(ChannelBinding, subject_id) is None:
            raise ConfigError(ErrorCode.CHANNEL_BINDING_NOT_FOUND, "Channel binding not found")
    else:
        raise ConfigError(ErrorCode.INVALID_REQUEST, "Grant subject kind is invalid")

    existing = await db.scalar(
        select(McpConnectionGrant).where(
            McpConnectionGrant.connection_id == connection_id,
            McpConnectionGrant.subject_kind == subject_kind,
            McpConnectionGrant.subject_id == subject_id,
        )
    )
    if existing is None:
        existing = McpConnectionGrant(
            connection_id=connection_id,
            subject_kind=subject_kind,
            subject_id=subject_id,
            granted_by=granted_by,
            created_at=datetime.now(UTC),
        )
        db.add(existing)
    else:
        existing.granted_by = granted_by
    await db.flush()
    labels = await _shared_grant_labels(db, [(subject_kind, subject_id)])
    view = {
        "subject_kind": subject_kind,
        "subject_id": subject_id,
        "subject_label": labels.get((subject_kind, subject_id)),
        "granted_by": existing.granted_by,
        "created_at": existing.created_at,
    }
    await db.commit()
    return view


async def delete_shared_grant(
    db: AsyncSession,
    *,
    connection_id: UUID,
    subject_kind: acl.GrantSubjectKind,
    subject_id: UUID,
) -> None:
    await _require_shared_server_connection(db, connection_id)
    result = await db.execute(
        delete(McpConnectionGrant).where(
            McpConnectionGrant.connection_id == connection_id,
            McpConnectionGrant.subject_kind == subject_kind,
            McpConnectionGrant.subject_id == subject_id,
        )
    )
    await db.commit()
    if not result.rowcount:  # type: ignore[attr-defined]
        raise ConfigError(ErrorCode.NOT_FOUND, "Connection grant not found")


async def _shared_grant_labels(
    db: AsyncSession,
    rows: list[tuple[str, UUID]],
) -> dict[tuple[str, UUID], str | None]:
    user_ids = [sid for kind, sid in rows if kind == "user"]
    channel_ids = [sid for kind, sid in rows if kind == "channel"]
    labels: dict[tuple[str, UUID], str | None] = {}
    if user_ids:
        for uid, name in (
            await db.execute(select(User.id, User.name).where(User.id.in_(user_ids)))
        ).all():
            labels[("user", uid)] = name
    if channel_ids:
        for cid, platform, chat_id, display_name in (
            await db.execute(
                select(
                    ChannelBinding.id,
                    ChannelBinding.platform,
                    ChannelBinding.chat_id,
                    ChannelBinding.display_name,
                ).where(ChannelBinding.id.in_(channel_ids))
            )
        ).all():
            labels[("channel", cid)] = display_name or f"{platform}:{chat_id}"
    return labels
