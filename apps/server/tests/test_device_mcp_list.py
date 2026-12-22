"""M4.2: cloud-side `device_mcp_list` routing for local device mcp.json servers.

Proves:
- `device_mcp_list` is a harness-owned, read-only introspection tool (NOT in
  SENSITIVE_TOOL_NAMES, unlike `device_mcp_call`).
- A team with a paired online device but NO explicit ``tier="device"``
  McpServer row still auto-mounts the routable device tool family.
- `device_mcp_list` routes over the v4 ``device.mcp_call`` op with tool name
  ``device_mcp_list`` and passes query/server/refresh args; `target_device`
  is stripped before reaching the device.
"""

from __future__ import annotations

import json
import tempfile
import uuid
from pathlib import Path
from typing import Any

import httpx

from ovo_server.agent.device_routing import HARNESS_DEVICE_TOOL_NAMES
from ovo_server.agent.mcp_tools import build_mcp_toolset
from ovo_server.agent.runtime import SENSITIVE_TOOL_NAMES, build_interrupt_on
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus
from tests.conftest import auth_header, register_user
from tests.device_sim import SimulatedDevice


def test_device_mcp_list_is_read_only_introspection() -> None:
    assert "device_mcp_list" in HARNESS_DEVICE_TOOL_NAMES
    assert "device_mcp_call" in HARNESS_DEVICE_TOOL_NAMES
    assert "device_mcp_call" in SENSITIVE_TOOL_NAMES
    assert "device_mcp_list" not in SENSITIVE_TOOL_NAMES
    assert "device_mcp_list" not in build_interrupt_on("read_only")
    assert "device_mcp_list" not in build_interrupt_on("request_review")


async def test_device_mcp_list_auto_mounts_and_routes_over_device_mcp_call(
    database: Database,
    bus: NatsBus,
    settings: Settings,
    api_client: httpx.AsyncClient,
    api_base_url: str,
) -> None:
    token, _ = await register_user(api_client, display_name="Device MCP List")
    team_response = await api_client.get(
        "/api/v2/teams/me/space", headers=auth_header(token)
    )
    assert team_response.status_code == 200, team_response.text
    team_id = uuid.UUID(str(team_response.json()["id"]))

    code_response = await api_client.post(
        f"/api/v2/teams/{str(team_id)}/devices/pairing-codes", headers=auth_header(token)
    )
    assert code_response.status_code == 201, code_response.text
    root = Path(tempfile.mkdtemp(prefix="ovo-mcp-list-"))
    device = SimulatedDevice(api_base_url, root, token)
    from ovo_server.protocol.device_rpc import CapabilityFlags

    paired = await device.connect_and_pair(
        str(code_response.json()["code"]),
        device_name="local-mcp-box",
        platform="linux",
        capabilities=CapabilityFlags(allow_exec=True),
    )
    try:
        # Deliberately NO tier="device" McpServer DB row: auto-mount must kick in
        # just because the paired device is online.
        toolset = await build_mcp_toolset(
            database, bus, settings, team_id=team_id, speaker_user_id=None
        )
        by_name = {tool.name: tool for tool in toolset.tools}
        assert "device_mcp_list" in by_name
        assert "device_mcp_call" in by_name
        assert toolset.index["device_mcp_list"] == "device"

        raw = await by_name["device_mcp_list"].ainvoke(
            {
                "query": "echo",
                "server": "local",
                "refresh": True,
                "target_device": "local-mcp-box",
            }
        )
        payload: dict[str, Any] = json.loads(raw)
        assert payload["ok"] is True
        assert payload["via"] == "local-mcp-box"
        assert payload["tool"] == "device_mcp_list"
        assert payload["arguments"] == {
            "query": "echo",
            "server": "local",
            "refresh": True,
        }

        # The wire op is device.mcp_call and target_device is stripped.
        last = device.received_payloads[-1]
        assert last["op"] == "device.mcp_call"
        assert last["payload"]["tool"] == "device_mcp_list"
        assert last["payload"]["arguments"] == {
            "query": "echo",
            "server": "local",
            "refresh": True,
        }
        assert all(
            "target_device" not in record["payload"]
            for record in device.received_payloads
        )

        # Calling a local configured server tool still uses device_mcp_call.
        call_raw = await by_name["device_mcp_call"].ainvoke(
            {
                "tool": "local__echo_text",
                "arguments": '{"text":"hi"}',
                "target_device": str(paired.device_id),
            }
        )
        call_payload = json.loads(call_raw)
        assert call_payload["tool"] == "local__echo_text"
        assert call_payload["arguments"] == {"text": "hi"}
        assert call_payload["via"] == "local-mcp-box"

        # Offline/unknown target errors stay structured and never leak names.
        denied = json.loads(
            await by_name["device_mcp_list"].ainvoke(
                {"target_device": "other-team-box"}
            )
        )
        assert denied["error"] == "device_not_accessible"
    finally:
        await device.close()
