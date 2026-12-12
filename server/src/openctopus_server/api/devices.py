from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from uuid import UUID

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.async_utils import await_future_cancellation_safe
from openctopus_server.auth.dependencies import get_current_user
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
    DevicePatchRequest,
    DeviceResponse,
    DeviceTokenResponse,
    McpDiscoveredCapability,
    McpDiscoveredServer,
    McpServerResponse,
    RemoteMcpServerResponse,
    StdioMcpServerResponse,
)
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import AuthError, DeviceError
from openctopus_server.mcp.models import ServerMcpEnvelope
from openctopus_server.mcp.routes import CompositeMcpSnapshot, build_composite_mcp_snapshot
from openctopus_server.services import devices, server_mcp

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
    is_admin = user.is_admin
    snapshots, _envelope, mcp_snapshot = await _owner_mcp_projection(
        db,
        user_id=caller_user_id,
        include_bound_shared=is_admin,
    )
    await db.commit()
    return [
        await _response(
            snapshot,
            registry,
            caller_user_id=caller_user_id,
            is_admin=is_admin,
            mcp_snapshot=mcp_snapshot,
        )
        for snapshot in snapshots
    ]


@router.post("", status_code=status.HTTP_201_CREATED, response_model=DeviceTokenResponse)
async def create_device(
    body: DeviceCreateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    registry: DeviceRegistry = Depends(get_device_registry),
) -> DeviceTokenResponse:
    caller_user_id = user.id
    is_admin = user.is_admin
    if body.scope == "shared" and not is_admin:
        raise AuthError(ErrorCode.AUTH_FORBIDDEN, "An administrator creates shared devices")
    snapshot, token = await devices.create(
        db,
        user_id=None if body.scope == "shared" else caller_user_id,
        name=body.name,
        scope=body.scope,
        group_exposure=body.group_exposure,
        shared_access=body.shared_access,
        workspace_path=body.workspace_path,
        restrict_to_workspace=body.restrict_to_workspace,
        ssrf_denylist=body.ssrf_denylist,
        shell_timeout_max=body.shell_timeout_max,
        env_allowlist=body.env_allowlist,
    )
    return DeviceTokenResponse(
        token=token,
        device=await _response(
            snapshot,
            registry,
            caller_user_id=caller_user_id,
            is_admin=is_admin,
        ),
    )


@router.get("/{name}/config", response_model=DeviceConfigResponse)
async def get_device_config(
    name: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    registry: DeviceRegistry = Depends(get_device_registry),
) -> DeviceConfigResponse:
    snapshots, envelope, mcp_snapshot = await _owner_mcp_projection(
        db,
        user_id=user.id,
        include_bound_shared=user.is_admin,
    )
    snapshot = _named_snapshot(snapshots, name=name)
    await db.commit()
    return await _config_response(
        snapshot,
        registry,
        envelope=envelope,
        mcp_snapshot=mcp_snapshot,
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
    is_admin = user.is_admin
    target = await _require_manageable_device(
        db,
        user_id=caller_user_id,
        is_admin=is_admin,
        name=name,
    )
    await db.rollback()
    async with _config_update_guard(registry, target.user_id, name, device_id=target.id):
        snapshot = await _build_validate_and_commit(
            db,
            registry,
            user_id=target.user_id,
            device_id=target.id,
            patch=patch,
        )
    snapshots, envelope, mcp_snapshot = await _owner_mcp_projection(
        db,
        user_id=caller_user_id,
        include_bound_shared=is_admin,
    )
    snapshot = _id_snapshot(snapshots, device_id=snapshot.id)
    await db.commit()
    return await _config_response(
        snapshot,
        registry,
        envelope=envelope,
        mcp_snapshot=mcp_snapshot,
    )


async def _require_manageable_device(
    db: AsyncSession,
    *,
    user_id: UUID,
    is_admin: bool,
    name: str,
) -> devices.DeviceSnapshot:
    target = await devices.accessible_target(
        db,
        user_id=user_id,
        name=name,
        include_bound_shared=is_admin,
    )
    if target is None:
        raise DeviceError(ErrorCode.DEVICE_NOT_FOUND, "Device not found")
    if target.scope == "shared" and not is_admin:
        raise AuthError(ErrorCode.AUTH_FORBIDDEN, "An administrator manages shared devices")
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
                    group_exposure=patch.group_exposure,
                    shared_access=patch.shared_access,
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
        "group_exposure",
        "shared_access",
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
    snapshot: devices.DeviceSnapshot,
    registry: DeviceRegistry,
    *,
    envelope: ServerMcpEnvelope,
    mcp_snapshot: CompositeMcpSnapshot,
) -> DeviceConfigResponse:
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
            name=snapshot.name,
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
    is_admin = user.is_admin
    target = await _require_manageable_device(
        db,
        user_id=caller_user_id,
        is_admin=is_admin,
        name=name,
    )
    await db.rollback()
    mutation = asyncio.create_task(
        _regenerate_token_and_invalidate(
            db,
            registry,
            user_id=target.user_id,
            name=name,
        )
    )
    snapshot, token = await await_future_cancellation_safe(mutation)
    snapshots, _envelope, mcp_snapshot = await _owner_mcp_projection(
        db,
        user_id=caller_user_id,
        include_bound_shared=is_admin,
    )
    snapshot = _id_snapshot(snapshots, device_id=snapshot.id)
    await db.commit()
    return DeviceTokenResponse(
        token=token,
        device=await _response(
            snapshot,
            registry,
            caller_user_id=caller_user_id,
            is_admin=is_admin,
            mcp_snapshot=mcp_snapshot,
        ),
    )


@router.delete("/{name}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_device(
    name: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    registry: DeviceRegistry = Depends(get_device_registry),
) -> Response:
    caller_user_id = user.id
    is_admin = user.is_admin
    target = await _require_manageable_device(
        db,
        user_id=caller_user_id,
        is_admin=is_admin,
        name=name,
    )
    await db.rollback()
    mutation = asyncio.create_task(
        _delete_and_invalidate(
            db,
            registry,
            user_id=target.user_id,
            name=name,
        )
    )
    await await_future_cancellation_safe(mutation)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _response(
    snapshot: devices.DeviceSnapshot,
    registry: DeviceRegistry,
    *,
    caller_user_id: UUID,
    is_admin: bool,
    mcp_snapshot: CompositeMcpSnapshot | None = None,
) -> DeviceResponse:
    if mcp_snapshot is None:
        enabled = _enabled_capability_count(snapshot.mcp_catalog)
        assert enabled == 0
        visible = suppressed = 0
    else:
        enabled, visible, suppressed = _mcp_capability_counts(snapshot, mcp_snapshot)
    return DeviceResponse(
        id=snapshot.id,
        name=snapshot.name,
        scope=snapshot.scope,
        group_exposure=snapshot.group_exposure,
        shared_access=snapshot.shared_access,
        can_manage=(snapshot.scope == "personal" or is_admin),
        token_hint=snapshot.token_hint,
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
        online=await registry.is_online(snapshot.id, user_id=caller_user_id),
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
    include_bound_shared: bool = False,
) -> tuple[list[devices.DeviceSnapshot], ServerMcpEnvelope, CompositeMcpSnapshot]:
    for _attempt in range(MCP_AUTHORITY_SNAPSHOT_ATTEMPTS):
        before = await server_mcp.load_envelope(db)
        snapshots = await devices.list_accessible(
            db,
            user_id=user_id,
            include_bound_shared=include_bound_shared,
        )
        envelope = await server_mcp.load_envelope(db)
        if (
            before.config_revision == envelope.config_revision
            and before.mcp_catalog.digest == envelope.mcp_catalog.digest
        ):
            break
    else:
        raise RuntimeError("Server MCP authority changed repeatedly during Device projection")
    owners = [
        OwnerMcpDevice(
            device_id=snapshot.id,
            name=snapshot.name,
            config_revision=snapshot.config_revision,
            catalog=devices.parse_stored_mcp_catalog(snapshot.mcp_catalog),
        )
        for snapshot in snapshots
    ]
    return snapshots, envelope, build_composite_mcp_snapshot(envelope, owners)


def _named_snapshot(
    snapshots: list[devices.DeviceSnapshot],
    *,
    name: str,
) -> devices.DeviceSnapshot:
    for snapshot in snapshots:
        if snapshot.name == name:
            return snapshot
    raise DeviceError(ErrorCode.DEVICE_NOT_FOUND, "Device not found")


def _id_snapshot(
    snapshots: list[devices.DeviceSnapshot],
    *,
    device_id: UUID,
) -> devices.DeviceSnapshot:
    for snapshot in snapshots:
        if snapshot.id == device_id:
            return snapshot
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
