from __future__ import annotations

import asyncio
import json
import shlex
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.async_utils import await_future_cancellation_safe
from openctopus_server.auth.dependencies import get_current_user
from openctopus_server.config import resolve_public_base_url
from openctopus_server.db.models import User
from openctopus_server.db.session import get_db
from openctopus_server.devices.dependencies import get_device_registry
from openctopus_server.devices.mcp_models import McpConnectionOptions, SourceMcpCatalog
from openctopus_server.devices.mcp_routes import OwnerMcpDevice
from openctopus_server.devices.protocol import DeviceConfigFrame
from openctopus_server.devices.registry import (
    ConfigValidation,
    DeviceRegistry,
)
from openctopus_server.dto.device import (
    DeviceConfigIdentity,
    DeviceConfigResponse,
    DeviceCreateRequest,
    DevicePairingCodeResponse,
    DevicePairingCommands,
    DevicePairRequest,
    DevicePairResponse,
    DevicePatchRequest,
    DeviceResponse,
    DeviceTokenResponse,
    GrantSubjectKind,
    McpDiscoveredCapability,
    McpDiscoveredServer,
    McpServerResponse,
    RemoteMcpServerResponse,
    ResourceGrantRequest,
    ResourceGrantResponse,
    ResourceTransferRequest,
    StdioMcpServerResponse,
)
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import AuthError, DeviceError
from openctopus_server.mcp.models import ServerMcpEnvelope
from openctopus_server.mcp.routes import CompositeMcpSnapshot, build_composite_mcp_snapshot
from openctopus_server.services import acl, devices, server_mcp

router = APIRouter(prefix="/api/devices", tags=["Devices"])
CONFIG_TRANSITION_TIMEOUT_SECONDS = 30.0
MCP_AUTHORITY_SNAPSHOT_ATTEMPTS = 3


@router.get("", response_model=list[DeviceResponse])
async def list_devices(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    registry: DeviceRegistry = Depends(get_device_registry),
) -> list[DeviceResponse]:
    caller_user_id = user.id
    items, _envelope, mcp_snapshots = await _owner_mcp_projection(db, user_id=caller_user_id)
    owner_names = await _owner_names(db, items)
    await db.commit()
    return [
        await _response(
            item,
            registry,
            mcp_snapshot=mcp_snapshots[item.owner_id],
            owner_name=owner_names.get(item.owner_id),
        )
        for item in items
    ]


@router.post("", status_code=status.HTTP_201_CREATED, response_model=DeviceTokenResponse)
async def create_device(
    body: DeviceCreateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    registry: DeviceRegistry = Depends(get_device_registry),
) -> DeviceTokenResponse:
    caller_user_id = user.id
    caller_name = getattr(user, "name", None)
    snapshot, token = await devices.create(
        db,
        user_id=caller_user_id,
        name=body.name,
        workspace_path=body.workspace_path,
        restrict_to_workspace=body.restrict_to_workspace,
        ssrf_denylist=body.ssrf_denylist,
        shell_timeout_max=body.shell_timeout_max,
        env_allowlist=body.env_allowlist,
    )
    return DeviceTokenResponse(
        token=token,
        device=await _response(
            devices.AccessibleDevice(snapshot=snapshot, role="owner", routing_name=snapshot.name),
            registry,
            owner_name=caller_name,
        ),
    )


@router.get("/{name}/config", response_model=DeviceConfigResponse)
async def get_device_config(
    name: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    registry: DeviceRegistry = Depends(get_device_registry),
) -> DeviceConfigResponse:
    items, envelope, mcp_snapshots = await _owner_mcp_projection(db, user_id=user.id)
    item = _named_item(items, name=name)
    if item.role == "viewer":
        raise AuthError(ErrorCode.AUTH_FORBIDDEN, "Viewers cannot inspect Device configuration")
    await db.commit()
    return await _config_response(
        item,
        registry,
        envelope=envelope,
        mcp_snapshot=mcp_snapshots[item.owner_id],
    )


@router.patch("/{name}/config", response_model=DeviceConfigResponse)
async def patch_device(
    name: str,
    body: DevicePatchRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    registry: DeviceRegistry = Depends(get_device_registry),
) -> DeviceConfigResponse:
    patch = body
    caller_user_id = user.id
    target = await _require_owned_device(db, user_id=caller_user_id, name=name)
    await db.rollback()
    async with _config_update_guard(
        registry, target.owner_id, target.snapshot.name, device_id=target.id
    ):
        snapshot = await _build_validate_and_commit(
            db,
            registry,
            user_id=target.owner_id,
            device_id=target.id,
            patch=patch,
        )
    items, envelope, mcp_snapshots = await _owner_mcp_projection(db, user_id=caller_user_id)
    item = _id_item(items, device_id=snapshot.id)
    await db.commit()
    return await _config_response(
        item,
        registry,
        envelope=envelope,
        mcp_snapshot=mcp_snapshots[item.owner_id],
    )


async def _require_owned_device(
    db: AsyncSession,
    *,
    user_id: UUID,
    name: str,
) -> devices.AccessibleDevice:
    target = await devices.accessible_target(db, user_id=user_id, name=name)
    if target is None:
        raise DeviceError(ErrorCode.DEVICE_NOT_FOUND, "Device not found")
    if target.role != "owner":
        raise AuthError(ErrorCode.AUTH_FORBIDDEN, "Only the Device owner can manage it")
    return target


async def _build_validate_and_commit(
    db: AsyncSession,
    registry: DeviceRegistry,
    *,
    user_id: UUID | None,
    device_id: UUID,
    patch: DevicePatchRequest,
) -> devices.DeviceSnapshot:
    current = await devices.get_owned_by_id(db, user_id=user_id, device_id=device_id)
    if current.config_revision != patch.base_config_revision:
        raise DeviceError(ErrorCode.DEVICE_CONFIG_CONFLICT, "Device config revision is stale")
    if _non_mcp_noop(current, patch):
        await db.rollback()
        return current
    candidate_mcp = devices.parse_stored_mcp_servers(current.mcp_servers)
    await db.rollback()
    validation: ConfigValidation | None = None
    transition_deadline = asyncio.get_running_loop().time() + CONFIG_TRANSITION_TIMEOUT_SECONDS
    transition = asyncio.create_task(
        _commit_and_activate_candidate(
            db,
            registry,
            user_id=user_id,
            patch=patch,
            current=current,
            candidate_mcp=candidate_mcp,
            source_catalog=(
                validation.source_catalog
                if validation is not None
                else SourceMcpCatalog(version=1, servers=[])
            ),
            validation=validation,
            transition_deadline=transition_deadline,
        )
    )
    return await await_future_cancellation_safe(transition)


async def _commit_and_activate_candidate(
    db: AsyncSession,
    registry: DeviceRegistry,
    *,
    user_id: UUID | None,
    patch: DevicePatchRequest,
    current: devices.DeviceSnapshot,
    candidate_mcp: tuple[object, ...],
    source_catalog: SourceMcpCatalog,
    validation: ConfigValidation | None,
    transition_deadline: float | None = None,
) -> devices.DeviceSnapshot:
    try:
        deadline = transition_deadline
        if deadline is None:
            deadline = asyncio.get_running_loop().time() + CONFIG_TRANSITION_TIMEOUT_SECONDS
        activation: asyncio.Task[bool] | None = None
        async with asyncio.timeout_at(deadline):
            fence_installed = False
            try:
                fence_installed = await registry.begin_config_update(
                    device_id=current.id,
                    user_id=user_id,
                    expected_handle=(validation.handle if validation is not None else None),
                )
                if validation is not None and not fence_installed:
                    raise DeviceError(
                        ErrorCode.DEVICE_CONFIG_CONFLICT,
                        "Device connection was replaced",
                    )
                snapshot, changed = await devices.commit_config_candidate(
                    db,
                    user_id=user_id,
                    device_id=current.id,
                    base_config_revision=patch.base_config_revision,
                    fields=set(patch.model_fields_set) - {"base_config_revision", "mcp_servers"},
                    new_name=patch.name,
                    workspace_path=patch.workspace_path,
                    restrict_to_workspace=patch.restrict_to_workspace,
                    ssrf_denylist=patch.ssrf_denylist,
                    shell_timeout_max=patch.shell_timeout_max,
                    env_allowlist=patch.env_allowlist,
                    mcp_servers=None,
                    source_catalog=source_catalog,
                )
            except devices.DevicePatchCommitOutcomeUnknownError as exc:
                cleanup = asyncio.create_task(
                    _close_and_retire_config_update(
                        db,
                        registry,
                        device_id=exc.device_id,
                        user_id=user_id,
                    )
                )
                try:
                    await await_future_cancellation_safe(cleanup)
                finally:
                    raise exc.cause
            except BaseException:
                cleanup = asyncio.create_task(
                    _close_and_discard_candidate(
                        db,
                        registry,
                        device_id=current.id,
                        user_id=user_id,
                        fence_installed=fence_installed,
                        validation=validation,
                    )
                )
                try:
                    await await_future_cancellation_safe(cleanup)
                finally:
                    raise
            if not changed:
                await _close_and_discard_candidate(
                    db,
                    registry,
                    device_id=current.id,
                    user_id=user_id,
                    fence_installed=fence_installed,
                    validation=validation,
                )
                return snapshot

            handoff: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
            activation = asyncio.create_task(
                _activate_committed_candidate(
                    db,
                    registry,
                    snapshot=snapshot,
                    validation=validation,
                    handoff=handoff,
                )
            )
            try:
                await asyncio.shield(handoff)
            except BaseException:
                activation.cancel()
                cleanup = asyncio.create_task(
                    _settle_activation_and_retire(
                        activation,
                        registry,
                        device_id=snapshot.id,
                        user_id=snapshot.user_id,
                        handoff=handoff,
                    )
                )
                try:
                    await await_future_cancellation_safe(cleanup)
                finally:
                    raise
    except TimeoutError as exc:
        raise DeviceError(
            ErrorCode.DEVICE_CONFIG_CONFLICT,
            "Device configuration transition timed out",
        ) from exc

    assert activation is not None
    await await_future_cancellation_safe(activation)
    return snapshot


async def _close_and_discard_candidate(
    db: AsyncSession,
    registry: DeviceRegistry,
    *,
    device_id: UUID,
    user_id: UUID | None,
    fence_installed: bool,
    validation: ConfigValidation | None,
) -> None:
    try:
        if fence_installed:
            await registry.abort_config_update(device_id=device_id, user_id=user_id)
    finally:
        try:
            if validation is not None:
                await registry.discard_validated_config(validation)
        finally:
            await db.close()


async def _close_and_retire_config_update(
    db: AsyncSession,
    registry: DeviceRegistry,
    *,
    device_id: UUID,
    user_id: UUID | None,
) -> None:
    try:
        await db.close()
    finally:
        await registry.retire_config_update(device_id=device_id, user_id=user_id)


async def _activate_committed_candidate(
    db: AsyncSession,
    registry: DeviceRegistry,
    *,
    snapshot: devices.DeviceSnapshot,
    validation: ConfigValidation | None,
    handoff: asyncio.Future[bool],
) -> bool:
    async def _push() -> bool:
        try:
            pushed = await registry.push_config(
                device_id=snapshot.id,
                user_id=snapshot.user_id,
                device_name=snapshot.name,
                config=_snapshot_config_frame(snapshot),
                config_revision=snapshot.config_revision,
                mcp_catalog=devices.parse_stored_mcp_catalog(snapshot.mcp_catalog),
                frame_id=(validation.id if validation is not None else None),
                expected_handle=(validation.handle if validation is not None else None),
                handoff_future=handoff,
            )
        except asyncio.CancelledError:
            if not handoff.done():
                handoff.cancel()
            raise
        except BaseException as exc:
            if not handoff.done():
                handoff.set_exception(exc)
            raise
        if not handoff.done():
            handoff.set_result(pushed)
        return pushed

    try:
        await db.close()
    except asyncio.CancelledError:
        if not handoff.done():
            handoff.cancel()
        raise
    except BaseException:
        await _push()
        raise
    return await _push()


async def _settle_activation_and_retire(
    activation: asyncio.Task[bool],
    registry: DeviceRegistry,
    *,
    device_id: UUID,
    user_id: UUID | None,
    handoff: asyncio.Future[bool],
) -> None:
    await asyncio.gather(activation, return_exceptions=True)
    if handoff.done() and not handoff.cancelled():
        try:
            handoff.result()
        except BaseException:
            pass
        else:
            return
    await registry.retire_config_update(device_id=device_id, user_id=user_id)


def _non_mcp_noop(snapshot: devices.DeviceSnapshot, patch: DevicePatchRequest) -> bool:
    for field in (
        "workspace_path",
        "restrict_to_workspace",
        "ssrf_denylist",
        "shell_timeout_max",
        "env_allowlist",
    ):
        if field in patch.model_fields_set and getattr(patch, field) != getattr(snapshot, field):
            return False
    if "name" in patch.model_fields_set:
        if patch.name is None or devices.canonicalize_name(patch.name) != snapshot.name:
            return False
    return True


def _device_config_frame(
    current: devices.DeviceSnapshot,
    patch: DevicePatchRequest,
    mcp_servers: tuple[object, ...],
) -> DeviceConfigFrame:
    from typing import cast

    from openctopus_server.devices.mcp_models import McpServerConfig

    def selected(field: str) -> object:
        if field not in patch.model_fields_set:
            return getattr(current, field)
        value = getattr(patch, field)
        if value is None:
            raise DeviceError(ErrorCode.DEVICE_INVALID_REQUEST, f"{field} cannot be null")
        return value

    return DeviceConfigFrame(
        workspace_path=cast(str, selected("workspace_path")),
        restrict_to_workspace=cast(bool, selected("restrict_to_workspace")),
        ssrf_denylist=list(cast(list[str], selected("ssrf_denylist"))),
        shell_timeout_max=cast(int, selected("shell_timeout_max")),
        env_allowlist=list(cast(list[str], selected("env_allowlist"))),
        mcp_servers=list(cast(tuple[McpServerConfig, ...], mcp_servers)),
    )


def _snapshot_config_frame(snapshot: devices.DeviceSnapshot) -> DeviceConfigFrame:
    return DeviceConfigFrame(
        workspace_path=snapshot.workspace_path,
        restrict_to_workspace=snapshot.restrict_to_workspace,
        ssrf_denylist=snapshot.ssrf_denylist,
        shell_timeout_max=snapshot.shell_timeout_max,
        env_allowlist=snapshot.env_allowlist,
        mcp_servers=list(devices.parse_stored_mcp_servers(snapshot.mcp_servers)),
        mcp_connections=[
            McpConnectionOptions.model_validate_json(json.dumps(option))
            for option in snapshot.mcp_connection_options
        ],
    )


async def _config_response(
    item: devices.AccessibleDevice,
    registry: DeviceRegistry,
    *,
    envelope: ServerMcpEnvelope,
    mcp_snapshot: CompositeMcpSnapshot,
) -> DeviceConfigResponse:
    snapshot = item.snapshot
    configs = devices.parse_stored_mcp_servers(snapshot.mcp_servers)
    catalog = devices.parse_stored_mcp_catalog(snapshot.mcp_catalog)
    discovered = {
        config.name: McpDiscoveredServer(
            tools=[],
            resources=[],
            resource_templates=[],
            prompts=[],
        )
        for config in configs
    }
    surface_fields = {
        "tool": "tools",
        "resource": "resources",
        "resource_template": "resource_templates",
        "prompt": "prompts",
    }
    for server in catalog.servers:
        projection = discovered.setdefault(
            server.name,
            McpDiscoveredServer(
                tools=[],
                resources=[],
                resource_templates=[],
                prompts=[],
            ),
        )
        for entry in server.entries:
            target = getattr(projection, surface_fields[entry.surface])
            key = (snapshot.id, entry.entry_id)
            suppression_reason = mcp_snapshot.suppression_by_entry.get(key)
            provider_visible = any(
                route.device_id == snapshot.id and route.entry_id == entry.entry_id
                for route in mcp_snapshot.device_routes
            )
            assert not entry.enabled or provider_visible or suppression_reason is not None
            target.append(
                McpDiscoveredCapability(
                    raw_name=entry.raw_name,
                    final_name=entry.final_name,
                    enabled=entry.enabled,
                    provider_visible=provider_visible,
                    suppression_reason=suppression_reason,
                )
            )
    redacted: list[McpServerResponse] = []
    reserved_names = {config.name for config in envelope.mcp_servers}
    for config in configs:
        payload = config.storage_dict()
        shadowed = config.name in reserved_names
        payload["effective_status"] = "shadowed_by_server" if shadowed else "active"
        payload["shadowed_by"] = config.name if shadowed else None
        if config.transport == "stdio":
            payload["env"] = {key: "<redacted>" for key in config.env}
            redacted.append(StdioMcpServerResponse.model_validate(payload))
        else:
            payload["headers"] = {key: "<redacted>" for key in config.headers}
            redacted.append(RemoteMcpServerResponse.model_validate(payload))
    return DeviceConfigResponse(
        device=DeviceConfigIdentity(
            name=item.routing_name,
            online=await registry.is_online(snapshot.id, user_id=snapshot.user_id),
            config_revision=snapshot.config_revision,
        ),
        mcp_servers=redacted,
        mcp_catalog_digest=catalog.digest,
        mcp_discovered=discovered,
    )


@router.post("/{name}/regenerate-token", response_model=DeviceTokenResponse)
async def regenerate_device_token(
    name: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    registry: DeviceRegistry = Depends(get_device_registry),
) -> DeviceTokenResponse:
    caller_user_id = user.id
    caller_name = getattr(user, "name", None)
    target = await _require_owned_device(db, user_id=caller_user_id, name=name)
    await db.rollback()
    mutation = asyncio.create_task(
        _regenerate_token_and_invalidate(
            db,
            registry,
            user_id=target.owner_id,
            name=target.snapshot.name,
        )
    )
    snapshot, token = await await_future_cancellation_safe(mutation)
    items, _envelope, mcp_snapshots = await _owner_mcp_projection(db, user_id=caller_user_id)
    item = _id_item(items, device_id=snapshot.id)
    await db.commit()
    return DeviceTokenResponse(
        token=token,
        device=await _response(
            item,
            registry,
            mcp_snapshot=mcp_snapshots[item.owner_id],
            owner_name=caller_name,
        ),
    )


def _ps_single_quoted(value: str) -> str:
    return value.replace("'", "''")


@router.post(
    "/{name}/pairing-codes",
    status_code=status.HTTP_201_CREATED,
    response_model=DevicePairingCodeResponse,
)
async def create_device_pairing_code(
    name: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> DevicePairingCodeResponse:
    target = await _require_owned_device(db, user_id=user.id, name=name)
    snapshot, code, expires_at = await devices.create_pairing_code(
        db,
        user_id=target.owner_id,
        name=target.snapshot.name,
    )
    server_url = resolve_public_base_url(str(request.base_url).rstrip("/")).rstrip("/")
    unix_command = (
        f"curl -fsSL {shlex.quote(f'{server_url}/install.sh')} | "
        f"bash -s -- --server {shlex.quote(server_url)} --pair-code {shlex.quote(code)}"
    )
    ps_server = _ps_single_quoted(server_url)
    ps_code = _ps_single_quoted(code)
    powershell_command = (
        f"& ([scriptblock]::Create((irm '{ps_server}/install.ps1'))) "
        f"-Server '{ps_server}' -PairCode '{ps_code}'"
    )
    return DevicePairingCodeResponse(
        code=code,
        expires_at=expires_at,
        expires_in_seconds=int(devices.DEVICE_PAIRING_CODE_TTL.total_seconds()),
        device_name=snapshot.name,
        server_url=server_url,
        commands=DevicePairingCommands(
            unix=unix_command,
            powershell=powershell_command,
        ),
    )


@router.post("/pair", response_model=DevicePairResponse)
async def pair_device(
    body: DevicePairRequest,
    db: AsyncSession = Depends(get_db),
    registry: DeviceRegistry = Depends(get_device_registry),
) -> DevicePairResponse:
    mutation = asyncio.create_task(_redeem_pairing_and_invalidate(db, registry, code=body.code))
    snapshot, token = await await_future_cancellation_safe(mutation)
    return DevicePairResponse(
        device_id=snapshot.id,
        device_name=snapshot.name,
        token=token,
        token_hint=snapshot.token_hint,
    )


@router.delete("/{name}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_device(
    name: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    registry: DeviceRegistry = Depends(get_device_registry),
) -> Response:
    caller_user_id = user.id
    target = await _require_owned_device(db, user_id=caller_user_id, name=name)
    await db.rollback()
    mutation = asyncio.create_task(
        _delete_and_invalidate(
            db,
            registry,
            user_id=target.owner_id,
            name=target.snapshot.name,
        )
    )
    await await_future_cancellation_safe(mutation)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{device_id}/grants", response_model=list[ResourceGrantResponse])
async def list_device_grants(
    device_id: UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[ResourceGrantResponse]:
    grants = await devices.list_device_grants(db, owner_id=user.id, device_id=device_id)
    await db.commit()
    return [_grant_response(grant) for grant in grants]


@router.put("/{device_id}/grants", response_model=ResourceGrantResponse)
async def upsert_device_grant(
    device_id: UUID,
    body: ResourceGrantRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ResourceGrantResponse:
    grant = await devices.upsert_device_grant(
        db,
        owner_id=user.id,
        device_id=device_id,
        subject_kind=body.subject_kind,
        subject_id=body.subject_id,
        role=body.role,
    )
    return _grant_response(grant)


@router.delete(
    "/{device_id}/grants/{subject_kind}/{subject_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_device_grant(
    device_id: UUID,
    subject_kind: GrantSubjectKind,
    subject_id: UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    await devices.delete_device_grant(
        db,
        owner_id=user.id,
        device_id=device_id,
        subject_kind=subject_kind,
        subject_id=subject_id,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{device_id}/transfer", response_model=DeviceResponse)
async def transfer_device(
    device_id: UUID,
    body: ResourceTransferRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    registry: DeviceRegistry = Depends(get_device_registry),
) -> DeviceResponse:
    caller_user_id = user.id
    snapshot = await devices.transfer_owner(
        db,
        owner_id=caller_user_id,
        device_id=device_id,
        new_owner_id=body.new_owner_id,
    )
    # A live connection is authenticated as the previous owner; make it reconnect.
    await registry.revoke(snapshot.id)
    items, _envelope, mcp_snapshots = await _owner_mcp_projection(db, user_id=caller_user_id)
    item = _id_item(items, device_id=snapshot.id)
    owner_names = await _owner_names(db, [item])
    await db.commit()
    return await _response(
        item,
        registry,
        mcp_snapshot=mcp_snapshots[item.owner_id],
        owner_name=owner_names.get(item.owner_id),
    )


def _grant_response(grant: acl.GrantView) -> ResourceGrantResponse:
    return ResourceGrantResponse(
        subject_kind=grant.subject_kind,
        subject_id=grant.subject_id,
        subject_label=grant.subject_label,
        role=grant.role,
        granted_by=grant.granted_by,
        created_at=grant.created_at,
    )


async def _owner_names(
    db: AsyncSession,
    items: list[devices.AccessibleDevice],
) -> dict[UUID, str]:
    owner_ids = {item.owner_id for item in items}
    if not owner_ids:
        return {}
    rows = (await db.execute(select(User.id, User.name).where(User.id.in_(owner_ids)))).all()
    return {row_id: row_name for row_id, row_name in rows}


async def _response(
    item: devices.AccessibleDevice,
    registry: DeviceRegistry,
    *,
    mcp_snapshot: CompositeMcpSnapshot | None = None,
    owner_name: str | None = None,
) -> DeviceResponse:
    snapshot = item.snapshot
    if mcp_snapshot is None:
        enabled = _enabled_capability_count(snapshot.mcp_catalog)
        assert enabled == 0
        visible = suppressed = 0
    else:
        enabled, visible, suppressed = _mcp_capability_counts(snapshot, mcp_snapshot)
    return DeviceResponse(
        id=snapshot.id,
        name=item.routing_name,
        owner_id=snapshot.user_id,
        owner_name=owner_name,
        role=item.role,
        can_manage=item.role == "owner",
        can_edit_mcp=item.role in {"owner", "editor"},
        token_hint=snapshot.token_hint if item.role == "owner" else "",
        workspace_path=snapshot.workspace_path,
        restrict_to_workspace=snapshot.restrict_to_workspace,
        ssrf_denylist=snapshot.ssrf_denylist,
        shell_timeout_max=snapshot.shell_timeout_max,
        env_allowlist=snapshot.env_allowlist,
        config_revision=snapshot.config_revision,
        mcp_config_count=len(snapshot.mcp_servers),
        mcp_enabled_capability_count=enabled,
        mcp_provider_visible_capability_count=visible,
        mcp_suppressed_capability_count=suppressed,
        mcp_catalog_digest=str(snapshot.mcp_catalog["digest"]),
        online=await registry.is_online(snapshot.id, user_id=snapshot.user_id),
        created_at=snapshot.created_at,
    )


def _enabled_capability_count(catalog: dict[str, object]) -> int:
    servers = catalog.get("servers")
    if not isinstance(servers, list):
        return 0
    count = 0
    for server in servers:
        if not isinstance(server, dict):
            continue
        entries = server.get("entries")
        if not isinstance(entries, list):
            continue
        count += sum(isinstance(entry, dict) and entry.get("enabled") is True for entry in entries)
    return count


def _mcp_capability_counts(
    snapshot: devices.DeviceSnapshot,
    mcp_snapshot: CompositeMcpSnapshot,
) -> tuple[int, int, int]:
    enabled = _enabled_capability_count(snapshot.mcp_catalog)
    visible = sum(route.device_id == snapshot.id for route in mcp_snapshot.device_routes)
    suppressed = sum(
        device_id == snapshot.id for device_id, _entry_id in mcp_snapshot.suppression_by_entry
    )
    assert visible + suppressed == enabled
    return enabled, visible, suppressed


async def _owner_mcp_projection(
    db: AsyncSession,
    *,
    user_id: UUID,
) -> tuple[
    list[devices.AccessibleDevice],
    ServerMcpEnvelope,
    dict[UUID, CompositeMcpSnapshot],
]:
    """Project accessible Devices with one MCP snapshot per Device owner.

    Each owner's catalogs are validated together at write time, so grouping by
    owner keeps management projections deterministic even when the caller can
    see Devices from several owners whose catalogs would collide.
    """

    for _attempt in range(MCP_AUTHORITY_SNAPSHOT_ATTEMPTS):
        before = await server_mcp.load_envelope(db)
        items = await devices.list_accessible(db, user_id=user_id)
        envelope = await server_mcp.load_envelope(db)
        if (
            before.config_revision == envelope.config_revision
            and before.mcp_catalog.digest == envelope.mcp_catalog.digest
        ):
            break
    else:
        raise RuntimeError("Server MCP authority changed repeatedly during Device projection")
    by_owner: dict[UUID, list[OwnerMcpDevice]] = {}
    for item in items:
        by_owner.setdefault(item.owner_id, []).append(
            OwnerMcpDevice(
                device_id=item.id,
                name=item.snapshot.name,
                config_revision=item.snapshot.config_revision,
                catalog=devices.parse_stored_mcp_catalog(item.snapshot.mcp_catalog),
            )
        )
    snapshots = {
        owner_id: build_composite_mcp_snapshot(envelope, owners)
        for owner_id, owners in by_owner.items()
    }
    return items, envelope, snapshots


def _named_item(
    items: list[devices.AccessibleDevice],
    *,
    name: str,
) -> devices.AccessibleDevice:
    for item in items:
        if item.routing_name == name:
            return item
    raise DeviceError(ErrorCode.DEVICE_NOT_FOUND, "Device not found")


def _id_item(
    items: list[devices.AccessibleDevice],
    *,
    device_id: UUID,
) -> devices.AccessibleDevice:
    for item in items:
        if item.id == device_id:
            return item
    raise DeviceError(ErrorCode.DEVICE_NOT_FOUND, "Device not found")


async def _after_commit[T](
    db: AsyncSession,
    invalidate: Callable[[], Awaitable[T]],
) -> T:
    try:
        await db.close()
    finally:
        result = await invalidate()
    return result


async def _regenerate_token_and_invalidate(
    db: AsyncSession,
    registry: DeviceRegistry,
    *,
    user_id: UUID | None,
    name: str,
) -> tuple[devices.DeviceSnapshot, str]:
    snapshot, token = await devices.regenerate_token(db, user_id=user_id, name=name)
    await _after_commit(db, lambda: registry.revoke(snapshot.id))
    return snapshot, token


async def _redeem_pairing_and_invalidate(
    db: AsyncSession,
    registry: DeviceRegistry,
    *,
    code: str,
) -> tuple[devices.DeviceSnapshot, str]:
    snapshot, token = await devices.redeem_pairing_code(db, code=code)
    await _after_commit(db, lambda: registry.revoke(snapshot.id))
    return snapshot, token


async def _delete_and_invalidate(
    db: AsyncSession,
    registry: DeviceRegistry,
    *,
    user_id: UUID | None,
    name: str,
) -> devices.DeviceSnapshot:
    snapshot = await devices.delete(db, user_id=user_id, name=name)
    await _after_commit(db, lambda: registry.remove_device(snapshot.id))
    return snapshot


@asynccontextmanager
async def _config_update_guard(
    registry: DeviceRegistry,
    user_id: UUID | None,
    device_name: str,
    *,
    device_id: UUID | None = None,
) -> AsyncIterator[None]:
    lock_factory = getattr(registry, "config_update_lock", None)
    if lock_factory is None:
        yield
        return
    async with lock_factory(
        user_id=user_id,
        device_name=device_name,
        device_id=device_id,
    ):
        yield
