from __future__ import annotations

import hashlib
import json
import posixpath
import re
import secrets
import unicodedata
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy import ColumnElement, false, or_, select, text
from sqlalchemy import delete as sql_delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.db.advisory import lock_global_mcp_catalog_write
from openctopus_server.db.models import Device, DeviceGrant, DevicePairingCode
from openctopus_server.devices.mcp_catalog import (
    EMPTY_CATALOG_DIGEST,
    McpCatalogError,
    build_persisted_catalog,
    merge_owner_catalogs,
)
from openctopus_server.devices.mcp_models import (
    McpServerConfig,
    PersistedMcpCatalog,
    RemoteMcpServerConfigBase,
    SourceMcpCatalog,
    StdioMcpServerConfig,
    parse_mcp_server_configs,
)
from openctopus_server.devices.protocol import new_uuid7
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import AuthError, DeviceError, WorkspaceError
from openctopus_server.mcp.models import ServerMcpEnvelope
from openctopus_server.mcp.reservation import validate_device_mcp_candidate
from openctopus_server.network_policy import DEFAULT_SSRF_DENYLIST
from openctopus_server.services import acl

DEFAULT_ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "LANG",
    "TERM",
    "SystemRoot",
    "ComSpec",
    "PATHEXT",
    "TEMP",
    "TMP",
    "USERPROFILE",
)

DeviceRole = Literal["owner", "editor", "viewer"]

_DEVICE_NAME = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
EMPTY_MCP_CATALOG = {
    "version": 1,
    "digest": EMPTY_CATALOG_DIGEST,
    "servers": [],
}


@dataclass(frozen=True)
class DeviceSnapshot:
    id: UUID
    user_id: UUID
    name: str
    token_hint: str
    workspace_path: str
    restrict_to_workspace: bool
    ssrf_denylist: list[str]
    created_at: datetime
    shell_timeout_max: int = 600
    env_allowlist: list[str] = field(default_factory=lambda: list(DEFAULT_ENV_ALLOWLIST))
    mcp_servers: list[dict[str, object]] = field(default_factory=list, repr=False)
    mcp_connection_options: list[dict[str, object]] = field(default_factory=list, repr=False)
    mcp_catalog: dict[str, object] = field(default_factory=lambda: deepcopy(EMPTY_MCP_CATALOG))
    config_revision: int = 1


@dataclass(frozen=True)
class AccessibleDevice:
    """A Device as seen by one caller: its effective role and routing name."""

    snapshot: DeviceSnapshot
    role: DeviceRole
    routing_name: str

    @property
    def id(self) -> UUID:
        return self.snapshot.id

    @property
    def owner_id(self) -> UUID:
        return self.snapshot.user_id


def accessible_device_filter(
    user_id: UUID,
    *,
    min_role: Literal["viewer", "editor"] = "viewer",
) -> ColumnElement[bool]:
    return acl.device_access_predicate(user_id, min_role=min_role)


def _owner_predicate(user_id: UUID | None) -> ColumnElement[bool]:
    if user_id is None:
        return false()
    return Device.user_id == user_id


class DevicePatchCommitOutcomeUnknownError(Exception):
    """Wrap a policy commit whose durable outcome cannot be established."""

    def __init__(self, cause: BaseException, *, device_id: UUID) -> None:
        super().__init__("Device policy commit outcome is unknown")
        self.cause = cause
        self.device_id = device_id


def canonicalize_name(raw: str) -> str:
    normalized = unicodedata.normalize("NFC", raw)
    canonical = re.sub(r"\s+", "-", normalized.strip().lower())
    if len(canonical) > 64 or canonical == "server" or _DEVICE_NAME.fullmatch(canonical) is None:
        raise _invalid("Device name is invalid")
    return canonical


def mint_token() -> str:
    return f"openoctopus_dev_{secrets.token_urlsafe(32)}"


def token_digest(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8")).digest()


def token_hint(token: str) -> str:
    return f"{token[:16]}...{token[-6:]}"


DEVICE_PAIRING_CODE_PREFIX = "openoctopus_pair_"
DEVICE_PAIRING_CODE_TTL = timedelta(minutes=10)


def mint_pairing_code() -> str:
    return f"{DEVICE_PAIRING_CODE_PREFIX}{secrets.token_urlsafe(24)}"


def pairing_code_digest(code: str) -> bytes:
    return hashlib.sha256(code.encode("utf-8")).digest()


async def list_owned(db: AsyncSession, *, user_id: UUID) -> list[DeviceSnapshot]:
    rows = list(
        (
            await db.scalars(
                select(Device)
                .where(Device.user_id == user_id)
                .order_by(Device.created_at, Device.id)
            )
        ).all()
    )
    return [_snapshot(row) for row in rows]


async def list_accessible(
    db: AsyncSession,
    *,
    user_id: UUID,
    current_channel_binding_id: UUID | None = None,
    allow_personal_resources: bool = True,
) -> list[AccessibleDevice]:
    """Every Device the user owns or was granted, owned Devices first."""

    items = await acl.list_accessible_devices(
        db,
        user_id=user_id,
        current_channel_binding_id=current_channel_binding_id,
        channel_only=not allow_personal_resources,
    )
    names = acl.disambiguate_device_names(items, user_id=user_id)
    result = [
        AccessibleDevice(
            snapshot=_snapshot(device),
            role=role,
            routing_name=names[device.id],
        )
        for device, role in items
        if role != "none"
    ]
    result.sort(key=lambda item: (item.role != "owner",))
    return result


async def accessible_target(
    db: AsyncSession,
    *,
    user_id: UUID,
    name: str,
    current_channel_binding_id: UUID | None = None,
    allow_personal_resources: bool = True,
) -> AccessibleDevice | None:
    for item in await list_accessible(
        db,
        user_id=user_id,
        current_channel_binding_id=current_channel_binding_id,
        allow_personal_resources=allow_personal_resources,
    ):
        if item.routing_name == name:
            return item
    return None


async def get_accessible_by_id(
    db: AsyncSession,
    *,
    user_id: UUID,
    device_id: UUID,
) -> AccessibleDevice:
    for item in await list_accessible(db, user_id=user_id):
        if item.id == device_id:
            return item
    raise DeviceError(ErrorCode.DEVICE_NOT_FOUND, "Device not found")


async def find_by_token(db: AsyncSession, token: str) -> DeviceSnapshot | None:
    row = await db.scalar(select(Device).where(Device.token_hash == token_digest(token)))
    return _snapshot(row) if row is not None else None


async def owned_id(db: AsyncSession, *, user_id: UUID | None, name: str) -> UUID | None:
    device_id = await db.scalar(
        select(Device.id).where(_owner_predicate(user_id), Device.name == name)
    )
    return device_id if isinstance(device_id, UUID) else None


async def get_owned(db: AsyncSession, *, user_id: UUID | None, name: str) -> DeviceSnapshot:
    device = await db.scalar(select(Device).where(_owner_predicate(user_id), Device.name == name))
    if device is None:
        raise DeviceError(ErrorCode.DEVICE_NOT_FOUND, "Device not found")
    return _snapshot(device)


async def get_owned_by_id(
    db: AsyncSession,
    *,
    user_id: UUID | None,
    device_id: UUID,
) -> DeviceSnapshot:
    device = await db.scalar(
        select(Device).where(_owner_predicate(user_id), Device.id == device_id)
    )
    if device is None:
        raise DeviceError(ErrorCode.DEVICE_NOT_FOUND, "Device not found")
    return _snapshot(device)


def parse_stored_mcp_servers(value: object) -> tuple[McpServerConfig, ...]:
    try:
        return parse_mcp_server_configs(value)
    except ValueError as exc:
        raise DeviceError(
            ErrorCode.CONFIG_VALIDATION_FAILED, "Stored MCP config is invalid"
        ) from exc


def parse_stored_mcp_catalog(value: object) -> PersistedMcpCatalog:
    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        catalog = PersistedMcpCatalog.model_validate_json(encoded, strict=True)
    except (TypeError, ValueError) as exc:
        raise DeviceError(
            ErrorCode.CONFIG_VALIDATION_FAILED, "Stored MCP catalog is invalid"
        ) from exc
    return catalog


def resolve_mcp_secret_markers(
    current: tuple[McpServerConfig, ...],
    candidate: tuple[McpServerConfig, ...],
) -> tuple[McpServerConfig, ...]:
    """Resolve REST redaction markers without allowing them to cross a secret sink."""
    current_by_name = {server.name: server for server in current}
    resolved: list[dict[str, object]] = []
    for server in candidate:
        payload = server.storage_dict()
        previous = current_by_name.get(server.name)
        if isinstance(server, StdioMcpServerConfig):
            marker_values = payload["env"]
            assert isinstance(marker_values, dict)
            old_values: dict[str, str] = {}
            same_sink = isinstance(previous, StdioMcpServerConfig) and _mcp_sink(
                previous
            ) == _mcp_sink(server)
            if isinstance(previous, StdioMcpServerConfig) and same_sink:
                old_values = {key: value.get_secret_value() for key, value in previous.env.items()}
            payload["env"] = _resolve_secret_map(marker_values, old_values, same_sink=same_sink)
        elif isinstance(server, RemoteMcpServerConfigBase):
            marker_values = payload["headers"]
            assert isinstance(marker_values, dict)
            old_values = {}
            same_sink = isinstance(previous, RemoteMcpServerConfigBase) and _mcp_sink(
                previous
            ) == _mcp_sink(server)
            if isinstance(previous, RemoteMcpServerConfigBase) and same_sink:
                old_values = {
                    key: value.get_secret_value() for key, value in previous.headers.items()
                }
            payload["headers"] = _resolve_secret_map(marker_values, old_values, same_sink=same_sink)
        resolved.append(payload)
    try:
        return parse_mcp_server_configs(resolved)
    except ValueError as exc:
        raise DeviceError(
            ErrorCode.DEVICE_INVALID_REQUEST, "MCP server configuration is invalid"
        ) from exc


def _resolve_secret_map(
    candidate: dict[str, object],
    current: dict[str, str],
    *,
    same_sink: bool,
) -> dict[str, str]:
    resolved: dict[str, str] = {}
    for key, value in candidate.items():
        if not isinstance(value, str):
            raise DeviceError(ErrorCode.DEVICE_INVALID_REQUEST, "MCP secret value is invalid")
        if value != "<redacted>":
            resolved[key] = value
            continue
        if not same_sink or key not in current:
            raise DeviceError(
                ErrorCode.CONFIG_VALIDATION_FAILED,
                "A redacted MCP secret can only retain the same key at the same sink",
            )
        resolved[key] = current[key]
    return resolved


def _mcp_sink(server: McpServerConfig) -> tuple[object, ...]:
    if isinstance(server, StdioMcpServerConfig):
        return (
            server.name,
            server.transport,
            server.command,
            tuple(server.args),
            server.cwd,
        )
    assert isinstance(server, RemoteMcpServerConfigBase)
    return (server.name, server.transport, server.url)


def changed_mcp_servers(
    current: tuple[McpServerConfig, ...],
    candidate: tuple[McpServerConfig, ...],
) -> tuple[str, ...]:
    current_by_name = {server.name: server.storage_dict() for server in current}
    return tuple(
        server.name
        for server in candidate
        if current_by_name.get(server.name) != server.storage_dict()
    )


def mcp_configs_storage(configs: tuple[McpServerConfig, ...]) -> list[dict[str, object]]:
    return [server.storage_dict() for server in configs]


def validate_mcp_candidate_against_server(
    *,
    current_configs: tuple[McpServerConfig, ...],
    candidate_configs: tuple[McpServerConfig, ...],
    candidate_catalog: PersistedMcpCatalog,
    server_envelope: ServerMcpEnvelope,
) -> None:
    reserved_names = {config.name for config in server_envelope.mcp_servers}
    enabled_final_names = {
        entry.final_name
        for server in server_envelope.mcp_catalog.servers
        for entry in server.entries
        if entry.enabled
    }
    try:
        validate_device_mcp_candidate(
            current_configs=current_configs,
            candidate_configs=candidate_configs,
            candidate_catalog=candidate_catalog,
            reserved_names=reserved_names,
            server_enabled_final_names=enabled_final_names,
        )
    except McpCatalogError as exc:
        raise _mcp_catalog_device_error(exc) from exc


def validate_mcp_candidate_reservations(
    *,
    current_configs: tuple[McpServerConfig, ...],
    candidate_configs: tuple[McpServerConfig, ...],
    server_envelope: ServerMcpEnvelope,
) -> None:
    """Reject reserved config mutations before remote Device discovery."""
    try:
        validate_device_mcp_candidate(
            current_configs=current_configs,
            candidate_configs=candidate_configs,
            candidate_catalog=PersistedMcpCatalog(
                version=1,
                digest=EMPTY_CATALOG_DIGEST,
                servers=[],
            ),
            reserved_names={config.name for config in server_envelope.mcp_servers},
            server_enabled_final_names=(),
        )
    except McpCatalogError as exc:
        raise _mcp_catalog_device_error(exc) from exc


async def _assert_name_available(
    db: AsyncSession,
    *,
    user_id: UUID,
    name: str,
    exclude_device_id: UUID | None = None,
) -> None:
    """Device names are unique per owner."""

    with db.no_autoflush:
        statement = select(Device.id).where(Device.name == name, Device.user_id == user_id)
        if exclude_device_id is not None:
            statement = statement.where(Device.id != exclude_device_id)
        conflict = await db.scalar(statement.limit(1))
    if conflict is not None:
        raise DeviceError(ErrorCode.DEVICE_NAME_TAKEN, "Device name is already in use")


async def validate_device_catalog_merges(
    db: AsyncSession,
    *,
    device: Device,
    candidate_catalog: PersistedMcpCatalog,
    built_in_names: tuple[str, ...] = (),
) -> None:
    """Validate that one owner's Device MCP catalogs merge without collisions.

    Cross-owner collisions (Devices granted to the same user by different
    owners) are tolerated at runtime by omitting the later Device's MCP tools.
    """

    with db.no_autoflush:
        owner_devices = list(
            (
                await db.scalars(
                    select(Device)
                    .where(Device.user_id == device.user_id)
                    .order_by(Device.created_at, Device.id)
                )
            ).all()
        )
    group: dict[str, PersistedMcpCatalog] = {}
    for row in owner_devices:
        group[row.name] = (
            candidate_catalog
            if row.id == device.id
            else parse_stored_mcp_catalog(row.mcp_catalog)
        )
    group[device.name] = candidate_catalog
    try:
        merge_owner_catalogs(group, built_in_names=built_in_names)
    except McpCatalogError as exc:
        raise _mcp_catalog_device_error(exc) from exc


async def commit_config_candidate(
    db: AsyncSession,
    *,
    user_id: UUID | None,
    device_id: UUID,
    base_config_revision: int,
    fields: set[str],
    new_name: str | None,
    workspace_path: str | None,
    restrict_to_workspace: bool | None,
    ssrf_denylist: list[str] | None,
    shell_timeout_max: int | None,
    env_allowlist: list[str] | None,
    mcp_servers: tuple[McpServerConfig, ...] | None,
    source_catalog: SourceMcpCatalog,
    built_in_names: tuple[str, ...] = (),
) -> tuple[DeviceSnapshot, bool]:
    """Commit a prevalidated full Device candidate in one short transaction."""
    if mcp_servers is not None or "name" in fields:
        await lock_global_mcp_catalog_write(db)
    await _lock_owner_mcp_catalogs(db, user_id)
    device = await _owned_by_id_for_update(db, user_id=user_id, device_id=device_id)
    if device.config_revision != base_config_revision:
        raise DeviceError(ErrorCode.DEVICE_CONFIG_CONFLICT, "Device config revision is stale")
    current_mcp_servers = parse_stored_mcp_servers(device.mcp_servers)
    server_envelope: ServerMcpEnvelope | None = None
    if mcp_servers is not None:
        from openctopus_server.services.server_mcp import load_envelope

        server_envelope = await load_envelope(db)

    changed = _apply_non_mcp_fields(
        device,
        fields=fields,
        new_name=new_name,
        workspace_path=workspace_path,
        restrict_to_workspace=restrict_to_workspace,
        ssrf_denylist=ssrf_denylist,
        shell_timeout_max=shell_timeout_max,
        env_allowlist=env_allowlist,
    )
    if "name" in fields:
        await _assert_name_available(
            db,
            user_id=device.user_id,
            name=device.name,
            exclude_device_id=device.id,
        )
    catalog_for_device: PersistedMcpCatalog | None = None
    if mcp_servers is not None:
        catalog_for_device = parse_stored_mcp_catalog(device.mcp_catalog)
        try:
            candidate_catalog = build_persisted_catalog(
                mcp_servers,
                source_catalog,
                existing_catalog=catalog_for_device,
                built_in_names=built_in_names,
                entry_id_factory=new_uuid7,
            )
        except McpCatalogError as exc:
            raise _mcp_catalog_device_error(exc) from exc
        stored = mcp_configs_storage(mcp_servers)
        catalog_payload = candidate_catalog.model_dump(mode="json")
        if device.mcp_servers != stored or device.mcp_catalog != catalog_payload:
            device.mcp_servers = stored
            device.mcp_catalog = catalog_payload
            changed = True
        catalog_for_device = candidate_catalog
        assert server_envelope is not None
        validate_mcp_candidate_against_server(
            current_configs=current_mcp_servers,
            candidate_configs=mcp_servers,
            candidate_catalog=candidate_catalog,
            server_envelope=server_envelope,
        )

    if mcp_servers is not None or "name" in fields:
        if catalog_for_device is None:
            catalog_for_device = parse_stored_mcp_catalog(device.mcp_catalog)
        await validate_device_catalog_merges(
            db,
            device=device,
            candidate_catalog=catalog_for_device,
            built_in_names=built_in_names,
        )

    if not changed:
        snapshot = _snapshot(device)
        await db.rollback()
        return snapshot, False
    device.config_revision += 1
    await _commit_patch_or_name_conflict(db, device_id=device.id)
    return _snapshot(device), True


def _apply_non_mcp_fields(
    device: Device,
    *,
    fields: set[str],
    new_name: str | None,
    workspace_path: str | None,
    restrict_to_workspace: bool | None,
    ssrf_denylist: list[str] | None,
    shell_timeout_max: int | None,
    env_allowlist: list[str] | None,
) -> bool:
    changed = False
    if "name" in fields:
        if new_name is None:
            raise _invalid("Device name must be a string")
        candidate = canonicalize_name(new_name)
        if device.name != candidate:
            device.name = candidate
            changed = True
    if "workspace_path" in fields:
        if workspace_path is None:
            raise _invalid("Workspace path must be a string")
        _validate_workspace_path(workspace_path)
        if device.workspace_path != workspace_path:
            device.workspace_path = workspace_path
            changed = True
    if "restrict_to_workspace" in fields:
        if restrict_to_workspace is None:
            raise _invalid("Workspace restriction must be a boolean")
        if device.restrict_to_workspace != restrict_to_workspace:
            device.restrict_to_workspace = restrict_to_workspace
            changed = True
    if "ssrf_denylist" in fields:
        if ssrf_denylist is None:
            raise _invalid("SSRF denylist must be an array")
        _validate_ssrf_denylist(ssrf_denylist)
        candidate_denylist = list(ssrf_denylist)
        if device.ssrf_denylist != candidate_denylist:
            device.ssrf_denylist = candidate_denylist
            changed = True
    if "shell_timeout_max" in fields:
        if shell_timeout_max is None:
            raise _invalid("Shell timeout max must be an integer")
        _validate_shell_timeout_max(shell_timeout_max)
        if device.shell_timeout_max != shell_timeout_max:
            device.shell_timeout_max = shell_timeout_max
            changed = True
    if "env_allowlist" in fields:
        if env_allowlist is None:
            raise _invalid("Environment allowlist must be an array")
        _validate_env_allowlist(env_allowlist)
        candidate_allowlist = list(env_allowlist)
        if device.env_allowlist != candidate_allowlist:
            device.env_allowlist = candidate_allowlist
            changed = True
    return changed


async def _lock_owner_mcp_catalogs(db: AsyncSession, user_id: UUID | None) -> None:
    scope_key = str(user_id) if user_id is not None else "shared"
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"openoctopus:mcp_owner:{scope_key}"},
    )


def _mcp_catalog_device_error(exc: McpCatalogError) -> DeviceError:
    try:
        code = ErrorCode(exc.code)
    except ValueError:
        code = ErrorCode.CONFIG_VALIDATION_FAILED
    return DeviceError(code, exc.message)


async def create(
    db: AsyncSession,
    *,
    user_id: UUID,
    name: str,
    workspace_path: str,
    restrict_to_workspace: bool,
    ssrf_denylist: list[str] | None,
    shell_timeout_max: int = 600,
    env_allowlist: list[str] | None = None,
) -> tuple[DeviceSnapshot, str]:
    canonical_name = canonicalize_name(name)
    _validate_workspace_path(workspace_path)
    _validate_ssrf_denylist(ssrf_denylist)
    _validate_shell_timeout_max(shell_timeout_max)
    _validate_env_allowlist(env_allowlist)
    await lock_global_mcp_catalog_write(db)
    await _lock_owner_mcp_catalogs(db, user_id)
    await _assert_name_available(db, user_id=user_id, name=canonical_name)
    token = mint_token()
    device = Device(
        user_id=user_id,
        name=canonical_name,
        token_hash=token_digest(token),
        token_hint=token_hint(token),
        workspace_path=workspace_path,
        restrict_to_workspace=restrict_to_workspace,
        ssrf_denylist=_initial_ssrf_denylist(ssrf_denylist),
        shell_timeout_max=shell_timeout_max,
        env_allowlist=_initial_env_allowlist(env_allowlist),
    )
    db.add(device)
    await _commit_or_name_conflict(db)
    return _snapshot(device), token


async def regenerate_token(
    db: AsyncSession,
    *,
    user_id: UUID | None,
    name: str,
) -> tuple[DeviceSnapshot, str]:
    device = await _owned_for_update(db, user_id=user_id, name=name)
    token = mint_token()
    device.token_hash = token_digest(token)
    device.token_hint = token_hint(token)
    await db.execute(
        sql_delete(DevicePairingCode).where(
            DevicePairingCode.device_id == device.id,
            DevicePairingCode.consumed_at.is_(None),
        )
    )
    await db.commit()
    return _snapshot(device), token


async def create_pairing_code(
    db: AsyncSession,
    *,
    user_id: UUID | None,
    name: str,
) -> tuple[DeviceSnapshot, str, datetime]:
    """Mint a 10-minute one-time pairing code without rotating the device token."""

    device = await _owned_for_update(db, user_id=user_id, name=name)
    now = datetime.now(UTC)
    expires_at = now + DEVICE_PAIRING_CODE_TTL
    await db.execute(
        sql_delete(DevicePairingCode).where(
            DevicePairingCode.device_id == device.id,
            or_(
                DevicePairingCode.consumed_at.is_not(None),
                DevicePairingCode.expires_at <= now,
            ),
        )
    )
    code = mint_pairing_code()
    db.add(
        DevicePairingCode(
            device_id=device.id,
            code_hash=pairing_code_digest(code),
            created_by_user_id=user_id,
            expires_at=expires_at,
        )
    )
    await db.commit()
    return _snapshot(device), code, expires_at


async def redeem_pairing_code(
    db: AsyncSession,
    *,
    code: str,
) -> tuple[DeviceSnapshot, str]:
    """Consume a valid pairing code once and issue a fresh persistent device token."""

    cleaned = code.strip()
    if not cleaned:
        raise DeviceError(ErrorCode.DEVICE_PAIRING_CODE_INVALID, "Pairing code is invalid")
    row = await db.scalar(
        select(DevicePairingCode)
        .where(DevicePairingCode.code_hash == pairing_code_digest(cleaned))
        .with_for_update()
    )
    if row is None:
        raise DeviceError(ErrorCode.DEVICE_PAIRING_CODE_INVALID, "Pairing code is invalid")
    now = datetime.now(UTC)
    if row.consumed_at is not None:
        raise DeviceError(
            ErrorCode.DEVICE_PAIRING_CODE_EXPIRED,
            "Pairing code has already been used",
        )
    if row.expires_at <= now:
        raise DeviceError(ErrorCode.DEVICE_PAIRING_CODE_EXPIRED, "Pairing code has expired")
    device = await db.scalar(
        select(Device).where(Device.id == row.device_id).with_for_update()
    )
    if device is None:
        raise DeviceError(ErrorCode.DEVICE_PAIRING_CODE_INVALID, "Pairing code is invalid")
    token = mint_token()
    row.consumed_at = now
    device.token_hash = token_digest(token)
    device.token_hint = token_hint(token)
    await db.commit()
    return _snapshot(device), token


async def delete(db: AsyncSession, *, user_id: UUID | None, name: str) -> DeviceSnapshot:
    await lock_global_mcp_catalog_write(db)
    await _lock_owner_mcp_catalogs(db, user_id)
    device = await _owned_for_update(db, user_id=user_id, name=name)
    snapshot = _snapshot(device)
    await db.delete(device)
    await db.commit()
    return snapshot


async def _require_owner_by_id(
    db: AsyncSession,
    *,
    owner_id: UUID,
    device_id: UUID,
    message: str,
) -> AccessibleDevice:
    target = await get_accessible_by_id(db, user_id=owner_id, device_id=device_id)
    if target.role != "owner":
        raise AuthError(ErrorCode.AUTH_FORBIDDEN, message)
    return target


async def list_device_grants(
    db: AsyncSession,
    *,
    owner_id: UUID,
    device_id: UUID,
) -> list[acl.GrantView]:
    await _require_owner_by_id(
        db,
        owner_id=owner_id,
        device_id=device_id,
        message="Only the Device owner can view grants",
    )
    return await acl.list_grants(db, DeviceGrant, resource_id=device_id)


async def upsert_device_grant(
    db: AsyncSession,
    *,
    owner_id: UUID,
    device_id: UUID,
    subject_kind: acl.GrantSubjectKind,
    subject_id: UUID,
    role: acl.GrantRole,
) -> acl.GrantView:
    await _require_owner_by_id(
        db,
        owner_id=owner_id,
        device_id=device_id,
        message="Only the Device owner can manage grants",
    )
    device = await _owned_by_id_for_update(db, user_id=owner_id, device_id=device_id)
    return await acl.upsert_grant(
        db,
        DeviceGrant,
        resource_id=device.id,
        owner_id=device.user_id,
        subject_kind=subject_kind,
        subject_id=subject_id,
        role=role,
        granted_by=owner_id,
    )


async def delete_device_grant(
    db: AsyncSession,
    *,
    owner_id: UUID,
    device_id: UUID,
    subject_kind: acl.GrantSubjectKind,
    subject_id: UUID,
) -> None:
    await _require_owner_by_id(
        db,
        owner_id=owner_id,
        device_id=device_id,
        message="Only the Device owner can manage grants",
    )
    device = await _owned_by_id_for_update(db, user_id=owner_id, device_id=device_id)
    removed = await acl.delete_grant(
        db,
        DeviceGrant,
        resource_id=device.id,
        subject_kind=subject_kind,
        subject_id=subject_id,
    )
    if not removed:
        raise DeviceError(ErrorCode.DEVICE_NOT_FOUND, "Device grant not found")


async def transfer_owner(
    db: AsyncSession,
    *,
    owner_id: UUID,
    device_id: UUID,
    new_owner_id: UUID,
) -> DeviceSnapshot:
    """Hand a Device to one of its direct user editors; the old owner becomes editor."""

    await _require_owner_by_id(
        db,
        owner_id=owner_id,
        device_id=device_id,
        message="Only the Device owner can transfer ownership",
    )
    await lock_global_mcp_catalog_write(db)
    await _lock_owner_mcp_catalogs(db, owner_id)
    await _lock_owner_mcp_catalogs(db, new_owner_id)
    device = await _owned_by_id_for_update(db, user_id=owner_id, device_id=device_id)
    if not await acl.direct_user_editor(
        db,
        DeviceGrant,
        resource_id=device.id,
        user_id=new_owner_id,
    ):
        raise _invalid("Ownership can only be transferred to a direct user editor")
    await _assert_name_available(db, user_id=new_owner_id, name=device.name)
    await acl.swap_owner_grants(
        db,
        DeviceGrant,
        resource_id=device.id,
        old_owner_id=owner_id,
        new_owner_id=new_owner_id,
        granted_by=new_owner_id,
    )
    device.user_id = new_owner_id
    await validate_device_catalog_merges(
        db,
        device=device,
        candidate_catalog=parse_stored_mcp_catalog(device.mcp_catalog),
    )
    snapshot = _snapshot(device)
    await _commit_or_name_conflict(db)
    return snapshot


async def _owned_for_update(db: AsyncSession, *, user_id: UUID | None, name: str) -> Device:
    device = await db.scalar(
        select(Device).where(_owner_predicate(user_id), Device.name == name).with_for_update()
    )
    if device is None:
        raise DeviceError(ErrorCode.DEVICE_NOT_FOUND, "Device not found")
    return device


async def _owned_by_id_for_update(
    db: AsyncSession,
    *,
    user_id: UUID | None,
    device_id: UUID,
) -> Device:
    device = await db.scalar(
        select(Device).where(_owner_predicate(user_id), Device.id == device_id).with_for_update()
    )
    if device is None:
        raise DeviceError(ErrorCode.DEVICE_NOT_FOUND, "Device not found")
    return device


async def _commit_or_name_conflict(db: AsyncSession) -> None:
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise DeviceError(ErrorCode.DEVICE_NAME_TAKEN, "Device name is already in use") from exc


async def _commit_patch_or_name_conflict(db: AsyncSession, *, device_id: UUID) -> None:
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise DeviceError(ErrorCode.DEVICE_NAME_TAKEN, "Device name is already in use") from exc
    except BaseException as exc:
        raise DevicePatchCommitOutcomeUnknownError(exc, device_id=device_id) from exc


def _initial_ssrf_denylist(supplied: list[str] | None) -> list[str]:
    if supplied is not None:
        return list(supplied)
    return list(DEFAULT_SSRF_DENYLIST)


def _validate_workspace_path(path: str) -> None:
    if "\x00" in path:
        raise _invalid("Workspace path must not contain NUL")
    if not path.strip():
        raise _invalid("Workspace path must not be empty")


def _validate_ssrf_denylist(entries: list[str] | None) -> None:
    if entries is None:
        return
    if len(entries) > 256 or any(
        "\x00" in entry or not entry.strip() or len(entry) > 512 for entry in entries
    ):
        raise _invalid("SSRF denylist entries must be non-blank and bounded")


def _validate_shell_timeout_max(value: int) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 86400:
        raise _invalid("Shell timeout max must be between 0 and 86400 seconds")


def _validate_env_allowlist(entries: list[str] | None) -> None:
    if entries is None:
        return
    if (
        len(entries) > 64
        or len(entries) != len(set(entries))
        or any(
            not entry
            or len(entry) > 128
            or entry.strip() != entry
            or "=" in entry
            or any(ord(char) < 0x20 for char in entry)
            or entry.upper().startswith("OPENOCTOPUS_")
            for entry in entries
        )
    ):
        raise _invalid("Environment allowlist contains an invalid variable name")


def _initial_env_allowlist(supplied: list[str] | None) -> list[str]:
    return list(DEFAULT_ENV_ALLOWLIST if supplied is None else supplied)


def _snapshot(device: Device) -> DeviceSnapshot:
    from openctopus_server.mcp.secrets import decrypt

    payload = (
        decrypt(device.mcp_secrets, owner=f"device-mcp:{device.id}") if device.mcp_secrets else {}
    )
    return DeviceSnapshot(
        id=device.id,
        user_id=device.user_id,
        name=device.name,
        token_hint=device.token_hint,
        workspace_path=device.workspace_path,
        restrict_to_workspace=device.restrict_to_workspace,
        ssrf_denylist=list(device.ssrf_denylist),
        shell_timeout_max=device.shell_timeout_max,
        env_allowlist=list(device.env_allowlist),
        mcp_servers=deepcopy(payload.get("servers", device.mcp_servers)),
        mcp_connection_options=deepcopy(payload.get("connections", device.mcp_connection_options)),
        mcp_catalog=deepcopy(device.mcp_catalog),
        config_revision=device.config_revision,
        created_at=device.created_at,
    )


def _invalid(message: str) -> DeviceError:
    return DeviceError(ErrorCode.DEVICE_INVALID_REQUEST, message)


_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:")


def _normalize_device_path(raw: str) -> tuple[str, str]:
    """Return ``(kind, normalized_path)`` for lexical confinement checks."""

    posix_like = raw.replace("\\", "/")
    if posix_like == "~":
        return "home", "~"
    if posix_like.startswith("~/"):
        cleaned = posixpath.normpath(posix_like[2:].lstrip("/"))
        if cleaned == ".":
            return "home", "~"
        if cleaned == ".." or cleaned.startswith("../"):
            return "escape", cleaned
        return "home", f"~/{cleaned}"
    if _WINDOWS_DRIVE.match(posix_like):
        drive = posix_like[:2].lower()
        rest = posixpath.normpath("/" + posix_like[2:].lstrip("/"))
        return f"drive:{drive}", rest
    if posix_like.startswith("/"):
        return "abs", posixpath.normpath(posix_like)
    cleaned = posixpath.normpath(posix_like)
    if cleaned == ".." or cleaned.startswith("../"):
        return "escape", cleaned
    return "rel", "" if cleaned == "." else cleaned


def is_path_within_device_workspace(workspace_path: str, candidate_path: str | None) -> bool:
    """Return True when ``candidate_path`` stays lexically inside ``workspace_path``."""

    if candidate_path is None:
        return True
    if "\x00" in candidate_path or "\x00" in workspace_path:
        return False
    stripped = candidate_path.strip()
    if stripped in {"", ".", "./"}:
        return True
    cand_kind, cand_norm = _normalize_device_path(candidate_path)
    if cand_kind == "escape":
        return False
    if cand_kind == "rel":
        return True
    ws_kind, ws_norm = _normalize_device_path(workspace_path)
    if cand_kind != ws_kind:
        return False
    if cand_norm == ws_norm:
        return True
    prefix = "/" if ws_norm == "/" else f"{ws_norm.rstrip('/')}/"
    return cand_norm.startswith(prefix)


def assert_viewer_device_path(workspace_path: str, candidate_path: str | None) -> None:
    if not is_path_within_device_workspace(workspace_path, candidate_path):
        raise WorkspaceError(
            ErrorCode.TOOL_PATH_OUTSIDE_WORKSPACE,
            "Viewers can only access paths inside the device workspace",
        )

