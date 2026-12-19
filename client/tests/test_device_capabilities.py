"""M5-PR1: client-side second defense line for hard device capability switches."""

from __future__ import annotations

from typing import Any, cast
from uuid import uuid4

import pytest

from openoctopus_client.connection import _DeviceToolDispatcher
from openoctopus_client.protocol import DeviceConfig, ToolCall, new_uuid7
from openoctopus_client.tools.common import ToolOutput
from openoctopus_client.tools.exec import ExecToolDispatcher


class _FakeLocal:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def execute(self, name: str, args: dict[str, Any]) -> ToolOutput:
        self.calls.append(name)
        return ToolOutput(content="local ok")


class _FakeExec:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def execute(self, name: str, args: dict[str, Any], *, chat_session_id: Any) -> ToolOutput:
        self.calls.append(name)
        return ToolOutput(content="exec ok")


def _call(name: str) -> ToolCall:
    return ToolCall(
        id=new_uuid7(),
        name=name,
        args={},
        max_result_bytes=1024,
        chat_session_id=uuid4(),
    )


def _dispatcher(
    *,
    allow_exec: bool = True,
    allow_file_write: bool = True,
    allow_web_fetch: bool = True,
) -> tuple[_DeviceToolDispatcher, _FakeLocal, _FakeExec]:
    local = _FakeLocal()
    exec_tools = _FakeExec()
    dispatcher = _DeviceToolDispatcher(
        local,
        cast(ExecToolDispatcher, exec_tools),
        allow_exec=allow_exec,
        allow_file_write=allow_file_write,
        allow_web_fetch=allow_web_fetch,
    )
    return dispatcher, local, exec_tools


@pytest.mark.asyncio
async def test_disabled_exec_blocks_exec_and_write_stdin_but_lists_sessions() -> None:
    dispatcher, local, exec_tools = _dispatcher(allow_exec=False)

    exec_result = await dispatcher.execute_call(_call("exec"))
    write_result = await dispatcher.execute_call(_call("write_stdin"))
    list_result = await dispatcher.execute_call(_call("list_exec_sessions"))

    assert exec_result.is_error is True
    assert exec_result.code == "device_capability_disabled"
    assert write_result.is_error is True
    assert write_result.code == "device_capability_disabled"
    assert list_result.is_error is False
    assert exec_tools.calls == ["list_exec_sessions"]
    assert local.calls == []


@pytest.mark.asyncio
async def test_disabled_file_write_blocks_mutations_but_not_reads() -> None:
    dispatcher, local, _ = _dispatcher(allow_file_write=False)

    write_result = await dispatcher.execute_call(_call("write_file"))
    delete_result = await dispatcher.execute_call(_call("delete_file"))
    read_result = await dispatcher.execute_call(_call("read_file"))

    assert write_result.code == "device_capability_disabled"
    assert delete_result.code == "device_capability_disabled"
    assert read_result.is_error is False
    assert local.calls == ["read_file"]


@pytest.mark.asyncio
async def test_disabled_web_fetch_blocks_only_web_fetch() -> None:
    dispatcher, local, _ = _dispatcher(allow_web_fetch=False)

    fetch_result = await dispatcher.execute_call(_call("web_fetch"))
    read_result = await dispatcher.execute_call(_call("read_file"))

    assert fetch_result.code == "device_capability_disabled"
    assert read_result.is_error is False


def test_device_config_defaults_capabilities_when_frames_omit_them() -> None:
    config = DeviceConfig(
        workspace_path="~/work",
        restrict_to_workspace=True,
        ssrf_denylist=[],
        shell_timeout_max=600,
        env_allowlist=["PATH"],
    )
    assert config.allow_exec is True
    assert config.allow_file_write is True
    assert config.allow_web_fetch is True

    explicit = DeviceConfig(
        workspace_path="~/work",
        restrict_to_workspace=True,
        allow_exec=False,
        ssrf_denylist=[],
        shell_timeout_max=600,
        env_allowlist=["PATH"],
    )
    assert explicit.allow_exec is False
    assert explicit.allow_file_write is True
