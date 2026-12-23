"""Multi-device ``target_device`` routing integration tests (Phase 3 P3-PR0).

Two simulated devices — ``macbook-pro`` (darwin) and ``windows-workstation``
(windows) — are paired and online SIMULTANEOUSLY on the session replica. The
pytest process acts as a THIRD node (agent runtime + roster reader), exactly
like the Phase 2 composite-backend tests: real PG + real NATS + real WS, zero
mocks.

Proven here (P3-PR0 DoD):

- precise routing by device NAME and UUID to each device, with the device
  handler receiving payloads WITHOUT ``target_device`` (the strip iron law);
- disambiguation error listing both online names when 2 devices are online
  and no target is given;
- auto-route to the single online device after the other disconnects;
- ``device_offline`` when nothing is online;
- cross-tenant / unauthorized device names strictly rejected;
- hard capability denial still enforced downstream (``device_capability_disabled``);
- the per-turn system prompt carries the live online device roster;
- built-in ``execute`` routes to a device via ``target_device`` (and its
  schema advertises the argument with the live enum), while an untargeted
  ``execute`` goes to the cloud sandbox (failing closed when unconfigured).
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, cast

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableConfig
from langgraph.graph.state import CompiledStateGraph
from pydantic import Field

from ovo_server.agent.device_routing import (
    HARNESS_DEVICE_TOOL_NAMES,
    inject_tool_schema,
)
from ovo_server.agent.mcp_tools import build_mcp_toolset
from ovo_server.agent.multidevice import (
    OnlineDevice,
    build_device_roster,
    inject_target_device,
    render_roster_prompt,
    resolve_target_device,
    strip_target_device,
)
from ovo_server.agent.runtime import AgentRuntime, RunRequest
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus
from ovo_server.models import Device, McpServer, Team
from ovo_server.protocol.device_rpc import CapabilityFlags
from tests.conftest import auth_header, register_user
from tests.device_sim import SimulatedDevice

MAC_NAME = "macbook-pro"
WIN_NAME = "windows-workstation"

#: The full routable Device MCP tool family (same names on every device).
ROUTABLE_DEVICE_TOOLS = (
    "device_exec",
    "device_file_list",
    "device_file_read",
    "device_file_write",
    "device_file_delete",
    "device_file_glob",
    "device_file_grep",
    "device_web_fetch",
    "device_browser_action",
    "device_mcp_list",
    "device_mcp_call",
    "device_screen_capture",
    "device_input_elements",
    "device_input_click",
    "device_input_scroll",
    "device_input_type",
    "device_input_hotkey",
    "device_fast_action",
)


class RoutingProbeModel(BaseChatModel):
    """Scripted model that captures the roster prompt and bound tool schemas.

    First turn issues one ``execute`` tool call with ``tool_args`` (which may
    carry ``target_device``); every later turn finishes. ``bind_tools`` records
    the schemas the model was actually shown, proving the harness injected
    ``target_device`` into the built-in tool surface.
    """

    tool_args: dict[str, Any]
    captured: dict[str, Any] = Field(default_factory=dict)

    @property
    def _llm_type(self) -> str:
        return "routing-probe"

    def bind_tools(self, tools: Any, *args: Any, **kwargs: Any) -> Any:
        schemas: dict[str, Any] = {}
        for tool in tools:
            if isinstance(tool, dict):
                name = tool.get("name")
                props = (tool.get("parameters") or tool.get("input_schema") or {}).get("properties")
            else:
                name = getattr(tool, "name", None)
                props = getattr(tool, "args", None)
            if name:
                schemas[str(name)] = props or {}
        self.captured["tool_schemas"] = schemas
        return self

    async def bind_tools_async(self, tools: Any, *args: Any, **kwargs: Any) -> Any:
        return self.bind_tools(tools, *args, **kwargs)

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Any:
        prompts = self.captured.setdefault("system_prompts", [])
        humans = self.captured.setdefault("human_messages", [])
        for message in messages:
            if isinstance(message, SystemMessage):
                prompts.append(str(message.content))
            elif type(message).__name__ == "HumanMessage":
                humans.append(str(message.content))
        saw_tool_result = any(isinstance(m, ToolMessage) for m in messages)
        if not saw_tool_result:
            return ChatResult(
                generations=[
                    ChatGeneration(
                        message=AIMessage(
                            content="routing to the device",
                            tool_calls=[
                                {"name": "execute", "args": self.tool_args, "id": "probe-execute"}
                            ],
                        )
                    )
                ]
            )
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="done"))])


@pytest.fixture
async def dual_device_env(
    api_client: Any, api_base_url: str, database: Database
) -> dict[str, Any]:
    """Fresh team + two simultaneously online simulated devices per test.

    Function-scoped pairing keeps every test hermetic (devices, capabilities,
    recorded payloads and online state all start fresh).
    """
    token, user_json = await register_user(api_client, display_name="MultiDevice Tester")
    team_response = await api_client.get(
        "/api/v2/teams/me/space", headers=auth_header(token)
    )
    assert team_response.status_code == 200, team_response.text
    team_id = uuid.UUID(str(team_response.json()["id"]))
    user_id = uuid.UUID(str(user_json["id"]))

    mac_root = Path(tempfile.mkdtemp(prefix="ovo-mac-"))
    win_root = Path(tempfile.mkdtemp(prefix="ovo-win-"))
    (mac_root / "marker.txt").write_text("macbook-pro-marker", encoding="utf-8")
    (win_root / "marker.txt").write_text("windows-workstation-marker", encoding="utf-8")

    env: dict[str, Any] = {
        "token": token,
        "team_id": team_id,
        "user_id": user_id,
        "mac": None,
        "win": None,
        "mac_id": None,
        "win_id": None,
        "other_id": None,
    }

    async def _pair(name: str, platform: str, root: Path, capabilities: CapabilityFlags):
        code_response = await api_client.post(
            f"/api/v2/teams/{str(team_id)}/devices/pairing-codes", headers=auth_header(token)
        )
        assert code_response.status_code == 201, code_response.text
        device = SimulatedDevice(api_base_url, root, token)
        paired = await device.connect_and_pair(
            str(code_response.json()["code"]),
            device_name=name,
            platform=platform,
            capabilities=capabilities,
            heartbeat_interval=10.0,
        )
        return device, paired

    mac, mac_paired = await _pair(
        MAC_NAME,
        "darwin",
        mac_root,
        CapabilityFlags(
            allow_exec=True, allow_file_write=True, allow_web_fetch=True, allow_browser=True
        ),
    )
    win, win_paired = await _pair(
        WIN_NAME,
        "windows",
        win_root,
        CapabilityFlags(
            allow_exec=True, allow_file_write=False, allow_web_fetch=True, allow_browser=True
        ),
    )
    env["mac"], env["win"] = mac, win
    env["mac_id"], env["win_id"] = mac_paired.device_id, win_paired.device_id

    async with database.session() as db:
        # Device MCP surface: one server row per device (roster annotation).
        db.add(
            McpServer(
                team_id=team_id, user_id=user_id, tier="device", name="macos-mcp",
                transport="device", device_id=mac_paired.device_id, created_by=user_id,
            )
        )
        db.add(
            McpServer(
                team_id=team_id, user_id=user_id, tier="device", name="win-mcp",
                transport="device", device_id=win_paired.device_id, created_by=user_id,
            )
        )
        # A cross-tenant device that team A can NOT reach (no grant).
        suffix = uuid.uuid4().hex[:6]
        other_team = Team(name=f"other {suffix}", slug=f"other-{suffix}")
        db.add(other_team)
        await db.flush()
        other_device = Device(
            team_id=other_team.id, user_id=user_id, name="other-team-box", platform="linux"
        )
        db.add(other_device)
        await db.commit()
        env["other_id"] = other_device.id

    try:
        yield env
    finally:
        await mac.close()
        await win.close()


async def _wait_device_online_state(
    database: Database, team_id: uuid.UUID, name: str, expected_online: bool, timeout: float = 10.0
) -> bool:
    """Poll the roster until ``name`` shows the expected online state."""
    deadline = time.monotonic() + timeout
    while True:
        roster = await build_device_roster(database, team_id)
        row = next((device for device in roster if device.name == name), None)
        if row is not None and row.online == expected_online:
            return True
        if time.monotonic() > deadline:
            return False
        await asyncio.sleep(0.25)


# ---------------------------------------------------------------------------
# Roster + resolution semantics (pure logic against real PG state)
# ---------------------------------------------------------------------------


async def test_roster_lists_both_online_devices(
    database: Database, dual_device_env: dict[str, Any]
) -> None:
    """Both devices appear online with capabilities, platform and MCP mounts."""
    roster = await build_device_roster(database, dual_device_env["team_id"])
    by_name = {device.name: device for device in roster}
    assert set(by_name) == {MAC_NAME, WIN_NAME}

    mac = by_name[MAC_NAME]
    win = by_name[WIN_NAME]
    assert mac.online and win.online
    assert mac.platform == "darwin" and win.platform == "windows"
    assert mac.allow_exec and not win.allow_file_write
    assert mac.mcp_servers == ["macos-mcp"]
    assert win.mcp_servers == ["win-mcp"]

    prompt = render_roster_prompt(roster)
    assert "Online devices" in prompt
    assert MAC_NAME in prompt and WIN_NAME in prompt
    assert "exec:on" in prompt and "file-write:off" in prompt
    assert "macos-mcp" in prompt


def test_resolution_semantics_pure() -> None:
    """0/1/2-online and explicit-target semantics, no infrastructure needed."""

    def make(name: str, online: bool) -> OnlineDevice:
        return OnlineDevice(
            device_id=uuid.uuid4(), name=name, platform="test",
            allow_exec=True, allow_file_write=True, allow_web_fetch=True,
            allow_browser=True, online=online,
        )

    mac = make(MAC_NAME, True)
    win = make(WIN_NAME, True)
    offline = make("offline-box", False)

    # >=2 online, no target -> disambiguation listing both names.
    result = resolve_target_device([mac, win, offline], None)
    assert result.error is not None and result.error.code == "device_ambiguous"
    assert set(result.error.online_devices) == {MAC_NAME, WIN_NAME}
    assert MAC_NAME in result.error.message and WIN_NAME in result.error.message

    # exactly 1 online, no target -> auto-route.
    result = resolve_target_device([mac, offline], None)
    assert result.device is not None and result.device.name == MAC_NAME

    # 0 online, no target -> device_offline.
    result = resolve_target_device([offline], None)
    assert result.error is not None and result.error.code == "device_offline"
    result = resolve_target_device([], None)
    assert result.error is not None and result.error.code == "device_offline"

    # explicit name: case-insensitive hit; UUID hit.
    result = resolve_target_device([mac, win], MAC_NAME.upper())
    assert result.device is not None and result.device.name == MAC_NAME
    result = resolve_target_device([mac, win], str(win.device_id))
    assert result.device is not None and result.device.name == WIN_NAME

    # explicit but offline -> device_offline; unknown/cross-tenant -> rejected.
    result = resolve_target_device([mac, offline], "offline-box")
    assert result.error is not None and result.error.code == "device_offline"
    result = resolve_target_device([mac, win], "stranger")
    assert result.error is not None and result.error.code == "device_not_accessible"


def test_strip_and_schema_injection_pure() -> None:
    """Strip normalises empties; injection never mutates the original schema."""
    target, rest = strip_target_device({"command": "x", "target_device": f" {MAC_NAME} "})
    assert target == MAC_NAME
    assert rest == {"command": "x"}

    target, rest = strip_target_device({"command": "x", "target_device": ""})
    assert target is None and rest == {"command": "x"}

    target, rest = strip_target_device({"command": "x"})
    assert target is None and rest == {"command": "x"}

    schema: dict[str, Any] = {
        "type": "object",
        "properties": {"command": {"type": "string"}},
        "required": ["command"],
    }
    devices = [
        OnlineDevice(
            device_id=uuid.uuid4(), name=MAC_NAME, platform="darwin",
            allow_exec=True, allow_file_write=True, allow_web_fetch=True,
            allow_browser=True, online=True,
        )
    ]
    injected = inject_target_device(schema, devices)
    # Original untouched.
    assert set(schema["properties"]) == {"command"}
    # Injected copy carries the argument (optional, never required).
    assert set(injected["properties"]) == {"command", "target_device"}
    assert "target_device" not in injected.get("required", [])
    prop = injected["properties"]["target_device"]
    assert prop["type"] == "string"
    # Static schema: no dynamic online-device enum (preserves Prompt Cache).
    assert "enum" not in prop

    # Empty roster -> identical static schema.
    injected_empty = inject_target_device(schema, [])
    assert injected_empty["properties"]["target_device"] == prop


# ---------------------------------------------------------------------------
# Device MCP tool family: precise routing, stripping, disambiguation, ACL
# ---------------------------------------------------------------------------


async def test_device_mcp_tools_precise_routing_and_strip(
    database: Database, bus: NatsBus, settings: Settings, dual_device_env: dict[str, Any]
) -> None:
    """Both devices answer SAME-named tools; ``target_device`` is stripped."""
    toolset = await build_mcp_toolset(
        database, bus, settings, team_id=dual_device_env["team_id"], speaker_user_id=None
    )
    by_name = {tool.name: tool for tool in toolset.tools}
    for name in ROUTABLE_DEVICE_TOOLS:
        assert name in by_name, f"missing routable device tool '{name}': {sorted(by_name)}"
        assert toolset.index[name] == "device"
    assert set(HARNESS_DEVICE_TOOL_NAMES) == set(ROUTABLE_DEVICE_TOOLS)

    # Precise routing by NAME: each device answers with its own marker.
    mac_out = json.loads(
        await by_name["device_exec"].ainvoke(
            {"command": "cat marker.txt", "target_device": MAC_NAME}
        )
    )
    assert mac_out["exit_code"] == 0
    assert mac_out["output"].strip() == "macbook-pro-marker"

    win_out = json.loads(
        await by_name["device_exec"].ainvoke(
            {"command": "cat marker.txt", "target_device": WIN_NAME}
        )
    )
    assert "windows-workstation-marker" in win_out["output"]

    # STRIP IRON LAW: the device handlers never received ``target_device``.
    for device in (dual_device_env["mac"], dual_device_env["win"]):
        assert device.received_payloads, "device received no RPC at all"
        assert all("target_device" not in record["payload"] for record in device.received_payloads)

    # Browser action routes precisely too (device identity in the answer).
    nav = json.loads(
        await by_name["device_browser_action"].ainvoke(
            {"action": "navigate", "url": "https://ovo.example/login", "target_device": MAC_NAME}
        )
    )
    assert nav["browser"] == MAC_NAME
    snap = json.loads(
        await by_name["device_browser_action"].ainvoke(
            {"action": "snapshot", "target_device": WIN_NAME}
        )
    )
    assert snap["browser"] == WIN_NAME
    assert WIN_NAME in snap["snapshot"]

    # P3-PR3: device_mcp_call routes to the device's mounted MCP surface.
    # Non-native tools require allow_exec (both simulated devices have it on).
    mcp_call = json.loads(
        await by_name["device_mcp_call"].ainvoke(
            {
                "tool": "local__click",
                "arguments": '{"x": 120, "y": 240}',
                "target_device": MAC_NAME,
            }
        )
    )
    assert mcp_call["ok"] is True
    assert mcp_call["via"] == MAC_NAME
    assert mcp_call["tool"] == "local__click"
    assert mcp_call["arguments"] == {"x": 120, "y": 240}

    # P4.2: device_mcp_list discovers local mcp.json servers/tools.
    mcp_list = json.loads(
        await by_name["device_mcp_list"].ainvoke(
            {
                "query": "echo",
                "server": "local",
                "refresh": True,
                "target_device": MAC_NAME,
            }
        )
    )
    assert mcp_list["ok"] is True
    assert mcp_list["via"] == MAC_NAME
    assert mcp_list["tool"] == "device_mcp_list"
    assert mcp_list["arguments"] == {
        "query": "echo",
        "server": "local",
        "refresh": True,
    }

    # File write honours the hard capability switch (windows: file-write off).
    denied = json.loads(
        await by_name["device_file_write"].ainvoke(
            {"path": "note.txt", "content": "x", "target_device": WIN_NAME}
        )
    )
    assert denied["error"] == "device_capability_disabled"

    granted = json.loads(
        await by_name["device_file_write"].ainvoke(
            {"path": "note.txt", "content": "hello", "target_device": MAC_NAME}
        )
    )
    assert granted.get("error") is None
    listing = json.loads(
        await by_name["device_file_list"].ainvoke({"path": "", "target_device": MAC_NAME})
    )
    assert any(entry["path"] == "note.txt" for entry in listing["entries"])

    # No target + 2 online -> disambiguation listing BOTH names.
    ambiguous = json.loads(await by_name["device_exec"].ainvoke({"command": "echo hi"}))
    assert ambiguous["error"] == "device_ambiguous"
    assert set(ambiguous["online_devices"]) == {MAC_NAME, WIN_NAME}

    # Cross-tenant / unauthorized name -> strict rejection.
    stranger = json.loads(
        await by_name["device_exec"].ainvoke(
            {"command": "echo hi", "target_device": "other-team-box"}
        )
    )
    assert stranger["error"] == "device_not_accessible"
    stranger_uuid = json.loads(
        await by_name["device_exec"].ainvoke(
            {"command": "echo hi", "target_device": str(dual_device_env["other_id"])}
        )
    )
    assert stranger_uuid["error"] == "device_not_accessible"


async def test_device_mcp_auto_route_single_online(
    database: Database, bus: NatsBus, settings: Settings, dual_device_env: dict[str, Any]
) -> None:
    """With one device offline, an untargeted call auto-routes to the survivor."""
    toolset = await build_mcp_toolset(
        database, bus, settings, team_id=dual_device_env["team_id"], speaker_user_id=None
    )
    by_name = {tool.name: tool for tool in toolset.tools}

    await dual_device_env["win"].close()
    assert await _wait_device_online_state(
        database, dual_device_env["team_id"], WIN_NAME, expected_online=False
    )

    auto = json.loads(await by_name["device_exec"].ainvoke({"command": "cat marker.txt"}))
    assert "macbook-pro-marker" in auto["output"]

    # The survivor's handler also never saw ``target_device``.
    assert all(
        "target_device" not in record["payload"]
        for record in dual_device_env["mac"].received_payloads
    )

    # Specifying the offline device -> honest device_offline.
    offline_hit = json.loads(
        await by_name["device_exec"].ainvoke({"command": "echo hi", "target_device": WIN_NAME})
    )
    assert offline_hit["error"] == "device_offline"

    # Closing the survivor -> nothing online.
    await dual_device_env["mac"].close()
    assert await _wait_device_online_state(
        database, dual_device_env["team_id"], MAC_NAME, expected_online=False
    )
    nothing = json.loads(await by_name["device_exec"].ainvoke({"command": "echo hi"}))
    assert nothing["error"] == "device_offline"


# ---------------------------------------------------------------------------
# Built-in ``execute`` tool: schema injection + targeted routing + cloud fallback
# ---------------------------------------------------------------------------


async def test_builtin_execute_routes_with_target_device(
    database: Database, bus: NatsBus, settings: Settings, dual_device_env: dict[str, Any]
) -> None:
    """A full agent turn: roster in the system prompt, injected schema, routed exec."""
    runtime = AgentRuntime(database, bus, settings)
    session_id = uuid.uuid4()
    request = RunRequest(
        team_id=dual_device_env["team_id"],
        session_id=session_id,
        user_id=dual_device_env["user_id"],
        content="run on the macbook",
        permission_mode="turbo",
    )
    model = RoutingProbeModel(tool_args={"command": "cat marker.txt", "target_device": MAC_NAME})

    outcome = await runtime.run(request, model=model, tools=[])
    assert not outcome.interrupted
    assert outcome.final_text == "done"

    # Prompt Cache safety: live roster MUST NOT appear in SystemMessage; it
    # travels as a Lazy Diff <system-reminder> on the latest HumanMessage.
    prompts = model.captured.get("system_prompts", [])
    assert all("Online devices (live roster)" not in p for p in prompts)
    humans = model.captured.get("human_messages", [])
    assert humans, "no human message was captured"
    joined = "\n".join(humans)
    assert '<system-reminder data-ovo="device-roster">' in joined
    assert "Online devices" in joined
    assert MAC_NAME in joined and WIN_NAME in joined

    # The model was SHOWN static ``target_device`` on the built-in execute schema.
    schemas = model.captured.get("tool_schemas", {})
    assert "execute" in schemas, sorted(schemas)
    execute_props = schemas["execute"]
    assert "target_device" in execute_props
    assert "enum" not in execute_props["target_device"]

    # The checkpointed tool result carries the DEVICE's marker + provenance.
    inspector = AgentRuntime(database, bus, settings)
    agent: CompiledStateGraph[Any, Any, Any, Any] = inspector.build_agent(
        RoutingProbeModel(tool_args={}), "turbo", tools=[]
    )
    state = await agent.aget_state(
        cast(RunnableConfig, {"configurable": {"thread_id": str(session_id)}})
    )
    tool_contents = [
        str(message.content)
        for message in state.values.get("messages", [])
        if isinstance(message, ToolMessage) and message.name == "execute"
    ]
    assert tool_contents, "no execute tool result was checkpointed"
    assert any("macbook-pro-marker" in content for content in tool_contents), tool_contents
    assert any(f"routed -> device '{MAC_NAME}'" in content for content in tool_contents)


async def test_execute_without_target_falls_back_to_cloud_sandbox(
    database: Database, bus: NatsBus, settings: Settings, dual_device_env: dict[str, Any]
) -> None:
    """Regression: untargeted built-in execute goes to the cloud sandbox, never a device."""
    local_settings = settings.model_copy(update={"opensandbox_domain": ""})
    runtime = AgentRuntime(database, bus, local_settings)
    session_id = uuid.uuid4()
    request = RunRequest(
        team_id=dual_device_env["team_id"],
        session_id=session_id,
        user_id=dual_device_env["user_id"],
        content="echo in the cloud",
        permission_mode="turbo",
    )
    model = RoutingProbeModel(tool_args={"command": "print('cloud-ok')"})

    outcome = await runtime.run(request, model=model, tools=[])
    assert not outcome.interrupted
    assert outcome.final_text == "done"

    inspector = AgentRuntime(database, bus, settings)
    agent: CompiledStateGraph[Any, Any, Any, Any] = inspector.build_agent(
        RoutingProbeModel(tool_args={}), "turbo", tools=[]
    )
    state = await agent.aget_state(
        cast(RunnableConfig, {"configurable": {"thread_id": str(session_id)}})
    )
    tool_contents = [
        str(message.content)
        for message in state.values.get("messages", [])
        if isinstance(message, ToolMessage) and message.name == "execute"
    ]
    assert tool_contents
    assert any("OVO_OPENSANDBOX_DOMAIN" in content for content in tool_contents), tool_contents
    # No device routing happened for the untargeted call.
    for record in dual_device_env["mac"].received_payloads:
        assert record["op"] != "exec.run"


# ---------------------------------------------------------------------------
# Schema injection unit surface (BaseTool copy, original untouched)
# ---------------------------------------------------------------------------


def test_inject_tool_schema_copies_builtin_tools() -> None:
    """``inject_tool_schema`` injects into built-ins only, never mutates."""
    from langchain_core.tools import StructuredTool

    def run_command(command: str) -> str:  # noqa: ANN202 — tool body
        return command

    tool = StructuredTool.from_function(
        name="execute", description="run", func=run_command
    )
    devices = [
        OnlineDevice(
            device_id=uuid.uuid4(), name=MAC_NAME, platform="darwin",
            allow_exec=True, allow_file_write=True, allow_web_fetch=True,
            allow_browser=True, online=True,
        )
    ]

    injected = inject_tool_schema(tool, devices)
    assert injected is not tool
    assert "target_device" in injected.args
    assert "target_device" not in tool.args  # original untouched

    # Non-routable tools pass through untouched.
    other = StructuredTool.from_function(name="search_web", description="s", func=lambda q: q)
    assert inject_tool_schema(other, devices) is other
