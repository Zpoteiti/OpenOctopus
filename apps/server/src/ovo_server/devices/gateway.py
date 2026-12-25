"""Stateless WSS device gateway + NATS cross-node RPC bridge (Phase 2 core).

Topology (blueprint §2.1) — a device on replica A is callable from replica B:

    Device WebSocket  ──▶  replica A  (holds the socket; subscribes to the RPC subject)
    API / agent turn  ──▶  publishes ``ovo.device.{team}.{device}.rpc``  (any replica)
                            ──▶ NATS routes it to replica A ──▶ WS ──▶ device
    Device answer     ──▶  ``msg.respond(inbox)`` ──▶ the calling replica

Iron laws honoured here:

- **Zero in-process routing state**: the only per-process state is the live
  WebSocket connection itself (infrastructure, like a DB pool). Routing
  knowledge lives in NATS, so replicas die, scale or restart freely — the
  device reconnects to whichever replica is alive and that replica takes over
  the NATS subscription.
- **One-time pairing**: the first frame must redeem a 10-minute, single-use
  pairing code (hash-only storage, see ``services/device_service``).
- **Hard capability gates** are enforced by the *caller* (``DeviceRpcService``)
  before the RPC leaves its replica; this gateway only transports.
- Every outcome is durable or ephemeral-by-contract: pairing writes
  ``devices`` + ``audit_logs``; presence is announced on the ephemeral
  ``...presence`` subject; ``devices.last_seen_at`` is refreshed on heartbeats.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from nats.aio.msg import Msg

from ovo_server.api.deps import resolve_identity
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus, device_presence_subject, device_rpc_subject
from ovo_server.models import Device
from ovo_server.protocol.device_rpc import (
    DEVICE_RPC_PROTOCOL_V4,
    CapabilityFlags,
    NatsRpcRequest,
    PairError,
    PairRequest,
    PairResponse,
    PongFrame,
    PresenceEvent,
    RpcError,
    RpcRequestFrame,
    RpcResponseFrame,
)
from ovo_server.services.audit import record_audit
from ovo_server.services.device_service import (
    PairingCodeError,
    is_device_online,
    issue_device_credential,
    redeem_pairing_code,
    resolve_device_credential,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["devices-ws"])

#: Process identity (infrastructure, not session state): published in presence.
_REPLICA_ID = uuid.uuid4()

_PAIR_TIMEOUT_SECONDS = 30.0
_RPC_RESPONSE_TIMEOUT_SECONDS = 30.0


def _extract_token(websocket: WebSocket) -> str | None:
    """Accept ``?token=<jwt|pat>`` or an ``Authorization: Bearer`` header."""
    token = websocket.query_params.get("token")
    if token and token.strip():
        return token.strip()
    header = websocket.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        candidate = header[7:].strip()
        if candidate:
            return candidate
    return None


async def _publish_presence(
    bus: NatsBus, state: Literal["online", "offline"], team_id: uuid.UUID, device_id: uuid.UUID
) -> None:
    event = PresenceEvent(
        state=state,
        team_id=team_id,
        device_id=device_id,
        replica_id=_REPLICA_ID,
        at=datetime.now(UTC),
    )
    await bus.publish_event(
        device_presence_subject(str(team_id), str(device_id)),
        event.model_dump(mode="json"),
    )


async def _safe_respond(msg: Msg, payload: dict[str, Any]) -> None:
    try:
        await msg.respond(json.dumps(payload).encode("utf-8"))
    except Exception as exc:  # noqa: BLE001 — inbox gone: nothing to answer
        logger.debug("device RPC respond failed: %s", exc)


@router.get("/devices/me")
async def device_me(request: Request) -> dict[str, Any]:
    """Device identity probe (QA P1-5).

    ``Authorization: Bearer ovo_dev_...`` -> the caller's own device record +
    live online state. Lets ``ovo-agent status`` work with pure code-only
    pairing (no user JWT/PAT required).
    """
    app_state = request.app.state
    settings: Settings = app_state.settings
    database: Database = app_state.database

    header = request.headers.get("authorization", "")
    token = header[7:].strip() if header.lower().startswith("bearer ") else ""
    if not token or not token.startswith(settings.device_credential_prefix):
        raise HTTPException(
            status_code=401,
            detail={
                "error": "device_credential_required",
                "message": "pass the ovo_dev_... credential",
            },
        )

    async with database.session() as db:
        device = await resolve_device_credential(db, settings, token)
        await db.commit()

    if device is None:
        raise HTTPException(status_code=401, detail={"error": "invalid_device_credential"})

    last_seen = device.last_seen_at
    return {
        "device_id": str(device.id),
        "team_id": str(device.team_id),
        "name": device.name,
        "platform": device.platform,
        "online": is_device_online(device),
        "last_seen_at": last_seen.isoformat() if last_seen is not None else None,
    }


@router.websocket("/devices/ws")
async def device_gateway(websocket: WebSocket) -> None:
    """Device WebSocket endpoint: pair, then bridge NATS RPC <-> WebSocket.

    FastAPI does not inject ``Request`` into WebSocket routes, so the app
    handles are read from the ASGI scope (Starlette mounts ``scope["app"]``).

    Authentication (QA P1-5 rework):
    - ``?token=<ovo_dev_...>`` persistent device credential -> rebinds the
      SAME ``(device_id, team_id)`` record (no drift, no duplicates);
    - ``?token=<jwt|pat>`` interactive user token -> classic pairing;
    - NO token at all -> pure one-time pairing-code redemption (the documented
      code-only flow); the code's team + creator own the new device.
    """
    app = websocket.scope["app"]
    settings: Settings = app.state.settings
    database: Database = app.state.database
    bus: NatsBus = app.state.bus

    # -- authenticate (device credential OR JWT/PAT OR nothing) ----------------
    token = _extract_token(websocket)
    bound_device: Device | None = None
    if token is not None and token.startswith(settings.device_credential_prefix):
        # Persistent device credential -> must resolve to its bound device.
        async with database.session() as db:
            bound_device = await resolve_device_credential(db, settings, token)
            await db.commit()
        if bound_device is None:
            await websocket.close(code=4401, reason="invalid device credential")
            return
    elif token is not None:
        # Interactive user token (JWT or PAT) -> classic authenticated pairing.
        async with database.session() as db:
            identity = await resolve_identity(db, settings, token)
            await db.commit()
        if identity is None:
            await websocket.close(code=4401, reason="invalid token")
            return
    # No token at all -> pure one-time pairing-code redemption (QA P1-5).

    await websocket.accept()

    # -- first frame must be a one-time pairing request -------------------------
    try:
        first_frame: object = await asyncio.wait_for(
            websocket.receive_json(), timeout=_PAIR_TIMEOUT_SECONDS
        )
    except TimeoutError:
        await websocket.close(code=4408, reason="pair timeout")
        return
    except Exception:  # noqa: BLE001 — malformed first frame / immediate close
        await websocket.close(code=4400, reason="bad pair frame")
        return

    try:
        pair_request = PairRequest.model_validate(first_frame)
    except Exception:  # noqa: BLE001 — schema violation
        await websocket.send_json(
            PairError(
                error=RpcError(
                    code="bad_pair_frame",
                    message="first frame must validate against the v4 pair_request schema",
                )
            ).model_dump(mode="json")
        )
        await websocket.close(code=4400, reason="bad pair frame")
        return

    declared = pair_request.capabilities or CapabilityFlags()

    if bound_device is not None:
        # -- persistent credential: resume the SAME device record -------------
        async with database.session() as db:
            device = await db.get(Device, bound_device.id)
            if device is None:
                # Credential outlived its device row (deleted): ask to re-pair.
                await websocket.send_json(
                    PairError(
                        error=RpcError(
                            code="device_not_found",
                            message=(
                                "credential references a deleted device — re-pair with a fresh code"
                            ),
                        )
                    ).model_dump(mode="json")
                )
                await websocket.close(code=4404, reason="device not found")
                return

            if pair_request.device_id is not None and pair_request.device_id != device.id:
                await websocket.send_json(
                    PairError(
                        error=RpcError(
                            code="device_id_mismatch",
                            message="pair frame device_id does not match the credential binding",
                        )
                    ).model_dump(mode="json")
                )
                await websocket.close(code=4403, reason="device id mismatch")
                return

            from ovo_server.agent.multidevice import is_reserved_cloud_target

            if pair_request.device_name and is_reserved_cloud_target(pair_request.device_name):
                await websocket.send_json(
                    PairError(
                        error=RpcError(
                            code="reserved_device_name",
                            message=(
                                f"device name '{pair_request.device_name.strip()}' "
                                "is reserved for the cloud server"
                            ),
                        )
                    ).model_dump(mode="json")
                )
                await websocket.close(code=4400, reason="reserved device name")
                return
            device.name = (pair_request.device_name or device.name)[:128]
            device.platform = (pair_request.platform or device.platform)[:32]
            # Never let a reconnecting device re-enable admin-disabled flags.
            device.allow_exec = bool(device.allow_exec and declared.allow_exec)
            device.allow_file_write = bool(device.allow_file_write and declared.allow_file_write)
            device.allow_web_fetch = bool(device.allow_web_fetch and declared.allow_web_fetch)
            device.allow_browser = bool(device.allow_browser and declared.allow_browser)
            my_last_seen = datetime.now(UTC)
            device.last_seen_at = my_last_seen
            await record_audit(
                db,
                action="devices.repair",
                resource=f"devices/{device.id}",
                user_id=device.user_id,
                team_id=device.team_id,
                detail={
                    "name": device.name,
                    "platform": device.platform,
                    "via": "device_credential",
                },
            )
            await db.commit()

        device_id = device.id
        team_id = device.team_id
        paired_response = PairResponse(
            device_id=device_id,
            team_id=team_id,
            name=device.name,
            platform=device.platform,
            capabilities=CapabilityFlags(
                allow_exec=device.allow_exec,
                allow_file_write=device.allow_file_write,
                allow_web_fetch=device.allow_web_fetch,
                allow_browser=device.allow_browser,
            ),
            device_credential=None,  # already held by the engine — never re-minted
        )
    else:
        # -- one-time code redemption (user token OR pure code-only pairing) --
        from ovo_server.agent.multidevice import is_reserved_cloud_target

        if pair_request.device_name and is_reserved_cloud_target(pair_request.device_name):
            await websocket.send_json(
                PairError(
                    error=RpcError(
                        code="reserved_device_name",
                        message=(
                            f"device name '{pair_request.device_name.strip()}' "
                            "is reserved for the cloud server"
                        ),
                    )
                ).model_dump(mode="json")
            )
            await websocket.close(code=4400, reason="reserved device name")
            return
        async with database.session() as db:
            try:
                pairing = await redeem_pairing_code(db, pair_request.pairing_code)
            except PairingCodeError as exc:
                await db.commit()
                await websocket.send_json(
                    PairError(
                        error=RpcError(code="invalid_pairing_code", message=exc.reason)
                    ).model_dump(mode="json")
                )
                await websocket.close(code=4403, reason="invalid pairing code")
                return

            my_last_seen = datetime.now(UTC)
            device = Device(
                team_id=pairing.team_id,
                user_id=pairing.created_by,
                name=(pair_request.device_name or f"device-{uuid.uuid4().hex[:6]}")[:128],
                platform=(pair_request.platform or "unknown")[:32],
                allow_exec=declared.allow_exec,
                allow_file_write=declared.allow_file_write,
                allow_web_fetch=declared.allow_web_fetch,
                allow_browser=declared.allow_browser,
                last_seen_at=my_last_seen,
            )
            db.add(device)
            await db.flush()
            await record_audit(
                db,
                action="devices.pair",
                resource=f"devices/{device.id}",
                user_id=pairing.created_by,
                team_id=pairing.team_id,
                detail={"name": device.name, "platform": device.platform},
            )
            # QA P1-5: mint the persistent credential bound to (device, team);
            # the plaintext is returned exactly once, in the paired frame.
            credential_plaintext, _credential_row = await issue_device_credential(
                db, settings, device=device
            )
            await db.commit()

        device_id = device.id
        team_id = device.team_id
        paired_response = PairResponse(
            device_id=device_id,
            team_id=team_id,
            name=device.name,
            platform=device.platform,
            capabilities=CapabilityFlags(
                allow_exec=device.allow_exec,
                allow_file_write=device.allow_file_write,
                allow_web_fetch=device.allow_web_fetch,
                allow_browser=device.allow_browser,
            ),
            device_credential=credential_plaintext or None,
        )

    await websocket.send_json(paired_response.model_dump(mode="json"))
    await _publish_presence(bus, "online", team_id, device_id)
    logger.info("device paired: device=%s team=%s replica=%s", device_id, team_id, _REPLICA_ID)

    # -- NATS RPC bridge: THIS replica now serves the device -------------------
    pending: dict[uuid.UUID, asyncio.Future[dict[str, Any]]] = {}
    subject = device_rpc_subject(str(team_id), str(device_id))

    async def _on_rpc(msg: Msg) -> None:
        """One NATS RPC arrives: forward it to the device, answer the inbox."""
        try:
            envelope = NatsRpcRequest.model_validate(json.loads(msg.data.decode("utf-8")))
        except Exception:  # noqa: BLE001 — unparseable envelope
            await _safe_respond(
                msg,
                {
                    "protocol": DEVICE_RPC_PROTOCOL_V4,
                    "request_id": None,
                    "ok": False,
                    "error": {"code": "bad_request", "message": "unparseable RPC envelope"},
                },
            )
            return

        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        pending[envelope.request_id] = future
        try:
            await websocket.send_json(
                RpcRequestFrame(
                    request_id=envelope.request_id,
                    op=envelope.op,
                    payload=envelope.payload,
                ).model_dump(mode="json")
            )
            response = await asyncio.wait_for(future, timeout=_RPC_RESPONSE_TIMEOUT_SECONDS)
            await msg.respond(json.dumps(response).encode("utf-8"))
        except TimeoutError:
            await _safe_respond(
                msg,
                {
                    "protocol": DEVICE_RPC_PROTOCOL_V4,
                    "request_id": str(envelope.request_id),
                    "ok": False,
                    "error": {
                        "code": "device_timeout",
                        "message": "device did not answer within the RPC window",
                    },
                },
            )
        except Exception:  # noqa: BLE001 — websocket died mid-flight
            await _safe_respond(
                msg,
                {
                    "protocol": DEVICE_RPC_PROTOCOL_V4,
                    "request_id": str(envelope.request_id),
                    "ok": False,
                    "error": {"code": "device_offline", "message": "device websocket closed"},
                },
            )
        finally:
            pending.pop(envelope.request_id, None)

    subscription = await bus.subscribe(subject, _on_rpc)
    try:
        while True:
            try:
                frame = await websocket.receive_json()
            except WebSocketDisconnect:
                raise
            except Exception:  # noqa: BLE001 — malformed frame: ignore, stay up
                continue

            kind = frame.get("type") if isinstance(frame, dict) else None

            if kind == "heartbeat":
                my_last_seen = datetime.now(UTC)
                async with database.session() as db:
                    device_row = await db.get(Device, device_id)
                    if device_row is not None:
                        device_row.last_seen_at = my_last_seen
                        await db.commit()
                await _publish_presence(bus, "online", team_id, device_id)

            elif kind == "rpc.response":
                try:
                    response_frame = RpcResponseFrame.model_validate(frame)
                except Exception:  # noqa: BLE001 — malformed response frame
                    continue
                future = pending.get(response_frame.request_id)
                if future is not None and not future.done():
                    future.set_result(
                        {
                            "protocol": DEVICE_RPC_PROTOCOL_V4,
                            "request_id": str(response_frame.request_id),
                            "ok": response_frame.ok,
                            "result": response_frame.result,
                            "error": response_frame.error.model_dump()
                            if response_frame.error is not None
                            else None,
                        }
                    )

            elif kind == "ping":
                await websocket.send_json(PongFrame(at=datetime.now(UTC)).model_dump(mode="json"))

            elif kind == "event":
                logger.info(
                    "device event: device=%s event=%s", device_id, frame.get("event")
                )
    except WebSocketDisconnect:
        logger.info("device disconnected: device=%s replica=%s", device_id, _REPLICA_ID)
    except Exception as exc:  # noqa: BLE001 — unexpected gateway failure
        logger.debug("device gateway error: %s", exc)
    finally:
        await subscription.unsubscribe()
        for request_id, future in pending.items():
            if not future.done():
                future.set_result(
                    {
                        "protocol": DEVICE_RPC_PROTOCOL_V4,
                        "request_id": str(request_id),
                        "ok": False,
                        "error": {"code": "device_offline", "message": "device websocket closed"},
                    }
                )
        # Phase 3 P3-PR0: mark the device OFFLINE durably — ONLY if no newer
        # WebSocket connection has already stamped a fresher ``last_seen_at``.
        from sqlalchemy import update as sa_update

        async with database.session() as db:
            await db.execute(
                sa_update(Device)
                .where(Device.id == device_id, Device.last_seen_at <= my_last_seen)
                .values(last_seen_at=None)
            )
            await db.commit()
        try:
            await _publish_presence(bus, "offline", team_id, device_id)
        except Exception as exc:  # noqa: BLE001 — best-effort presence
            logger.debug("presence offline publish failed: %s", exc)
