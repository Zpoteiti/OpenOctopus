"""Device RPC v4 shared contract (Pydantic mirror).

Mirrors ``packages/protocol/schema/device_rpc_v4.schema.json`` field-for-field
(and ``packages/protocol/types.ts`` for TypeScript consumers). Every model is
closed (``extra="forbid"``), matching the schema's
``additionalProperties: false`` on every object. ``tests/test_protocol_contract.py``
asserts the three representations stay in sync and that the JSON Schema is
fully inlined (zero ``$defs`` / ``$ref``).
"""

from ovo_server.protocol.device_rpc import (
    CAPABILITY_FLAG_BY_OP,
    DEVICE_RPC_PROTOCOL_V4,
    CapabilityFlags,
    DeviceEventFrame,
    HeartbeatFrame,
    NatsRpcRequest,
    NatsRpcResponse,
    PairError,
    PairRequest,
    PairResponse,
    PongFrame,
    PresenceEvent,
    RpcError,
    RpcRequestFrame,
    RpcResponseFrame,
)

__all__ = [
    "DEVICE_RPC_PROTOCOL_V4",
    "CAPABILITY_FLAG_BY_OP",
    "CapabilityFlags",
    "DeviceEventFrame",
    "HeartbeatFrame",
    "NatsRpcRequest",
    "NatsRpcResponse",
    "PairError",
    "PairRequest",
    "PairResponse",
    "PongFrame",
    "PresenceEvent",
    "RpcError",
    "RpcRequestFrame",
    "RpcResponseFrame",
]
