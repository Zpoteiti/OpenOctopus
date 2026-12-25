"""Unit tests for PR #182: OpenCode-aligned tool architecture streamlining."""

from __future__ import annotations

import base64
import io
import json
import uuid
from types import SimpleNamespace
from typing import Any

import openpyxl
import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool

from ovo_server.agent.composite import CloudBackend
from ovo_server.agent.device_routing import (
    BUILTIN_ROUTABLE_TOOLS,
    HARNESS_DEVICE_TOOL_NAMES,
    _dispatch_builtin,
    build_routable_device_tools,
    inject_tool_schema,
)
from ovo_server.agent.multidevice import OnlineDevice
from ovo_server.agent.runtime import ProgressiveSelfMgmtMiddleware
from ovo_server.agent.self_tools.common import SELF_MGMT_TOOL_GROUPS
from ovo_server.core.config import Settings
from ovo_server.services import cloud_workspace
from ovo_server.services.agent_tools import build_builtin_agent_tools


def _make_device(
    name: str,
    *,
    online: bool = True,
    allow_browser: bool = False,
    allow_screen: bool = False,
    allow_input: bool = False,
    allow_web_fetch: bool = False,
) -> OnlineDevice:
    return OnlineDevice(
        device_id=uuid.uuid4(),
        name=name,
        platform="linux",
        allow_exec=True,
        allow_file_write=True,
        allow_web_fetch=allow_web_fetch,
        allow_browser=allow_browser,
        online=online,
        allow_screen=allow_screen,
        allow_input=allow_input,
    )


def _sample_xlsx_bytes() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Budget"
    ws.append(["Item", "Cost"])
    ws.append(["Server", 42])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_web_fetch_unified_and_parse_document_removed() -> None:
    assert "web_fetch" in BUILTIN_ROUTABLE_TOOLS
    assert "device_web_fetch" not in HARNESS_DEVICE_TOOL_NAMES

    tools = build_builtin_agent_tools(
        database=SimpleNamespace(),  # type: ignore[arg-type]
        bus=SimpleNamespace(),  # type: ignore[arg-type]
        settings=Settings(),
        team_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
    )
    names = {t.name for t in tools}
    assert "web_fetch" in names
    assert "parse_document" not in names

    wf_tool = next(t for t in tools if t.name == "web_fetch")
    injected = inject_tool_schema(wf_tool, [_make_device("mac", allow_web_fetch=True)])
    assert "target_device" in injected.args_schema["properties"]


@pytest.mark.asyncio
async def test_dispatch_builtin_routes_web_fetch_to_device() -> None:
    calls: list[str] = []

    class FakeBackend:
        async def aweb_fetch(self, url: str) -> Any:
            calls.append(url)
            return SimpleNamespace(ok=True, result={"status": 200, "body": "hello"}, error=None)

    content, status = await _dispatch_builtin(
        "web_fetch",
        {"url": "https://intranet.local/status"},
        FakeBackend(),  # type: ignore[arg-type]
        "office-mac",
    )
    assert status == "success"
    assert calls == ["https://intranet.local/status"]
    assert "[routed -> device 'office-mac']" in content
    assert '"status": 200' in content


@pytest.mark.asyncio
async def test_cloud_read_file_auto_parses_xlsx(monkeypatch: pytest.MonkeyPatch) -> None:
    xlsx_bytes = _sample_xlsx_bytes()

    async def fake_read_bytes(_settings: Any, _team_id: str, _path: str) -> tuple[bytes, None]:
        return xlsx_bytes, None

    monkeypatch.setattr(cloud_workspace, "read_bytes", fake_read_bytes)
    backend = CloudBackend(settings=Settings(), team_id=str(uuid.uuid4()), sandbox=None)
    res = await backend.aread("reports/q1.xlsx", offset=0, limit=100)
    assert res.error is None
    assert res.file_data is not None
    text = str(res.file_data["content"])
    assert "### Sheet: Budget" in text
    assert "| Item | Cost |" in text
    assert "| Server | 42 |" in text


@pytest.mark.asyncio
async def test_device_read_file_decodes_base64_document_via_server_parser() -> None:
    xlsx_bytes = _sample_xlsx_bytes()
    b64 = base64.b64encode(xlsx_bytes).decode("ascii")

    class FakeBackend:
        async def aread(self, _path: str, _offset: int, _limit: int) -> Any:
            return SimpleNamespace(
                error=None,
                file_data={"content": b64, "encoding": "base64"},
            )

    content, status = await _dispatch_builtin(
        "read_file",
        {"file_path": "docs/q1.xlsx", "offset": 0, "limit": 50},
        FakeBackend(),  # type: ignore[arg-type]
        "laptop",
    )
    assert status == "success"
    assert "### Sheet: Budget" in content
    assert "| Server | 42 |" in content


def test_capability_aware_device_tool_registration() -> None:
    kwargs: dict[str, Any] = {
        "database": SimpleNamespace(),
        "bus": SimpleNamespace(),
        "settings": Settings(),
        "team_id": uuid.uuid4(),
    }

    # Headless Linux CLI: no browser, no desktop screen/input.
    headless = build_routable_device_tools(
        **kwargs,
        online_devices=[_make_device("linux-box", allow_browser=False, allow_screen=False)],
    )
    assert {t.name for t in headless} == {"device_mcp_list", "device_mcp_call"}

    # Browser-only desktop.
    browser_only = build_routable_device_tools(
        **kwargs,
        online_devices=[_make_device("mac", allow_browser=True, allow_screen=False)],
    )
    assert {t.name for t in browser_only} == {
        "device_browser_action",
        "device_mcp_list",
        "device_mcp_call",
    }

    # Full desktop.
    full = build_routable_device_tools(
        **kwargs,
        online_devices=[_make_device("mac", allow_browser=True, allow_screen=True)],
    )
    full_names = {t.name for t in full}
    assert "device_browser_action" in full_names
    assert "device_screen_capture" in full_names
    assert "device_web_fetch" not in full_names
    assert len(full_names) == 10


def test_progressive_middleware_hides_and_unlocks_device_namespaces() -> None:
    assert "browser" in SELF_MGMT_TOOL_GROUPS
    assert "desktop" in SELF_MGMT_TOOL_GROUPS
    assert "device_mcp" in SELF_MGMT_TOOL_GROUPS

    @tool("read_file", description="stub")
    def _read_file() -> str:
        return ""

    @tool("ovo_load_tool_group", description="stub")
    def _load_group(group: str) -> str:
        return group

    @tool("device_browser_action", description="stub")
    def _browser() -> str:
        return ""

    @tool("device_screen_capture", description="stub")
    def _screen() -> str:
        return ""

    @tool("device_mcp_list", description="stub")
    def _mcp_list() -> str:
        return ""

    all_tools = [_read_file, _load_group, _browser, _screen, _mcp_list]

    class FakeRequest:
        def __init__(self, messages: list[Any], tools: list[Any]) -> None:
            self.messages = messages
            self.tools = tools

        def override(self, **kwargs: Any) -> FakeRequest:
            return FakeRequest(
                kwargs.get("messages", self.messages),
                kwargs.get("tools", self.tools),
            )

    mw = ProgressiveSelfMgmtMiddleware()

    # Idle chat: browser, desktop, device_mcp are hidden.
    req1 = FakeRequest([HumanMessage(content="hello")], all_tools)
    out1 = mw._filter_request(req1)  # type: ignore[arg-type]
    assert {t.name for t in out1.tools} == {"read_file", "ovo_load_tool_group"}

    # After unlocking "browser": only device_browser_action is added.
    req2 = FakeRequest(
        [
            HumanMessage(content="open youtube"),
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "ovo_load_tool_group", "args": {"group": "browser"}, "id": "c1"}
                ],
            ),
            ToolMessage(
                content=json.dumps(
                    {"loaded": True, "group": "browser", "tools": ["device_browser_action"]}
                ),
                name="ovo_load_tool_group",
                tool_call_id="c1",
            ),
        ],
        all_tools,
    )
    out2 = mw._filter_request(req2)  # type: ignore[arg-type]
    assert {t.name for t in out2.tools} == {
        "read_file",
        "ovo_load_tool_group",
        "device_browser_action",
    }


@pytest.mark.asyncio
async def test_target_device_server_routes_to_cloud_and_is_reserved() -> None:
    from ovo_server.agent.device_routing import DeviceRoutingMiddleware
    from ovo_server.agent.multidevice import (
        is_reserved_cloud_target,
        resolve_target_device,
    )

    assert is_reserved_cloud_target("server") is True
    assert is_reserved_cloud_target("SERVER") is True
    assert is_reserved_cloud_target("cloud") is True
    assert is_reserved_cloud_target("sandbox") is True
    assert is_reserved_cloud_target("macbook-pro") is False

    # Device-only resolution rejects reserved cloud names clearly.
    res = resolve_target_device([_make_device("macbook-pro")], "server")
    assert res.error is not None
    assert res.error.code == "device_not_accessible"
    assert "reserved for the cloud server" in res.error.message

    # Built-in routable tools (e.g. web_fetch, read_file) with target_device="server"
    # strip target_device and run directly on the cloud handler.
    mw = DeviceRoutingMiddleware(
        database=SimpleNamespace(),  # type: ignore[arg-type]
        bus=SimpleNamespace(),  # type: ignore[arg-type]
        settings=Settings(),
        team_id=uuid.uuid4(),
    )
    seen_calls: list[dict[str, Any]] = []

    class FakeToolCallRequest:
        def __init__(self, tool_call: dict[str, Any]) -> None:
            self.tool_call = tool_call

        def override(self, **kwargs: Any) -> FakeToolCallRequest:
            return FakeToolCallRequest(kwargs["tool_call"])

    async def fake_handler(req: Any) -> ToolMessage:
        seen_calls.append(req.tool_call)
        return ToolMessage(content="cloud-ok", name="web_fetch", tool_call_id="c1")

    req = FakeToolCallRequest(
        {
            "id": "c1",
            "name": "web_fetch",
            "args": {"url": "https://example.com", "target_device": "server"},
        }
    )
    msg = await mw.awrap_tool_call(req, fake_handler)  # type: ignore[arg-type]
    assert isinstance(msg, ToolMessage)
    assert msg.content == "cloud-ok"
    assert seen_calls == [
        {"id": "c1", "name": "web_fetch", "args": {"url": "https://example.com"}}
    ]
