from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openctopus_server.db.advisory import lock_global_mcp_catalog_write
from openctopus_server.db.models import Device, McpAuthAttempt, McpConnection, User
from openctopus_server.devices.mcp_catalog import build_persisted_catalog
from openctopus_server.devices.mcp_models import (
    McpConnectionOptions,
    SourceMcpCatalog,
    SourceMcpServerCatalog,
    parse_mcp_server_configs,
)
from openctopus_server.devices.protocol import (
    McpConnectionActionFrame,
    McpConnectionResultFrame,
    encode_server_frame,
    new_uuid7,
)
from openctopus_server.devices.registry import (
    ConnectionHandle,
    DeviceRegistry,
    snapshot_config_frame,
)
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import ConfigError
from openctopus_server.mcp.secrets import decrypt, encrypt
from openctopus_server.services import devices, server_mcp
from openctopus_server.services import mcp_connections as store


async def publish_device(db: AsyncSession, registry: DeviceRegistry, device_id: UUID) -> None:
    await lock_global_mcp_catalog_write(db)
    device = await db.scalar(select(Device).where(Device.id == device_id).with_for_update())
    if device is None:
        return
    configs, sources, options = [], [], []
    rows = list(
        await db.scalars(
            select(McpConnection)
            .where(McpConnection.device_id == device_id)
            .order_by(McpConnection.name)
        )
    )
    for row in rows:
        raw = dict(row.definition["config"])
        raw.pop("max_concurrent_calls", None)
        auth = store.auth_config(row)
        grant = await store.get_grant(db, row, device.user_id)
        values = store.grant_data(row, grant).get("static", {}) if grant and grant.encrypted else {}
        raw["env" if raw["transport"] == "stdio" else "headers"] = values
        config = parse_mcp_server_configs([raw])[0]
        app = decrypt(row.app_secret, owner=f"mcp-app:{row.id}") if row.app_secret else {}
        options.append(
            McpConnectionOptions(
                connection_id=row.id,
                device_id=device.id,
                owner_id=device.user_id or device.id,
                revision=row.revision,
                grant_revision=grant.revision if grant else 0,
                enabled=row.enabled,
                config=config,
                auth_method=auth.method,
                scopes=auth.scopes,
                client_id=auth.client_id,
                issuer=auth.issuer,
                token_endpoint_auth_method=auth.token_endpoint_auth_method,
                client_secret=app.get("client_secret"),
                clear_pending=bool(grant and grant.device_state == "clear_pending"),
            )
        )
        if row.enabled and grant and grant.catalog:
            configs.append(config)
            sources.append(
                SourceMcpServerCatalog.model_validate(
                    {**grant.catalog, "name": row.name}, strict=False
                )
            )
    catalog = build_persisted_catalog(
        configs, SourceMcpCatalog(version=1, servers=sources), entry_id_factory=new_uuid7
    )
    devices.validate_mcp_candidate_against_server(
        current_configs=devices.parse_stored_mcp_servers(device.mcp_servers),
        candidate_configs=tuple(configs),
        candidate_catalog=catalog,
        server_envelope=await server_mcp.load_envelope(db),
    )
    await devices.validate_device_catalog_merges(
        db,
        device=device,
        candidate_catalog=catalog,
        built_in_names=(),
    )
    clear_configs = [config.storage_dict() for config in configs]
    clear_options = [option.storage_dict() for option in options]
    contains_secrets = any(
        option.client_secret
        or getattr(option.config, "headers", {})
        or getattr(option.config, "env", {})
        for option in options
    )
    device.mcp_secrets = (
        encrypt(
            {"servers": clear_configs, "connections": clear_options},
            owner=f"device-mcp:{device.id}",
        )
        if contains_secrets
        else None
    )
    for wire_config in clear_configs:
        wire_config["env" if wire_config["transport"] == "stdio" else "headers"] = {}
    for option in clear_options:
        option["client_secret"] = None
        wire_config = option["config"]
        wire_config["env" if wire_config["transport"] == "stdio" else "headers"] = {}
    device.mcp_servers, device.mcp_connection_options = clear_configs, clear_options
    device.mcp_catalog = catalog.model_dump(mode="json")
    device.config_revision += 1
    snapshot = devices._snapshot(device)
    # Commit DB and release PostgreSQL advisory + row locks strictly BEFORE WS I/O.
    await db.commit()
    async with registry.config_update_lock(
        user_id=snapshot.user_id,
        device_name=snapshot.name,
        device_id=snapshot.id,
    ):
        await registry.begin_config_update(device_id=snapshot.id, user_id=snapshot.user_id)
        try:
            await registry.push_config(
                device_id=snapshot.id,
                user_id=snapshot.user_id,
                device_name=snapshot.name,
                config=snapshot_config_frame(snapshot),
                config_revision=snapshot.config_revision,
                mcp_catalog=catalog,
            )
        except BaseException:
            # An uncertain apply must close this generation before calls resume.
            await registry.revoke(snapshot.id)
            raise
        finally:
            await registry.abort_config_update(device_id=snapshot.id, user_id=snapshot.user_id)


async def action(
    db: AsyncSession,
    registry: DeviceRegistry,
    row: McpConnection,
    user: User,
    browser_token: str,
    kind: str,
) -> UUID:
    assert row.device_id is not None
    await lock_global_mcp_catalog_write(db)
    expected_revision = row.revision
    await db.refresh(row, with_for_update=True)
    if row.revision != expected_revision:
        raise ConfigError(ErrorCode.SERVER_MCP_CONFIG_CONFLICT, "Connection changed; reload it")
    device = await db.get(Device, row.device_id)
    handle = (
        await registry.get_handle(row.device_id, user_id=device.user_id)
        if device is not None
        else None
    )
    if handle is None:
        raise ConfigError(
            ErrorCode.DEVICE_OFFLINE,
            "Connect this device before starting sign-in or checking tools",
        )
    await store.lock_grant(db, row.id, store.subject_for(row, user.id))
    grant = await store.get_grant(db, row, user.id, create=True)
    assert grant is not None
    await db.execute(delete(McpAuthAttempt).where(McpAuthAttempt.connection_id == row.id))
    if kind == "authorize":
        store.require_credential_owner(row, user)
        if store.auth_config(row).method != "oauth":
            raise ConfigError(
                ErrorCode.INVALID_REQUEST, "This connection does not use managed OAuth"
            )
        grant.revision += 1
        grant.catalog, grant.device_state = None, "authorizing"
    grant.error = None
    attempt = McpAuthAttempt(
        id=new_uuid7(),
        connection_id=row.id,
        user_id=user.id,
        subject=grant.subject,
        connection_revision=row.revision,
        grant_revision=grant.revision,
        browser_hash=hashlib.sha256(browser_token.encode()).digest(),
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    db.add(attempt)
    await publish_device(db, registry, row.device_id)
    frame = McpConnectionActionFrame(
        id=attempt.id,
        connection_id=row.id,
        revision=row.revision,
        grant_revision=grant.revision,
        action="authorize" if kind == "authorize" else "check",
    )
    if not await registry.send_text(handle, encode_server_frame(frame)):
        await db.delete(attempt)
        await db.commit()
        raise ConfigError(ErrorCode.DEVICE_OFFLINE, "Device disconnected; try again")
    return attempt.id


async def cancel(
    db: AsyncSession, registry: DeviceRegistry, row: McpConnection, user: User
) -> None:
    assert row.device_id
    await lock_global_mcp_catalog_write(db)
    await db.refresh(row, with_for_update=True)
    await store.lock_grant(db, row.id, store.subject_for(row, user.id))
    attempts = list(
        await db.scalars(
            select(McpAuthAttempt).where(
                McpAuthAttempt.connection_id == row.id, McpAuthAttempt.user_id == user.id
            )
        )
    )
    if not attempts:
        await db.commit()
        return
    device = await db.get(Device, row.device_id)
    handle = (
        await registry.get_handle(row.device_id, user_id=device.user_id)
        if device is not None
        else None
    )
    cancel_frames: list[str] = []
    for attempt in attempts:
        await db.delete(attempt)
        if handle:
            cancel_frames.append(
                encode_server_frame(
                    McpConnectionActionFrame(
                        id=attempt.id,
                        connection_id=row.id,
                        revision=row.revision,
                        grant_revision=attempt.grant_revision,
                        action="cancel",
                    )
                )
            )
    grant = await store.get_grant(db, row, user.id)
    if grant and grant.device_state == "authorizing":
        grant.revision += 1
        grant.device_state, grant.catalog = "clear_pending", None
    await publish_device(db, registry, row.device_id)
    if handle:
        for payload in cancel_frames:
            await registry.send_text(handle, payload, critical=True)


async def accept_result(
    engine: AsyncEngine,
    registry: DeviceRegistry,
    handle: ConnectionHandle,
    frame: McpConnectionResultFrame,
) -> None:
    if not await registry.is_current(handle):
        return
    async with AsyncSession(engine, expire_on_commit=False) as db:
        await lock_global_mcp_catalog_write(db)
        row = await db.scalar(
            select(McpConnection).where(McpConnection.id == frame.connection_id).with_for_update()
        )
        device = await db.get(Device, handle.device_id)
        if (
            row is None
            or device is None
            or row.device_id != handle.device_id
            or row.revision != frame.revision
        ):
            return
        await store.lock_grant(db, row.id, store.subject_for(row, device.user_id))
        grant = await store.get_grant(db, row, device.user_id)
        if (
            grant is None
            or grant.revision != frame.grant_revision
            or not await registry.is_current(handle)
        ):
            return
        if frame.status == "cleared" and grant.device_state == "clear_pending":
            grant.device_state = "login_required"
            grant.provider_revocation = frame.provider_revocation
            await db.commit()
            return
        if frame.status == "login_required" and grant.device_state == "authorized":
            grant.device_state, grant.catalog = "login_required", None
            grant.error = "Sign in to this connection"
            await publish_device(db, registry, device.id)
            return
        attempt = await db.get(McpAuthAttempt, frame.id)
        if (
            attempt is None
            or attempt.connection_id != row.id
            or attempt.subject != grant.subject
            or attempt.connection_revision != row.revision
            or attempt.grant_revision != grant.revision
            or attempt.expires_at <= datetime.now(UTC)
        ):
            return
        await db.delete(attempt)
        if (
            frame.status in {"authorized", "checked"}
            and frame.catalog
            and frame.catalog.name == row.name
        ):
            grant.catalog, grant.error = frame.catalog.model_dump(mode="json"), None
            grant.device_state = "authorized"
            grant.provider_revocation = None
        else:
            grant.catalog = None
            grant.device_state = (
                "login_required" if frame.status == "login_required" else grant.device_state
            )
            grant.error = "Device connection check or sign-in did not complete"
        grant.checked_at = datetime.now(UTC)
        await publish_device(db, registry, device.id)
