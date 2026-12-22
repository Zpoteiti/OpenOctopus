"""Device RPC v4 — Pydantic models (server-side mirror of the shared contract).

Wire contract lives in ``packages/protocol/`` (JSON Schema + TypeScript). This
module is the authoritative Python implementation used by the device gateway,
the NATS RPC bridge, the REST file-browsing API and the DeepAgents
``CompositeBackend`` device routing.

Iron laws honoured here:

- Every model is **closed** (``extra="forbid"``) — matching the schema's
  ``additionalProperties: false`` on every object, so unknown fields are
  rejected instead of silently ignored.
- The NATS request envelope carries ``caller_team_id`` / ``caller_user_id`` so
  the WS-holding replica can attribute and audit every RPC.
- ``CAPABILITY_FLAG_BY_OP`` is the single mapping from an op name to the
  ``devices`` column that gates it (``None`` = always allowed).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

DEVICE_RPC_PROTOCOL_V4: Literal["ovo-device-rpc/v4"] = "ovo-device-rpc/v4"

#: Registered Device RPC v4 operations (mirrors the JSON Schema op enum).
#: Phase 3 P3-PR3 ADDITIVE extension (frozen contract preserved — every
#: pre-existing definition is untouched): ``browser.action`` is the generic
#: co-browser op (CDP-driven), ``device.mcp_call`` invokes tools of MCP
#: servers mounted on the device (including native desktop-control tools).
DEVICE_RPC_OPS: tuple[str, ...] = (
    "ping",
    "file.list",
    "file.read",
    "file.write",
    "file.delete",
    "file.glob",
    "file.grep",
    "exec.run",
    "web.fetch",
    "browser.open",
    "browser.navigate",
    "browser.snapshot",
    "browser.action",
    "device.mcp_call",
)

#: Op -> hard capability flag that gates it (``None`` = no gate). The flag name
#: is a column on ``devices``; the server enforces it BEFORE the RPC leaves the
#: calling replica and writes an ``audit_logs`` row on denial.
CAPABILITY_FLAG_BY_OP: dict[str, str | None] = {
    "ping": None,
    "file.list": None,
    "file.read": None,
    "file.glob": None,
    "file.grep": None,
    "file.write": "allow_file_write",
    "file.delete": "allow_file_write",
    "exec.run": "allow_exec",
    "web.fetch": "allow_web_fetch",
    "browser.open": "allow_browser",
    "browser.navigate": "allow_browser",
    "browser.snapshot": "allow_browser",
    "browser.action": "allow_browser",
    "device.mcp_call": None,
}


class ClosedModel(BaseModel):
    """Base for every contract model: closed against unknown fields."""

    model_config = ConfigDict(extra="forbid")


# -- capability declaration ----------------------------------------------------


class CapabilityFlags(ClosedModel):
    """Hard capability switches, stored on the ``devices`` row."""

    allow_exec: bool = False
    allow_file_write: bool = False
    allow_web_fetch: bool = False
    allow_browser: bool = False


# -- errors ---------------------------------------------------------------------


class RpcError(ClosedModel):
    """Structured failure carried in every failed envelope."""

    code: str
    message: str


# -- WebSocket frames: device -> server -----------------------------------------


class PairRequest(ClosedModel):
    """First frame from a device: redeem a one-time 10-minute pairing code.

    QA P1-5 additive extension: ``device_id`` lets a reconnecting engine
    declare the device record it already holds. When the connection carries a
    persistent device credential (``ovo_dev_...`` token), the gateway rebinds
    that SAME record instead of minting a new one.
    """

    type: Literal["pair"] = "pair"
    pairing_code: str = Field(min_length=4, max_length=64)
    device_name: str | None = Field(default=None, max_length=128)
    platform: str | None = Field(default=None, max_length=32)
    capabilities: CapabilityFlags | None = None
    device_id: uuid.UUID | None = None


class HeartbeatFrame(ClosedModel):
    """Device keepalive; refreshes ``devices.last_seen_at`` + presence."""

    type: Literal["heartbeat"] = "heartbeat"
    at: datetime | None = None


class DeviceEventFrame(ClosedModel):
    """Asynchronous device notification (capability change, task finished...)."""

    type: Literal["event"] = "event"
    event: str
    data: dict[str, Any] | None = None


class RpcResponseFrame(ClosedModel):
    """Device answer correlated by ``request_id``."""

    type: Literal["rpc.response"] = "rpc.response"
    request_id: uuid.UUID
    ok: bool
    result: dict[str, Any] | None = None
    error: RpcError | None = None


# -- WebSocket frames: server -> device -----------------------------------------


class PairResponse(ClosedModel):
    """Successful pairing: the registered device record.

    QA P1-5 additive extension: ``device_credential`` carries the persistent
    ``ovo_dev_...`` token (shown exactly once, at first pairing) that the
    engine stores and reuses for every later reconnect.
    """

    type: Literal["paired"] = "paired"
    device_id: uuid.UUID
    team_id: uuid.UUID
    name: str
    platform: str
    capabilities: CapabilityFlags
    device_credential: str | None = None


class PairError(ClosedModel):
    """Failed pairing (unknown / expired / already-used code)."""

    type: Literal["pair_failed"] = "pair_failed"
    error: RpcError


class RpcRequestFrame(ClosedModel):
    """One RPC operation pushed to the device over its WebSocket."""

    type: Literal["rpc.request"] = "rpc.request"
    request_id: uuid.UUID
    op: str
    payload: dict[str, Any]


class PongFrame(ClosedModel):
    """Server keepalive reply."""

    type: Literal["pong"] = "pong"
    at: datetime | None = None


# -- NATS envelopes (replica <-> WS-holding replica) -----------------------------


class NatsRpcRequest(ClosedModel):
    """Published to ``ovo.device.{team_id}.{device_id}.rpc`` by any replica.

    ``caller_user_id`` is None for agent-driven calls (team context only);
    REST-originated calls carry the human caller for attribution/audit.
    """

    protocol: Literal["ovo-device-rpc/v4"] = DEVICE_RPC_PROTOCOL_V4
    request_id: uuid.UUID
    op: str
    payload: dict[str, Any]
    caller_team_id: uuid.UUID
    caller_user_id: uuid.UUID | None = None


class NatsRpcResponse(ClosedModel):
    """Answer returned through the NATS request/reply inbox."""

    protocol: Literal["ovo-device-rpc/v4"] = DEVICE_RPC_PROTOCOL_V4
    request_id: uuid.UUID
    ok: bool
    result: dict[str, Any] | None = None
    error: RpcError | None = None


class PresenceEvent(ClosedModel):
    """Ephemeral presence announcement on ``...{device_id}.presence``."""

    protocol: Literal["ovo-device-rpc/v4"] = DEVICE_RPC_PROTOCOL_V4
    state: Literal["online", "offline"]
    team_id: uuid.UUID
    device_id: uuid.UUID
    replica_id: uuid.UUID
    at: datetime
