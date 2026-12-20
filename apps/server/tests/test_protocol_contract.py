"""Device RPC v4 contract tests — JSON Schema / Pydantic / TypeScript sync.

The three representations must stay in lockstep:

1. The JSON Schema is **fully inlined**: a recursive walk asserts zero
   ``$defs`` and zero ``$ref`` anywhere (the same discipline the Dream tool
   schema enforces in P2-PR2, applied to every shared contract in this
   package), and every object schema is closed
   (``additionalProperties: false``).
2. The Pydantic mirror rejects unknown fields (``extra="forbid"``) exactly
   like the schema, and its field names match the schema properties.
3. The TypeScript mirror declares every message type.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from ovo_server.protocol import device_rpc as contract

PROTOCOL_DIR = Path(__file__).resolve().parents[3] / "packages" / "protocol"
SCHEMA_PATH = PROTOCOL_DIR / "schema" / "device_rpc_v4.schema.json"
TS_PATH = PROTOCOL_DIR / "types.ts"


def _load_schema() -> dict[str, Any]:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def _walk(node: Any) -> Any:
    """Yield every nested dict node of a JSON document."""
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item)


def test_schema_has_no_defs_and_no_ref_anywhere() -> None:
    """Recursive assertion: zero ``$defs`` / ``$ref`` in the whole schema."""
    schema = _load_schema()
    nodes = list(_walk(schema))
    for node in nodes:
        assert "$defs" not in node, "schema must be fully inlined (no $defs)"
        assert "$ref" not in node, "schema must be fully inlined (no $ref)"


def test_every_object_schema_is_closed() -> None:
    """Every ``type: object`` node declares ``additionalProperties: false``.

    Documented free-form leaves (``x-freeform: true`` — per-op ``result`` and
    device ``event`` payloads) are the only permitted exception; every
    envelope, frame and per-op payload branch around them is closed.
    """
    schema = _load_schema()
    object_nodes = [
        node for node in _walk(schema) if node.get("type") == "object"
    ]
    assert object_nodes, "schema should contain object schemas"
    closed = 0
    for node in object_nodes:
        if node.get("x-freeform") is True:
            continue
        assert node.get("additionalProperties") is False, (
            f"open object schema near title={node.get('title')!r}"
        )
        closed += 1
    assert closed >= 20, "the vast majority of objects must be closed"


def test_payload_anyof_covers_every_op() -> None:
    """The free-form ``payload`` is an inlined anyOf: one closed branch per op."""
    schema = _load_schema()
    frame = next(
        node for node in _walk(schema) if node.get("title") == "rpc_request_frame"
    )
    payload = frame["properties"]["payload"]
    branches = payload["anyOf"]
    op_enum = frame["properties"]["op"]["enum"]
    assert len(branches) == len(op_enum), "one payload branch per registered op"
    for branch in branches:
        assert branch["type"] == "object"
        assert branch["additionalProperties"] is False


def test_schema_titles_match_pydantic_models() -> None:
    """Each schema title maps to a Pydantic model with the same field names."""
    schema = _load_schema()
    by_title = {
        str(node.get("title")): node
        for node in _walk(schema)
        if node.get("type") == "object" and node.get("title")
    }

    model_map: dict[str, type[contract.ClosedModel]] = {
        "pair_request": contract.PairRequest,
        "pair_response": contract.PairResponse,
        "pair_error": contract.PairError,
        "heartbeat": contract.HeartbeatFrame,
        "rpc_request_frame": contract.RpcRequestFrame,
        "rpc_response_frame": contract.RpcResponseFrame,
        "device_event": contract.DeviceEventFrame,
        "pong": contract.PongFrame,
        "nats_rpc_request": contract.NatsRpcRequest,
        "nats_rpc_response": contract.NatsRpcResponse,
        "presence_event": contract.PresenceEvent,
    }

    assert set(by_title) == set(model_map), (
        f"schema titles {sorted(by_title)} != pydantic map {sorted(model_map)}"
    )

    for title, model in model_map.items():
        schema_fields = set(by_title[title].get("properties", {}).keys())
        model_fields = set(model.model_fields.keys())
        assert schema_fields == model_fields, (
            f"{title}: schema fields {sorted(schema_fields)} != "
            f"pydantic fields {sorted(model_fields)}"
        )


def test_pydantic_models_reject_unknown_fields() -> None:
    """``extra="forbid"`` mirrors ``additionalProperties: false``."""
    with pytest.raises(ValidationError):
        contract.RpcError(code="x", message="y", unexpected="z")  # type: ignore[call-arg]

    with pytest.raises(ValidationError):
        contract.NatsRpcRequest(
            request_id=uuid.uuid4(),
            op="ping",
            payload={},
            caller_team_id=uuid.uuid4(),
            caller_user_id=uuid.uuid4(),
            extra_field=True,  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError):
        contract.PairRequest(pairing_code="ABCD1234", bogus=1)  # type: ignore[call-arg]


def test_round_trip_envelopes_validate() -> None:
    """A full request/response pair validates through the Pydantic mirror."""
    request = contract.NatsRpcRequest(
        request_id=uuid.uuid4(),
        op="file.list",
        payload={"path": "."},
        caller_team_id=uuid.uuid4(),
        caller_user_id=uuid.uuid4(),
    )
    dumped = json.loads(request.model_dump_json())
    assert dumped["protocol"] == contract.DEVICE_RPC_PROTOCOL_V4
    reparsed = contract.NatsRpcRequest.model_validate(dumped)
    assert reparsed.op == "file.list"

    response = contract.NatsRpcResponse(
        request_id=request.request_id,
        ok=True,
        result={"entries": []},
    )
    reparsed_response = contract.NatsRpcResponse.model_validate_json(
        response.model_dump_json()
    )
    assert reparsed_response.ok is True


def test_capability_flag_mapping_is_total() -> None:
    """Every registered op maps to a valid capability flag (or None)."""
    valid_flags = {"allow_exec", "allow_file_write", "allow_web_fetch", "allow_browser"}
    assert set(contract.CAPABILITY_FLAG_BY_OP.keys()) == set(contract.DEVICE_RPC_OPS)
    for op, flag in contract.CAPABILITY_FLAG_BY_OP.items():
        assert flag is None or flag in valid_flags, op
    # Hard gates must exist for the dangerous ops.
    assert contract.CAPABILITY_FLAG_BY_OP["exec.run"] == "allow_exec"
    assert contract.CAPABILITY_FLAG_BY_OP["file.write"] == "allow_file_write"
    assert contract.CAPABILITY_FLAG_BY_OP["file.delete"] == "allow_file_write"
    assert contract.CAPABILITY_FLAG_BY_OP["web.fetch"] == "allow_web_fetch"
    assert contract.CAPABILITY_FLAG_BY_OP["browser.open"] == "allow_browser"


def test_typescript_mirror_declares_every_type() -> None:
    """The TS contract exposes an interface/type for every message shape."""
    ts_source = TS_PATH.read_text(encoding="utf-8")
    required = [
        "PairRequest",
        "PairResponse",
        "PairError",
        "HeartbeatFrame",
        "RpcRequestFrame",
        "RpcResponseFrame",
        "DeviceEventFrame",
        "PongFrame",
        "NatsRpcRequest",
        "NatsRpcResponse",
        "PresenceEvent",
        "DeviceCapabilities",
        "DeviceRpcOp",
        "RpcError",
        'export const DEVICE_RPC_PROTOCOL_V4 = "ovo-device-rpc/v4"',
    ]
    for name in required:
        assert name in ts_source, f"types.ts is missing {name!r}"
