"""Device REST API: pairing, capabilities, 3-tier sharing, file browsing.

Design notes:

- Devices are private to their home team; ``device_shares`` rows extend access
  to other users or orgs. Every endpoint gates on that rule (404 otherwise).
- **Empty-path normalization is structural**: ``?path=`` / ``?path=""`` /
  missing all list the root (``"."``) — v1's classic 500 is impossible here,
  and the normalized path is echoed back in every response.
- Hard capability switches are enforced server-side by ``DeviceRpcService``
  before any RPC leaves the replica; denials are audited
  (``devices.capability.denied``) and surfaced as 403
  ``{"error": "device_capability_disabled", "capability": ...}``.
"""

from __future__ import annotations

import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import select

from ovo_server.api.deps import Ctx, require_team_member
from ovo_server.api.schemas import (
    DeviceExecOut,
    DeviceExecRequest,
    DeviceFileListOut,
    DeviceFileReadOut,
    DeviceOut,
    DeviceUpdateRequest,
    FileEntryOut,
    FileWriteOut,
    FileWriteRequest,
    PairingCodeOut,
    ResourceShareCreateRequest,
    ResourceShareOut,
    TransferOwnershipRequest,
)
from ovo_server.models import Device, TeamRole, User
from ovo_server.protocol.device_rpc import CAPABILITY_FLAG_BY_OP
from ovo_server.services.audit import record_audit
from ovo_server.services.device_rpc import DeviceRpcService, RpcCallResult
from ovo_server.services.device_service import (
    PAIRING_CODE_TTL_SECONDS,
    create_pairing_code,
    is_device_online,
    list_accessible_devices,
    list_device_shares,
    list_devices_for_invoker_all_orgs,
    resolve_device_role,
    revoke_device_share,
    share_device,
    transfer_device_ownership,
)
from ovo_server.services.file_paths import PathEscapeError, normalize_relative_path
from ovo_server.services.rate_limit import enforce_rate_limit

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/teams", tags=["devices"])
me_devices_router = APIRouter(tags=["devices"])

MemberGate = Annotated[None, Depends(require_team_member(None))]

# Pairing-code minting abuse limits (M4): (limit, window seconds).
_PAIRING_CODE_IP_LIMIT = (20, 60)
_PAIRING_CODE_USER_LIMIT = (20, 60)


def _device_out(
    device: Device,
    *,
    effective_role: str | None = None,
    display_name: str | None = None,
) -> DeviceOut:
    # Phase 3 P3-PR0: online semantics are shared with the agent routing
    # layer (single source of truth in services.device_service).
    online = is_device_online(device)
    return DeviceOut(
        id=device.id,
        team_id=device.team_id,
        user_id=device.user_id,
        name=device.name,
        platform=device.platform,
        allow_exec=device.allow_exec,
        allow_file_write=device.allow_file_write,
        allow_web_fetch=device.allow_web_fetch,
        allow_browser=device.allow_browser,
        allow_screen=device.allow_screen,
        allow_input=device.allow_input,
        workspace_path=device.workspace_path,
        last_seen_at=device.last_seen_at,
        online=online,
        effective_role=effective_role,
        display_name=display_name or device.name,
    )


def _rpc_detail(result: RpcCallResult, op: str) -> dict[str, object]:
    code = result.error.code if result.error is not None else "device_error"
    message = result.error.message if result.error is not None else "device reported failure"
    detail: dict[str, object] = {"error": code, "message": message}
    if code == "device_capability_disabled":
        detail["capability"] = CAPABILITY_FLAG_BY_OP.get(op)
        detail["op"] = op
    return detail


_STATUS_BY_CODE = {
    "device_capability_disabled": status.HTTP_403_FORBIDDEN,
    "device_permission_denied": status.HTTP_403_FORBIDDEN,
    "device_offline": status.HTTP_503_SERVICE_UNAVAILABLE,
    "device_timeout": status.HTTP_504_GATEWAY_TIMEOUT,
    "device_unreachable": status.HTTP_502_BAD_GATEWAY,
    "device_error": status.HTTP_502_BAD_GATEWAY,
    "bad_response": status.HTTP_502_BAD_GATEWAY,
}


def _raise_for_rpc(result: RpcCallResult, op: str) -> None:
    if result.ok:
        return
    raise HTTPException(
        status_code=_STATUS_BY_CODE.get(
            result.error.code if result.error else "device_error", status.HTTP_502_BAD_GATEWAY
        ),
        detail=_rpc_detail(result, op),
    )


async def _require_device(ctx: Ctx, team_id: uuid.UUID, device_id: uuid.UUID) -> Device:
    """Load a device reachable from the caller's team; 404 otherwise."""
    rpc = DeviceRpcService(ctx.database, ctx.bus, ctx.settings)
    device = await rpc.load_device(device_id, team_id)
    if device is None:
        raise HTTPException(status_code=404, detail="device not found")
    return device


# -- pairing codes -----------------------------------------------------------------


@router.post(
    "/{team_id}/devices/pairing-codes",
    response_model=PairingCodeOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_pairing(
    request: Request, ctx: Ctx, team_id: uuid.UUID, _gate: MemberGate
) -> PairingCodeOut:
    """Issue a one-time 10-minute pairing code (plaintext shown exactly once).

    Rate limited per IP and per user: pairing codes are the only way to bind a
    new remote-control device, so minting them is not something to flood.
    """
    enforce_rate_limit(request, "devices:pairing-code:ip", *_PAIRING_CODE_IP_LIMIT)
    enforce_rate_limit(
        request,
        "devices:pairing-code:user",
        *_PAIRING_CODE_USER_LIMIT,
        extra_key=str(ctx.user.user_id),
    )
    async with ctx.database.session() as db:
        plaintext, row = await create_pairing_code(
            db, team_id=team_id, user_id=ctx.user.user_id
        )
        expires_at = row.expires_at
        await db.commit()
    return PairingCodeOut(
        code=plaintext, expires_at=expires_at, ttl_seconds=PAIRING_CODE_TTL_SECONDS
    )


# -- device registry ------------------------------------------------------------------


@router.get("/{team_id}/devices", response_model=list[DeviceOut])
async def list_devices(ctx: Ctx, team_id: uuid.UUID, _gate: MemberGate) -> list[DeviceOut]:
    """Devices of the home team plus every explicitly granted device (OrgGroup-filtered)."""
    async with ctx.database.session() as db:
        devices = await list_accessible_devices(db, team_id)
        out: list[DeviceOut] = []
        for device in devices:
            role = await resolve_device_role(
                db, device, user_id=ctx.user.user_id, active_team_id=team_id
            )
            if role is None:
                continue
            out.append(_device_out(device, effective_role=role))
        await db.commit()
    return out


async def _require_home_membership(ctx: Ctx, team_id: uuid.UUID) -> None:
    """Home-team admin gate for device administration endpoints."""
    from ovo_server.services.team_service import require_membership

    async with ctx.database.session() as db:
        try:
            await require_membership(
                db, team_id=team_id, user_id=ctx.user.user_id, minimum_role=TeamRole.ADMIN
            )
        except Exception:  # noqa: BLE001 — mapped to 403 below
            raise HTTPException(status_code=403, detail="admin role required") from None


@router.patch("/{team_id}/devices/{device_id}", response_model=DeviceOut)
async def update_device(
    ctx: Ctx,
    team_id: uuid.UUID,
    device_id: uuid.UUID,
    payload: DeviceUpdateRequest,
    _gate: MemberGate,
) -> DeviceOut:
    """Rename and/or toggle hard capability switches (home-team admins)."""
    await _require_home_membership(ctx, team_id)

    async with ctx.database.session() as db:
        device = await db.get(Device, device_id)
        if device is None or device.team_id != team_id:
            raise HTTPException(status_code=404, detail="device not found")

        changed: dict[str, object] = {}
        if payload.name is not None:
            from ovo_server.agent.multidevice import is_reserved_cloud_target

            cleaned_name = payload.name.strip()
            if is_reserved_cloud_target(cleaned_name):
                raise HTTPException(
                    status_code=422,
                    detail=f"device name '{cleaned_name}' is reserved for the cloud server",
                )
            device.name = cleaned_name
            changed["name"] = cleaned_name
        if payload.workspace_path is not None:
            device.workspace_path = payload.workspace_path.strip() or None
            changed["workspace_path"] = device.workspace_path
        for flag in (
            "allow_exec",
            "allow_file_write",
            "allow_web_fetch",
            "allow_browser",
            "allow_screen",
            "allow_input",
        ):
            value = getattr(payload, flag)
            if value is not None and getattr(device, flag) != value:
                setattr(device, flag, value)
                changed[flag] = value

        await record_audit(
            db,
            action="devices.capabilities.update",
            resource=f"devices/{device.id}",
            user_id=ctx.user.user_id,
            team_id=team_id,
            detail={"changed": changed} if changed else {},
        )
        await db.commit()
        return _device_out(device)


@router.delete("/{team_id}/devices/{device_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_device(ctx: Ctx, team_id: uuid.UUID, device_id: uuid.UUID) -> None:
    """Remove a device (home-team admins)."""
    await _require_home_membership(ctx, team_id)
    async with ctx.database.session() as db:
        device = await db.get(Device, device_id)
        if device is None or device.team_id != team_id:
            raise HTTPException(status_code=404, detail="device not found")

        await record_audit(
            db,
            action="devices.delete",
            resource=f"devices/{device.id}",
            user_id=ctx.user.user_id,
            team_id=team_id,
            detail={"name": device.name},
        )
        await db.delete(device)
        await db.commit()


# -- global device list, 3-tier sharing & ownership transfer -----------------


async def _require_device_owner(ctx: Ctx, device_id: uuid.UUID) -> Device:
    async with ctx.database.session() as db:
        device = await db.get(Device, device_id)
        if device is None:
            raise HTTPException(status_code=404, detail="device not found")
        if device.user_id != ctx.user.user_id:
            raise HTTPException(status_code=403, detail="device owner required")
        return device


@me_devices_router.get("/me/devices", response_model=list[DeviceOut])
async def list_my_devices(
    ctx: Ctx, team_id: uuid.UUID | None = None
) -> list[DeviceOut]:
    """v2.1 full invoker union for the topbar device popover.

    Owned devices ∪ direct user shares ∪ org shares across EVERY team the
    caller belongs to ∪ the home devices of every non-personal org ∪ legacy
    grants — deduplicated, each with ``effective_role`` and ``display_name``.
    ``team_id`` is accepted for backward compatibility but the union always
    spans all of the caller's orgs.
    """
    _ = team_id  # the all-org union makes the hint redundant.
    async with ctx.database.session() as db:
        pairs = await list_devices_for_invoker_all_orgs(db, user_id=ctx.user.user_id)
        owned_counts: dict[str, int] = {}
        for dev, _role in pairs:
            if dev.user_id == ctx.user.user_id:
                k = dev.name.lower()
                owned_counts[k] = owned_counts.get(k, 0) + 1
        out: list[DeviceOut] = []
        for dev, role in pairs:
            is_shared = dev.user_id != ctx.user.user_id
            disp = (
                f"{dev.name}@{str(dev.id)[:6]}"
                if is_shared or owned_counts.get(dev.name.lower(), 0) > 1
                else dev.name
            )
            out.append(_device_out(dev, effective_role=role, display_name=disp))
    return out


@me_devices_router.get("/devices/{device_id}/shares", response_model=list[ResourceShareOut])
async def get_device_shares_endpoint(ctx: Ctx, device_id: uuid.UUID) -> list[ResourceShareOut]:
    await _require_device_owner(ctx, device_id)
    async with ctx.database.session() as db:
        shares = await list_device_shares(db, device_id=device_id)
        return [
            ResourceShareOut(
                id=s.id,
                resource_id=s.device_id,
                grantee_type=s.grantee_type,
                grantee_id=s.grantee_id,
                role=s.role,
                granted_by=s.granted_by,
                created_at=s.created_at,
            )
            for s in shares
        ]


@me_devices_router.post(
    "/devices/{device_id}/shares",
    response_model=ResourceShareOut,
    status_code=status.HTTP_201_CREATED,
)
async def upsert_device_share_endpoint(
    ctx: Ctx, device_id: uuid.UUID, payload: ResourceShareCreateRequest
) -> ResourceShareOut:
    await _require_device_owner(ctx, device_id)
    async with ctx.database.session() as db:
        device = await db.get(Device, device_id)
        if device is None:
            raise HTTPException(status_code=404, detail="device not found")
        grantee_id = payload.grantee_id
        if grantee_id is None:
            if payload.grantee_type != "user" or not payload.grantee_email:
                raise HTTPException(
                    status_code=422, detail="grantee_email requires grantee_type='user'"
                )
            target_user = (
                await db.execute(
                    select(User).where(User.email == payload.grantee_email.strip().lower())
                )
            ).scalar_one_or_none()
            if target_user is None:
                raise HTTPException(status_code=404, detail="target user not found")
            grantee_id = target_user.id
        share = await share_device(
            db,
            device=device,
            grantee_type=payload.grantee_type,
            grantee_id=grantee_id,
            role=payload.role,
            granted_by=ctx.user.user_id,
        )
        await db.commit()
        return ResourceShareOut(
            id=share.id,
            resource_id=share.device_id,
            grantee_type=share.grantee_type,
            grantee_id=share.grantee_id,
            role=share.role,
            granted_by=share.granted_by,
            created_at=share.created_at,
        )


@me_devices_router.delete(
    "/devices/{device_id}/shares/{share_id}", status_code=status.HTTP_204_NO_CONTENT
)
async def delete_device_share_endpoint(
    ctx: Ctx, device_id: uuid.UUID, share_id: uuid.UUID
) -> None:
    await _require_device_owner(ctx, device_id)
    async with ctx.database.session() as db:
        device = await db.get(Device, device_id)
        if device is None:
            raise HTTPException(status_code=404, detail="device not found")
        removed = await revoke_device_share(
            db, device=device, share_id=share_id, actor_id=ctx.user.user_id
        )
        await db.commit()
    if not removed:
        raise HTTPException(status_code=404, detail="share not found")


@me_devices_router.post("/devices/{device_id}/transfer", response_model=DeviceOut)
async def transfer_device_endpoint(
    ctx: Ctx, device_id: uuid.UUID, payload: TransferOwnershipRequest
) -> DeviceOut:
    await _require_device_owner(ctx, device_id)
    async with ctx.database.session() as db:
        device = await db.get(Device, device_id)
        if device is None:
            raise HTTPException(status_code=404, detail="device not found")
        new_owner_id = payload.new_owner_user_id
        if new_owner_id is None:
            target_email = (payload.new_owner_email or "").strip().lower()
            target_user = (
                await db.execute(select(User).where(User.email == target_email))
            ).scalar_one_or_none()
            if target_user is None:
                raise HTTPException(status_code=404, detail="target user not found")
            new_owner_id = target_user.id
        try:
            updated = await transfer_device_ownership(
                db,
                device=device,
                new_owner_user_id=new_owner_id,
                actor_id=ctx.user.user_id,
            )
        except LookupError:
            raise HTTPException(status_code=404, detail="target user not found") from None
        await db.commit()
        return _device_out(updated, effective_role="editor")


# -- unified file browsing (device) ------------------------------------------------------


@router.get("/{team_id}/devices/{device_id}/files", response_model=DeviceFileListOut)
async def list_device_files(
    ctx: Ctx,
    team_id: uuid.UUID,
    device_id: uuid.UUID,
    _gate: MemberGate,
    path: str = Query(default="", description="directory path; '' or missing lists the root"),
) -> DeviceFileListOut:
    """List one directory level on the device (empty path normalizes to '.' — never 500)."""
    await _require_device(ctx, team_id, device_id)
    try:
        normalized = normalize_relative_path(path)
    except PathEscapeError as exc:
        raise HTTPException(
            status_code=400, detail={"error": "path_escapes_root", "path": str(exc)}
        ) from None

    rpc = DeviceRpcService(ctx.database, ctx.bus, ctx.settings)
    result = await rpc.call(
        team_id=team_id,
        device_id=device_id,
        op="file.list",
        payload={"path": normalized},
        user_id=ctx.user.user_id,
    )
    _raise_for_rpc(result, "file.list")

    entries = [
        FileEntryOut(
            path=str(entry.get("path", "")),
            is_dir=bool(entry.get("is_dir", False)),
            size=int(entry.get("size", 0)),
            modified_at=str(entry.get("modified_at", "")),
        )
        for entry in result.result.get("entries", [])
    ]
    return DeviceFileListOut(device_id=device_id, path=normalized, entries=entries)


@router.get(
    "/{team_id}/devices/{device_id}/files/content", response_model=DeviceFileReadOut
)
async def read_device_file(
    ctx: Ctx,
    team_id: uuid.UUID,
    device_id: uuid.UUID,
    _gate: MemberGate,
    path: str = Query(default=""),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=2000, ge=0, le=10000),
) -> DeviceFileReadOut:
    """Windowed file read from the device (same pagination semantics as sandbox)."""
    await _require_device(ctx, team_id, device_id)
    try:
        normalized = normalize_relative_path(path)
    except PathEscapeError as exc:
        raise HTTPException(
            status_code=400, detail={"error": "path_escapes_root", "path": str(exc)}
        ) from None

    rpc = DeviceRpcService(ctx.database, ctx.bus, ctx.settings)
    result = await rpc.call(
        team_id=team_id,
        device_id=device_id,
        op="file.read",
        payload={"path": normalized, "offset": offset, "limit": limit},
        user_id=ctx.user.user_id,
    )
    _raise_for_rpc(result, "file.read")

    file_data = result.result.get("file_data") or {}
    return DeviceFileReadOut(
        device_id=device_id,
        path=normalized,
        content=file_data.get("content"),
        start_line=result.result.get("start_line"),
        end_line=result.result.get("end_line"),
        total_lines=result.result.get("total_lines"),
        next_offset=result.result.get("next_offset"),
        no_lines_requested=bool(result.result.get("no_lines_requested", False)),
    )


@router.post("/{team_id}/devices/{device_id}/files", response_model=FileWriteOut)
async def write_device_file(
    ctx: Ctx,
    team_id: uuid.UUID,
    device_id: uuid.UUID,
    payload: FileWriteRequest,
    _gate: MemberGate,
) -> FileWriteOut:
    """Write a file on the device (requires ``allow_file_write``; audited denial)."""
    await _require_device(ctx, team_id, device_id)
    try:
        normalized = normalize_relative_path(payload.path)
    except PathEscapeError as exc:
        raise HTTPException(
            status_code=400, detail={"error": "path_escapes_root", "path": str(exc)}
        ) from None

    rpc = DeviceRpcService(ctx.database, ctx.bus, ctx.settings)
    result = await rpc.call(
        team_id=team_id,
        device_id=device_id,
        op="file.write",
        payload={"path": normalized, "content": payload.content},
        user_id=ctx.user.user_id,
    )
    _raise_for_rpc(result, "file.write")
    return FileWriteOut(device_id=device_id, path=normalized, written=True)


@router.delete("/{team_id}/devices/{device_id}/files", status_code=status.HTTP_204_NO_CONTENT)
async def delete_device_file(
    ctx: Ctx,
    team_id: uuid.UUID,
    device_id: uuid.UUID,
    _gate: MemberGate,
    path: str = Query(default=""),
) -> None:
    """Delete a file on the device (requires ``allow_file_write``)."""
    await _require_device(ctx, team_id, device_id)
    try:
        normalized = normalize_relative_path(path)
    except PathEscapeError as exc:
        raise HTTPException(
            status_code=400, detail={"error": "path_escapes_root", "path": str(exc)}
        ) from None

    rpc = DeviceRpcService(ctx.database, ctx.bus, ctx.settings)
    result = await rpc.call(
        team_id=team_id,
        device_id=device_id,
        op="file.delete",
        payload={"path": normalized},
        user_id=ctx.user.user_id,
    )
    _raise_for_rpc(result, "file.delete")


@router.post("/{team_id}/devices/{device_id}/exec", response_model=DeviceExecOut)
async def exec_device(
    ctx: Ctx,
    team_id: uuid.UUID,
    device_id: uuid.UUID,
    payload: DeviceExecRequest,
    _gate: MemberGate,
) -> DeviceExecOut:
    """Run a shell command on the device (requires ``allow_exec``; audited denial)."""
    await _require_device(ctx, team_id, device_id)

    rpc_payload: dict[str, object] = {"command": payload.command}
    if payload.timeout is not None:
        rpc_payload["timeout"] = payload.timeout

    rpc = DeviceRpcService(ctx.database, ctx.bus, ctx.settings)
    result = await rpc.call(
        team_id=team_id,
        device_id=device_id,
        op="exec.run",
        payload=rpc_payload,
        user_id=ctx.user.user_id,
    )
    _raise_for_rpc(result, "exec.run")
    return DeviceExecOut(
        device_id=device_id,
        output=str(result.result.get("output", "")),
        exit_code=int(result.result.get("exit_code", 0)),
        truncated=bool(result.result.get("truncated", False)),
    )
