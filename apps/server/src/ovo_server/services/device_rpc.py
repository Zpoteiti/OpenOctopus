"""Device RPC service — capability gate + audit + NATS cross-replica call.

This is the ONLY sanctioned way for any replica (REST handler, agent turn,
webhook) to call a paired device:

1. Resolve the device row; 404 when unknown or when the caller's team holds
   neither the home team nor an explicit grant (structural tenant isolation).
2. Enforce the hard capability switch for the op
   (:data:`ovo_server.protocol.device_rpc.CAPABILITY_FLAG_BY_OP`) **before**
   the RPC leaves this replica; on denial write an ``audit_logs`` row and
   return ``device_capability_disabled`` — the device is never touched.
3. Publish the v4 envelope to ``ovo.device.{team_id}.{device_id}.rpc``; the
   replica holding the device WebSocket answers through the NATS inbox. No
   WS holder -> ``device_offline``; timeout -> ``device_timeout``.

The service is stateless: any replica can call any device, and the routing
decision lives entirely in NATS.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import nats.errors

from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus, device_rpc_subject
from ovo_server.models import Device
from ovo_server.protocol.device_rpc import (
    CAPABILITY_FLAG_BY_OP,
    DEVICE_RPC_OPS,
    NatsRpcRequest,
    NatsRpcResponse,
    RpcError,
)
from ovo_server.services.audit import record_audit
from ovo_server.services.device_service import can_access_device, resolve_device_role
from ovo_server.services.file_paths import PathEscapeError, normalize_relative_path

logger = logging.getLogger(__name__)

#: Upper bound for one device RPC round-trip (device may run a command).
DEVICE_RPC_TIMEOUT_SECONDS = 30.0


class DeviceNotFoundError(Exception):
    """The device is unknown or not reachable from the caller's team."""


@dataclass(frozen=True)
class RpcCallResult:
    """Outcome of one device RPC: success payload or structured error."""

    ok: bool
    result: dict[str, Any]
    error: RpcError | None = None


def _error(code: str, message: str) -> RpcCallResult:
    return RpcCallResult(ok=False, result={}, error=RpcError(code=code, message=message))


#: Operations permitted for ``viewer`` (read-only) device shares.
_VIEWER_ALLOWED_OPS: frozenset[str] = frozenset(
    {"ping", "file.list", "file.read", "file.glob", "file.grep"}
)


def _path_within_workspace(raw_path: str, workspace_path: str) -> bool:
    try:
        root = normalize_relative_path(workspace_path)
        candidate = normalize_relative_path(raw_path)
    except PathEscapeError:
        return False
    if root == ".":
        return True
    return candidate == root or candidate.startswith(f"{root}/")


#: Native device MCP tool name -> capability column on ``devices``.
_MCP_NATIVE_CAPABILITY_BY_TOOL: dict[str, str] = {
    "device_exec": "allow_exec",
    "device_file_write": "allow_file_write",
    "device_file_delete": "allow_file_write",
    "device_web_fetch": "allow_web_fetch",
    "device_browser_action": "allow_browser",
    "desktop_screen_capture": "allow_screen",
    "desktop_input_elements": "allow_screen",
    "desktop_input_click": "allow_input",
    "desktop_input_scroll": "allow_input",
    "desktop_input_type": "allow_input",
    "desktop_input_hotkey": "allow_input",
    "desktop_fast_action": "allow_input",
}


class DeviceRpcService:
    """Stateless device RPC facade shared by REST, agents and webhooks."""

    def __init__(self, database: Database, bus: NatsBus, settings: Settings) -> None:
        self._database = database
        self._bus = bus
        self._settings = settings

    async def call(
        self,
        *,
        team_id: uuid.UUID,
        device_id: uuid.UUID,
        op: str,
        payload: dict[str, Any],
        user_id: uuid.UUID | None = None,
        timeout: float = DEVICE_RPC_TIMEOUT_SECONDS,
    ) -> RpcCallResult:
        """Run one device operation; never raises for device-side failures.

        ``user_id`` is the human caller when known (REST handlers); agent-driven
        calls pass ``None`` and the audit trail records the team context only.
        """
        if op not in DEVICE_RPC_OPS:
            return _error("unknown_op", f"op '{op}' is not a registered Device RPC v4 operation")

        # -- 1) resolve + tenant/3-tier ACL gate + 2) capability gate (audited) -
        async with self._database.session() as session:
            device = await session.get(Device, device_id)
            if device is None:
                raise DeviceNotFoundError(str(device_id))
            effective_role: str | None = None
            if user_id is not None:
                effective_role = await resolve_device_role(
                    session, device, user_id=user_id, active_team_id=team_id
                )
                if effective_role is None:
                    raise DeviceNotFoundError(str(device_id))
            elif not await can_access_device(session, device, team_id):
                raise DeviceNotFoundError(str(device_id))
            # Routing tenant is the device's HOME team (the WS gateway
            # subscribes there); a grant/share only widens WHO may call it.
            home_team_id = device.team_id

            if effective_role == "viewer":
                if op not in _VIEWER_ALLOWED_OPS:
                    await record_audit(
                        session,
                        action="devices.role.denied",
                        resource=f"devices/{device.id}",
                        user_id=user_id,
                        team_id=team_id,
                        detail={"op": op, "role": "viewer", "device_name": device.name},
                    )
                    await session.commit()
                    return _error(
                        "device_permission_denied",
                        f"viewer role cannot execute '{op}' on device '{device.name}'",
                    )
                if device.workspace_path and op in (
                    "file.list",
                    "file.read",
                    "file.glob",
                    "file.grep",
                ):
                    req_path = str(payload.get("path") or "")
                    if not _path_within_workspace(req_path, device.workspace_path):
                        await record_audit(
                            session,
                            action="devices.role.denied",
                            resource=f"devices/{device.id}",
                            user_id=user_id,
                            team_id=team_id,
                            detail={
                                "op": op,
                                "role": "viewer",
                                "workspace_path": device.workspace_path,
                                "path": req_path,
                            },
                        )
                        await session.commit()
                        return _error(
                            "device_permission_denied",
                            f"viewer role is restricted to workspace_path "
                            f"'{device.workspace_path}'",
                        )

            flag = CAPABILITY_FLAG_BY_OP.get(op)
            mcp_tool: str | None = None
            non_native_mcp_call = False
            if op == "device.mcp_call":
                mcp_tool = str(payload.get("tool") or "")
                native_flag = _MCP_NATIVE_CAPABILITY_BY_TOOL.get(mcp_tool)
                if native_flag is not None:
                    flag = native_flag
                else:
                    # Unknown/non-native MCP tools never bypass capability
                    # gating: they require the device's broad allow_exec switch.
                    flag = "allow_exec"
                    non_native_mcp_call = True
            if flag is not None and not bool(getattr(device, flag)):
                denial_detail: dict[str, Any] = {
                    "op": op,
                    "capability": flag,
                    "device_name": device.name,
                }
                if mcp_tool is not None:
                    denial_detail["tool"] = mcp_tool
                await record_audit(
                    session,
                    action="devices.capability.denied",
                    resource=f"devices/{device.id}",
                    user_id=user_id,
                    team_id=team_id,
                    detail=denial_detail,
                )
                await session.commit()
                logger.info(
                    "device capability denied: device=%s op=%s capability=%s",
                    device.id,
                    op,
                    flag,
                )
                return _error(
                    "device_capability_disabled",
                    f"capability '{flag}' is disabled on device '{device.name}'",
                )
            if non_native_mcp_call and mcp_tool is not None:
                # Structured audit metadata for every non-native device MCP call.
                logger.info(
                    "device.mcp_call non-native tool allowed: tool=%s device_id=%s team_id=%s",
                    mcp_tool,
                    device.id,
                    team_id,
                    extra={
                        "tool": mcp_tool,
                        "device_id": str(device.id),
                        "team_id": str(team_id),
                    },
                )
                await record_audit(
                    session,
                    action="devices.mcp_call",
                    resource=f"devices/{device.id}",
                    user_id=user_id,
                    team_id=team_id,
                    detail={
                        "tool": mcp_tool,
                        "device_id": str(device.id),
                        "team_id": str(team_id),
                    },
                )
                await session.commit()

        # -- 3) NATS request/reply to whichever replica holds the WebSocket ----
        envelope = NatsRpcRequest(
            request_id=uuid.uuid4(),
            op=op,
            payload=payload,
            caller_team_id=team_id,
            caller_user_id=user_id,
        )
        subject = device_rpc_subject(str(home_team_id), str(device_id))
        try:
            raw = await self._bus.request_rpc(
                subject, envelope.model_dump(mode="json"), timeout=timeout
            )
        except nats.errors.NoRespondersError:
            return _error("device_offline", f"no replica currently holds device '{device_id}'")
        except nats.errors.TimeoutError:
            return _error("device_timeout", f"device '{device_id}' did not answer in {timeout}s")
        except nats.errors.Error as exc:  # noqa: BLE001 — connection-level failure
            logger.warning("device RPC transport error: %s", exc)
            return _error("device_unreachable", str(exc))

        try:
            response = NatsRpcResponse.model_validate(raw)
        except Exception:  # noqa: BLE001 — malformed responder frame
            return _error("bad_response", f"device returned an unparseable envelope: {raw!r}")

        if response.ok:
            return RpcCallResult(ok=True, result=response.result or {})
        error = response.error or RpcError(code="device_error", message="device reported failure")
        return RpcCallResult(ok=False, result={}, error=error)

    async def load_device(self, device_id: uuid.UUID, team_id: uuid.UUID) -> Device | None:
        """Load a device reachable from ``team_id`` (home or grant); None otherwise."""
        async with self._database.session() as session:
            device = await session.get(Device, device_id)
            if device is None:
                return None
            if await can_access_device(session, device, team_id):
                return device
            return None

    async def touch_last_seen(self, device_id: uuid.UUID) -> None:
        """Refresh ``last_seen_at`` (device gateways call this on heartbeats)."""
        async with self._database.session() as session:
            device = await session.get(Device, device_id)
            if device is None:
                return
            device.last_seen_at = datetime.now(UTC)
            await session.commit()

    async def list_devices_for_team(self, team_id: uuid.UUID) -> list[uuid.UUID]:
        """Convenience: accessible device ids for a team (agent wiring)."""
        from ovo_server.services.device_service import list_accessible_devices

        async with self._database.session() as session:
            devices = await list_accessible_devices(session, team_id)
            return [device.id for device in devices]
