from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import threading
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import httpx
import pytest

import openoctopus_client.connection as connection_module
import openoctopus_client.tools.blocking as blocking_module
import openoctopus_client.tools.file_tools as file_tools_module
from openoctopus_client.config import (
    ClientConfiguration,
    ConfigurationError,
    configuration_from_startup,
)
from openoctopus_client.connection import (
    ClientRuntime,
    CloseDisposition,
    ReconnectDisposition,
    _prepare_workspace,
    _RetryableProtocolError,
    _ToolWorker,
    reconnect_delay,
    reconnect_disposition,
    reconnect_disposition_from_exception,
    retry_after_from_exception,
)
from openoctopus_client.mcp.models import (
    McpServerConfig,
    PersistedMcpCatalogEntry,
    PersistedMcpServerCatalog,
    SourceMcpCatalog,
    SourceMcpServerCatalog,
    SourceMcpTool,
    StdioMcpServerConfig,
)
from openoctopus_client.mcp.runtime import (
    CandidateValidation,
    McpRuntimeState,
    McpServerRuntime,
)
from openoctopus_client.mcp.supervisor import McpSupervisor
from openoctopus_client.protocol import (
    AcceptedMcpRegistration,
    ConfigAppliedAck,
    ConfigUpdate,
    ConfigValidate,
    ConfigValidateCancel,
    ErrorFrame,
    Hello,
    HelloAck,
    McpRoute,
    PersistedMcpCatalog,
    Ping,
    ProtocolError,
    RegisterMcpAck,
    ShellMetadata,
    ToolCall,
    ToolResult,
    TransferTicket,
    decode_server_frame,
    encode_frame,
    new_uuid7,
)
from openoctopus_client.protocol import (
    DeviceConfig as ProtocolDeviceConfig,
)
from openoctopus_client.tools import ToolOutput
from openoctopus_client.tools import dispatcher as dispatcher_module
from openoctopus_client.tools.common import ToolFailure
from openoctopus_client.writer import SerializedWriter, WriterOverflowError


def _environment() -> dict[str, str]:
    return {
        "OPENOCTOPUS_SERVER_URL": "https://openoctopus.example:8443",
        "OPENOCTOPUS_DEVICE_TOKEN": "openoctopus_dev_secret-value",
    }


def _configuration() -> ClientConfiguration:
    return configuration_from_startup(
        "https://openoctopus.example:8443", "openoctopus_dev_secret-value"
    )


_TEST_SHELLS = ShellMetadata(default="bash", available=["bash", "sh"])
_EMPTY_MCP_CATALOG = PersistedMcpCatalog(
    version=1,
    digest="d5f4bb30627f342c5625dfe6a6d7a282874bd8121b32dbdd2004756e4b1ad8cf",
    servers=[],
)
_EMPTY_MCP_CATALOG_JSON = _EMPTY_MCP_CATALOG.model_dump(mode="json")


def _hello_with_id(
    frame_id: UUID,
    client_version: str,
    operating_system: str,
) -> Hello:
    assert operating_system in {"linux", "darwin", "windows"}
    return Hello.new_with_id(
        frame_id,
        client_version,
        cast(Any, operating_system),
        shells=_TEST_SHELLS,
    )


def _device_config(
    *,
    workspace_path: str,
    restrict_to_workspace: bool,
    ssrf_denylist: list[str],
    shell_timeout_max: int = 600,
    env_allowlist: list[str] | None = None,
    mcp_servers: list[McpServerConfig] | None = None,
) -> ProtocolDeviceConfig:
    return ProtocolDeviceConfig(
        workspace_path=workspace_path,
        restrict_to_workspace=restrict_to_workspace,
        ssrf_denylist=ssrf_denylist,
        shell_timeout_max=shell_timeout_max,
        env_allowlist=env_allowlist or ["PATH", "HOME"],
        mcp_servers=mcp_servers or [],
    )


def _hello_ack_json(
    frame_id: UUID,
    config: ProtocolDeviceConfig,
    *,
    device_name: str = "device",
    revision: int = 1,
) -> str:
    return HelloAck(
        id=frame_id,
        device_name=device_name,
        config_revision=revision,
        config=config,
        mcp_catalog=_EMPTY_MCP_CATALOG,
    ).model_dump_json()


def _config_applied_ack_json(frame_id: UUID, *, revision: int = 1) -> str:
    return ConfigAppliedAck(id=frame_id, config_revision=revision).model_dump_json()


def _handshake_frames(
    frame_id: UUID,
    config: ProtocolDeviceConfig,
    *,
    device_name: str = "device",
    revision: int = 1,
) -> list[str]:
    return [
        _hello_ack_json(
            frame_id,
            config,
            device_name=device_name,
            revision=revision,
        ),
        _config_applied_ack_json(frame_id, revision=revision),
    ]


class _ConfigAppliedGate:
    """Only release peer ACKs after the matching client frame was sent."""

    def __init__(self) -> None:
        self._applied: set[tuple[str, int]] = set()
        self._changed = asyncio.Condition()

    async def observe_send(self, payload: str | bytes) -> None:
        if not isinstance(payload, str):
            return
        frame = json.loads(payload)
        if frame.get("type") != "config_applied":
            return
        async with self._changed:
            self._applied.add((frame["id"], frame["config_revision"]))
            self._changed.notify_all()

    async def before_recv(self, payload: str | bytes | None) -> None:
        if not isinstance(payload, str):
            return
        frame = json.loads(payload)
        if frame.get("type") != "config_applied_ack":
            return
        expected = (frame["id"], frame["config_revision"])
        async with self._changed:
            await self._changed.wait_for(lambda: expected in self._applied)


def test_configuration_from_startup_builds_device_websocket_url() -> None:
    config = configuration_from_startup(
        "https://openoctopus.example:8443", "openoctopus_dev_secret-value"
    )

    assert config.server_url == "https://openoctopus.example:8443"
    assert config.websocket_url == "wss://openoctopus.example:8443/ws/device"
    assert config.token.reveal() == "openoctopus_dev_secret-value"
    assert "secret-value" not in repr(config.token)
    assert "secret-value" not in str(config)


def test_runtime_owns_shared_local_transfer_admission_and_drain_registry(
    tmp_path: Path,
) -> None:
    runtime = ClientRuntime(_configuration())
    first = cast(
        dispatcher_module.ClientToolDispatcher,
        runtime._default_dispatcher(tmp_path, True, []),
    )
    second = cast(
        dispatcher_module.ClientToolDispatcher,
        runtime._default_dispatcher(tmp_path, True, []),
    )

    assert first._files._transfers._transfer_admission is runtime._local_transfer_admission
    assert second._files._transfers._transfer_admission is runtime._local_transfer_admission
    assert first._files._transfers._transfer_drains is runtime._local_transfer_drains
    assert second._files._transfers._transfer_drains is runtime._local_transfer_drains


def test_runtime_shutdown_waits_for_local_transfer_drains() -> None:
    async def exercise() -> None:
        runtime = ClientRuntime(_configuration())
        release = asyncio.Event()
        lease = runtime._local_transfer_admission.try_acquire()
        assert lease is not None

        async def blocked() -> None:
            await release.wait()

        blocked_task = asyncio.create_task(blocked())
        runtime._local_transfer_drains.adopt(
            lease, (blocked_task,), owner=object()
        )

        async def stop_without_connecting() -> CloseDisposition:
            release.set()
            return CloseDisposition.SHUTDOWN

        runtime._run_connection_attempt = stop_without_connecting  # type: ignore[method-assign]
        assert await runtime.run() == 0
        assert runtime._local_transfer_admission.active_count == 0
        assert runtime._local_transfer_drains.pending_count == 0

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "server_url,token",
    [
        ("http://host/api", "openoctopus_dev_secret-value"),
        ("https://user@host", "openoctopus_dev_secret-value"),
        ("ftp://host", "openoctopus_dev_secret-value"),
        ("https://openoctopus.example", "wrong-prefix"),
        ("https://openoctopus.example", "openoctopus_dev_"),
    ],
)
def test_configuration_from_startup_rejects_invalid_values(
    server_url: str, token: str
) -> None:
    with pytest.raises(ConfigurationError):
        configuration_from_startup(server_url, token)


def test_protocol_uses_active_py7_shapes_and_uuidv7_hello() -> None:
    hello = Hello.new(
        client_version="0.0.1",
        operating_system="linux",
        shells=_TEST_SHELLS,
    )
    payload = json.loads(encode_frame(hello))

    assert hello.id.version == 7
    assert payload == {
        "caps": {
            "file_transfer": ["send", "receive"],
            "http_relay": True,
            "shared_tools": True,
            "web_fetch": True,
        },
        "client_version": "0.0.1",
        "id": str(hello.id),
        "os": "linux",
        "shells": {"available": ["bash", "sh"], "default": "bash"},
        "type": "hello",
        "version": "3",
    }

    acknowledgement = decode_server_frame(
        json.dumps(
            {
                "type": "hello_ack",
                "id": str(hello.id),
                "device_name": "alice-laptop",
                "config_revision": 1,
                "config": {
                    "workspace_path": "~/openoctopus/workspace",
                    "restrict_to_workspace": True,
                    "ssrf_denylist": ["127.0.0.0/8"],
                    "shell_timeout_max": 600,
                    "env_allowlist": ["PATH", "HOME"],
                },
                "mcp_catalog": _EMPTY_MCP_CATALOG_JSON,
            }
        )
    )
    assert isinstance(acknowledgement, HelloAck)
    assert acknowledgement.id == hello.id
    assert acknowledgement.config.workspace_path == "~/openoctopus/workspace"


def test_protocol_rejects_unknown_and_malformed_server_frames() -> None:
    with pytest.raises(ProtocolError):
        decode_server_frame('{"type":"config_update","unexpected":true}')
    with pytest.raises(ProtocolError):
        decode_server_frame("not-json")
    with pytest.raises(ProtocolError):
        decode_server_frame(
            json.dumps(
                {
                    "type": "tool_call",
                    "id": str(UUID("0190d5a7-0000-7000-8000-000000000002")),
                    "name": "read_file",
                    "args": {"path": "notes.txt"},
                    "max_result_bytes": 1.0,
                }
            )
        )


def test_protocol_requires_uuidv7_ids_and_result_credit() -> None:
    call_id = UUID("0190d5a7-0000-7000-8000-000000000002")
    call = ToolCall(id=call_id, name="read_file", args={"path": "notes.txt"}, max_result_bytes=128)
    assert call.max_result_bytes == 128

    with pytest.raises(ValueError, match="UUID v7"):
        ToolCall(
            id=UUID("00000000-0000-4000-8000-000000000001"),
            name="read_file",
            args={},
            max_result_bytes=128,
        )
    with pytest.raises(ValueError):
        ToolCall(id=call_id, name="read_file", args={}, max_result_bytes=0)
    update = ConfigUpdate(
        id=call_id,
        device_name="alice-laptop",
        config_revision=1,
        config=_device_config(workspace_path="/tmp", restrict_to_workspace=True, ssrf_denylist=[]),
        mcp_catalog=_EMPTY_MCP_CATALOG,
    )
    assert update.id == call_id
    with pytest.raises(ProtocolError):
        decode_server_frame(
            '{"type":"config_update","device_name":"alice","config":'
            '{"workspace_path":"/tmp","restrict_to_workspace":true,"ssrf_denylist":[]}}'
        )
    with pytest.raises(ValueError):
        ToolResult(
            id=call_id,
            content=cast(Any, [{"type": "tool_use", "id": "untrusted"}]),
            is_error=False,
        )
    with pytest.raises(ValueError):
        ToolResult(id=call_id, content="error without code", is_error=True)
    with pytest.raises(ValueError):
        ToolResult(id=call_id, content="success with code", is_error=False, code="unexpected")


def test_protocol_rejects_nul_config_and_invalid_transfer_purpose_fields() -> None:
    call_id = UUID("0190d5a7-0000-7000-8000-000000000002")
    with pytest.raises(ValueError, match="NUL"):
        _device_config(
            workspace_path="/tmp/work\x00space",
            restrict_to_workspace=True,
            ssrf_denylist=[],
        )
    with pytest.raises(ValueError, match="blank"):
        _device_config(workspace_path="   ", restrict_to_workspace=True, ssrf_denylist=[])
    with pytest.raises(ValueError, match="blank"):
        _device_config(workspace_path="/tmp", restrict_to_workspace=True, ssrf_denylist=[" \t"])
    ticket_token = "ticket_0123456789abcdef_ABCDEF0123456789"
    with pytest.raises(ValueError):
        TransferTicket(
            id=call_id,
            direction="client_to_server",
            purpose="workspace_upload",
            ticket=ticket_token,
            src_path="source",
        )
    with pytest.raises(ValueError):
        TransferTicket(
            id=call_id,
            direction="client_to_server",
            purpose="file_transfer",
            ticket=ticket_token,
            src_path="source",
        )
    with pytest.raises(ValueError):
        TransferTicket(
            id=call_id,
            direction="client_to_server",
            purpose="http_relay",
            ticket=ticket_token,
            src_path="\x00source",
        )
    with pytest.raises(ValueError):
        TransferTicket(
            id=call_id,
            direction="server_to_client",
            purpose="workspace_upload",
            ticket=ticket_token,
            dst_path="  ",
        )
    with pytest.raises(ValueError):
        TransferTicket(
            id=call_id,
            direction="server_to_client",
            purpose="file_transfer",
            ticket="short",
            src_path="source",
            dst_path="destination",
            total_bytes=0,
        )
    with pytest.raises(ValueError):
        TransferTicket(
            id=call_id,
            direction="server_to_client",
            purpose="workspace_upload",
            ticket=ticket_token,
            dst_path="destination",
            if_match="etag-1",
            if_none_match=True,
        )


def test_protocol_applies_peer_field_size_limits() -> None:
    call_id = UUID("0190d5a7-0000-7000-8000-000000000002")
    _hello_with_id(call_id, "v" * 64, "linux")
    with pytest.raises(ValueError):
        _hello_with_id(call_id, "v" * 65, "linux")

    ErrorFrame(id=call_id, code="bad", message="m" * 4096)
    with pytest.raises(ValueError):
        ErrorFrame(id=call_id, code="bad", message="m" * 4097)


def test_reconnect_policy_and_backoff_are_bounded_and_deterministic() -> None:
    for status in (401, 403):
        assert reconnect_disposition(http_status=status) == ReconnectDisposition.PERMANENT_AUTH
    for status in (400, 404, 405, 410, 426):
        assert reconnect_disposition(http_status=status) == ReconnectDisposition.PERMANENT_CONFIG
    for status in (408, 429, 500, 502, 520, 530):
        assert reconnect_disposition(http_status=status) == ReconnectDisposition.RETRY
    assert reconnect_disposition(close_code=4401) == ReconnectDisposition.PERMANENT_AUTH
    assert reconnect_disposition(close_code=4000) == ReconnectDisposition.PERMANENT_REPLACED
    assert reconnect_disposition(close_code=4409) == ReconnectDisposition.PERMANENT_CONFIG
    for close_code in (1000, 1001, 1002, 1005, 1006, 1011, 1012, 1013, 1014, 4408):
        assert reconnect_disposition(close_code=close_code) == ReconnectDisposition.RETRY
    assert reconnect_disposition() == ReconnectDisposition.RETRY
    assert reconnect_delay(0, random_value=0.5) == 1.0
    assert reconnect_delay(4, random_value=1.0) == pytest.approx(19.2)
    assert reconnect_delay(12, random_value=0.0) == pytest.approx(24.0)
    assert reconnect_delay(12, retry_after=90.0, random_value=0.0) == 30.0


def test_reconnect_helpers_handle_websocket_close_and_retry_after() -> None:
    class Response:
        status_code = 429
        headers = {"Retry-After": "12"}

    class UpgradeError(Exception):
        response = Response()

    class ClosedError(Exception):
        code = 4409

    class AbnormalClosedError(Exception):
        code = 1006

    assert reconnect_disposition_from_exception(UpgradeError()) == ReconnectDisposition.RETRY
    assert retry_after_from_exception(UpgradeError()) == 12.0
    assert (
        reconnect_disposition_from_exception(ClosedError()) == ReconnectDisposition.PERMANENT_CONFIG
    )
    assert reconnect_disposition_from_exception(AbnormalClosedError()) == (
        ReconnectDisposition.RETRY
    )
    assert reconnect_disposition_from_exception(OSError("network down")) == (
        ReconnectDisposition.RETRY
    )
    assert reconnect_disposition_from_exception(ProtocolError("bad frame")) == (
        ReconnectDisposition.PERMANENT_CONFIG
    )
    assert reconnect_disposition_from_exception(ValueError("client bug")) == (
        ReconnectDisposition.PERMANENT_CONFIG
    )
    for exc in (
        _RetryableProtocolError("Timed out waiting for hello acknowledgement"),
        TimeoutError("timed out"),
        EOFError("eof"),
    ):
        assert reconnect_disposition_from_exception(exc) == ReconnectDisposition.RETRY

    class SocketError(Exception):
        pass

    from websockets.exceptions import WebSocketException

    class HandshakeFailure(WebSocketException):
        pass

    assert reconnect_disposition_from_exception(HandshakeFailure("bad handshake")) == (
        ReconnectDisposition.RETRY
    )
    assert reconnect_disposition_from_exception(SocketError()) == (
        ReconnectDisposition.PERMANENT_CONFIG
    )


def test_replaced_client_exits_without_reporting_a_configuration_error(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class ReplacedError(Exception):
        code = 4000

    async def exercise() -> int:
        runtime = ClientRuntime(_configuration())

        async def fail() -> CloseDisposition:
            raise ReplacedError

        monkeypatch.setattr(runtime, "_run_connection_attempt", fail)
        return await runtime.run()

    assert asyncio.run(exercise()) == 1
    assert "replaced by a newer device connection" in caplog.text
    assert "URL or protocol configuration" not in caplog.text


def test_startup_unreachable_retries_until_the_user_stops(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def exercise() -> tuple[int, int, list[str]]:
        runtime = ClientRuntime(_configuration())
        attempts = 0
        states: list[str] = []

        async def fail() -> CloseDisposition:
            nonlocal attempts
            attempts += 1
            if attempts == 2:
                runtime.request_shutdown()
            raise OSError("network unavailable")

        monkeypatch.setattr(runtime, "_run_connection_attempt", fail)
        monkeypatch.setattr(connection_module, "reconnect_delay", lambda *a, **k: 0.001)
        runtime._status_sink = lambda event: states.append(event.state.value)
        return await asyncio.wait_for(runtime.run(), timeout=2), attempts, states

    result, attempts, states = asyncio.run(exercise())

    # The first failure is not a startup failure any more: the core keeps
    # retrying with bounded backoff until the user stops it.
    assert result == 0
    assert attempts == 2
    assert "initial device connection" in caplog.text
    assert states == ["connecting", "reconnecting", "connecting", "stopped"]


def test_permanent_replacement_arms_watchdog_for_stuck_exec_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("openoctopus_client.connection._SHUTDOWN_WATCHDOG_SECONDS", 0.05)

    class ReplacedError(Exception):
        code = 4000

    class StuckExecManager:
        async def shutdown(self) -> None:
            await asyncio.Event().wait()

    async def exercise() -> list[int]:
        forced: list[int] = []
        forced_event = threading.Event()

        def hard_exit(code: int) -> None:
            forced.append(code)
            forced_event.set()

        runtime = ClientRuntime(
            _configuration(),
            exec_session_manager=cast(Any, StuckExecManager()),
            hard_exit=hard_exit,
        )

        async def fail() -> CloseDisposition:
            raise ReplacedError

        monkeypatch.setattr(runtime, "_run_connection_attempt", fail)
        assert await runtime.run() == 1
        assert await asyncio.to_thread(forced_event.wait, 1)
        runtime._cancel_shutdown_watchdog()
        return forced

    assert asyncio.run(exercise()) == [1]


def test_runtime_closes_and_rejects_a_malformed_handshake_frame() -> None:
    async def exercise() -> tuple[list[tuple[int, str]], list[str]]:
        hello_id = UUID("0190d5a7-0000-7000-8000-000000000001")
        socket = _RecordingSocket(['{"type":"not-a-server-frame"}'])
        runtime = ClientRuntime(
            _configuration(),
            hello_factory=lambda: _hello_with_id(hello_id, "0.0.1", "linux"),
        )

        with pytest.raises(ProtocolError):
            await runtime.run_connection(socket)
        return socket.closed, socket.sent

    closed, sent = asyncio.run(exercise())
    assert closed == [(1002, "protocol_error")]
    assert json.loads(sent[-1])["type"] == "error"


def test_runtime_retries_a_malformed_frame_after_handshake() -> None:
    async def exercise() -> tuple[CloseDisposition, list[tuple[int, str]]]:
        hello_id = UUID("0190d5a7-0000-7000-8000-000000000001")
        socket = _RecordingSocket(
            [
                *_handshake_frames(
                    hello_id,
                    _device_config(
                        workspace_path="~/openoctopus/workspace",
                        restrict_to_workspace=True,
                        ssrf_denylist=[],
                    ),
                    device_name="laptop",
                ),
                '{"type":"not-a-server-frame"}',
            ]
        )
        runtime = ClientRuntime(
            _configuration(),
            hello_factory=lambda: _hello_with_id(hello_id, "0.0.1", "linux"),
        )

        disposition = await runtime.run_connection(socket)
        return disposition, socket.closed

    disposition, closed = asyncio.run(exercise())
    assert disposition is CloseDisposition.RETRY
    assert closed == [(1002, "protocol_error")]


class _RecordingSocket:
    def __init__(self, received: list[str | None]) -> None:
        self._received = iter(received)
        self.sent: list[str] = []
        self.closed: list[tuple[int, str]] = []
        self._config_applied_gate = _ConfigAppliedGate()

    async def send(self, payload: str | bytes) -> None:
        assert isinstance(payload, str)
        self.sent.append(payload)
        await self._config_applied_gate.observe_send(payload)

    async def recv(self) -> str | None:
        await asyncio.sleep(0)
        value = next(self._received)
        await self._config_applied_gate.before_recv(value)
        if value is None:
            await asyncio.sleep(0.05)
        return value

    async def close(self, code: int, reason: str) -> None:
        self.closed.append((code, reason))


def test_runtime_becomes_ready_only_after_matching_config_applied_ack(tmp_path: Path) -> None:
    async def exercise() -> tuple[ClientRuntime, _RecordingSocket, CloseDisposition]:
        hello_id = UUID("0190d5a7-0000-7000-8000-000000000001")
        socket = _RecordingSocket(
            [
                _hello_ack_json(
                    hello_id,
                    _device_config(
                        workspace_path=str(tmp_path),
                        restrict_to_workspace=True,
                        ssrf_denylist=[],
                    ),
                    revision=7,
                ),
                _config_applied_ack_json(hello_id, revision=7),
                None,
            ]
        )
        runtime = ClientRuntime(
            _configuration(),
            hello_factory=lambda: _hello_with_id(hello_id, "0.0.1", "linux"),
        )
        disposition = await runtime.run_connection(socket)
        return runtime, socket, disposition

    runtime, socket, disposition = asyncio.run(exercise())

    sent = [json.loads(frame) for frame in socket.sent]
    assert [frame["type"] for frame in sent] == ["hello", "config_applied", "register_mcp"]
    assert sent[1] == {
        "type": "config_applied",
        "id": "0190d5a7-0000-7000-8000-000000000001",
        "config_revision": 7,
    }
    assert runtime._ever_ready is True
    assert disposition is CloseDisposition.RETRY


def test_connection_retains_slow_transfer_shutdown_across_reconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(connection_module, "_SHUTDOWN_GRACE_SECONDS", 0.01)

    async def exercise() -> None:
        hello_id = UUID("0190d5a7-0000-7000-8000-000000000001")
        release = asyncio.Event()
        cancelled = False
        captured: dict[str, object] = {}

        class SlowTransferManager:
            def __init__(self, *args: object, **kwargs: object) -> None:
                del args
                captured.update(kwargs)
                self.failed: asyncio.Future[None] = (
                    asyncio.get_running_loop().create_future()
                )

            async def shutdown(self, *, code: str = "peer_disconnected") -> None:
                nonlocal cancelled
                del code
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelled = True
                    raise

        monkeypatch.setattr(connection_module, "TransferManager", SlowTransferManager)
        socket = _RecordingSocket(
            [
                *_handshake_frames(
                    hello_id,
                    _device_config(
                        workspace_path=str(tmp_path),
                        restrict_to_workspace=True,
                        ssrf_denylist=[],
                    ),
                ),
                None,
            ]
        )
        runtime = ClientRuntime(
            _configuration(),
            hello_factory=lambda: _hello_with_id(hello_id, "0.0.1", "linux"),
        )

        assert await runtime.run_connection(socket) is CloseDisposition.RETRY
        assert captured["admission"] is runtime._local_transfer_admission
        assert captured["drain_registry"] is runtime._local_transfer_drains
        assert runtime._local_transfer_drains.pending_count == 1
        assert cancelled is False

        release.set()
        assert await runtime._local_transfer_drains.wait(timeout_seconds=1)
        assert runtime._local_transfer_drains.pending_count == 0
        assert cancelled is False

    asyncio.run(exercise())


def test_shutdown_cancels_watchdog_after_retained_transfer_drain_quiesces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(connection_module, "_SHUTDOWN_GRACE_SECONDS", 0.1)
    monkeypatch.setattr(connection_module, "_SHUTDOWN_WATCHDOG_SECONDS", 0.5)

    async def exercise() -> None:
        hello_id = UUID("0190d5a7-0000-7000-8000-000000000001")
        release = asyncio.Event()
        forced: list[int] = []

        class SlowTransferManager:
            def __init__(self, *args: object, **kwargs: object) -> None:
                del args, kwargs
                self.failed: asyncio.Future[None] = (
                    asyncio.get_running_loop().create_future()
                )

            async def shutdown(self, *, code: str = "peer_disconnected") -> None:
                del code
                await release.wait()

        class ShutdownSocket(_RecordingSocket):
            async def recv(self) -> str | None:
                try:
                    value = next(self._received)
                except StopIteration:
                    await asyncio.Event().wait()
                    raise AssertionError("unreachable")
                await self._config_applied_gate.before_recv(value)
                return value

        monkeypatch.setattr(connection_module, "TransferManager", SlowTransferManager)
        frames: list[str | None] = [
            *_handshake_frames(
                hello_id,
                _device_config(
                    workspace_path=str(tmp_path),
                    restrict_to_workspace=True,
                    ssrf_denylist=[],
                ),
            )
        ]
        socket = ShutdownSocket(frames)
        runtime = ClientRuntime(
            _configuration(),
            hello_factory=lambda: _hello_with_id(hello_id, "0.0.1", "linux"),
            hard_exit=forced.append,
        )
        try:
            connection = asyncio.create_task(runtime.run_connection(socket))
            while not runtime._ever_ready:
                await asyncio.sleep(0)
            runtime.request_shutdown()
            assert await asyncio.wait_for(connection, timeout=2) is CloseDisposition.SHUTDOWN
            assert runtime._local_transfer_drains.pending_count == 1
            assert runtime._shutdown_cleanup_incomplete is False

            release.set()
            await runtime._shutdown_local_transfer_drains()
            assert runtime._shutdown_cleanup_incomplete is False
            runtime._cancel_shutdown_watchdog()
            assert forced == []
        finally:
            release.set()
            runtime._cancel_shutdown_watchdog()

    asyncio.run(exercise())


def test_runtime_acknowledges_config_update_after_local_activation(tmp_path: Path) -> None:
    async def exercise() -> tuple[ClientRuntime, _RecordingSocket]:
        hello_id = UUID("0190d5a7-0000-7000-8000-000000000001")
        update_id = UUID("0190d5a7-0000-7000-8000-000000000002")
        initial = _device_config(
            workspace_path=str(tmp_path / "initial"),
            restrict_to_workspace=True,
            ssrf_denylist=[],
        )
        updated = _device_config(
            workspace_path=str(tmp_path / "updated"),
            restrict_to_workspace=False,
            ssrf_denylist=["10.0.0.0/8"],
        )

        class AppliedAckSocket(_RecordingSocket):
            def __init__(self, received: list[str | None]) -> None:
                super().__init__(received)
                self._applied_ids: set[str] = set()
                self._applied_changed = asyncio.Condition()

            async def send(self, payload: str | bytes) -> None:
                await super().send(payload)
                assert isinstance(payload, str)
                frame = json.loads(payload)
                if frame["type"] == "config_applied":
                    async with self._applied_changed:
                        self._applied_ids.add(frame["id"])
                        self._applied_changed.notify_all()

            async def recv(self) -> str | None:
                value = next(self._received)
                if value is not None:
                    candidate = json.loads(value)
                    if candidate["type"] == "config_applied_ack":
                        async with self._applied_changed:
                            await self._applied_changed.wait_for(
                                lambda: candidate["id"] in self._applied_ids
                            )
                if value is None:
                    await asyncio.sleep(0.05)
                return value

        socket = AppliedAckSocket(
            [
                _hello_ack_json(hello_id, initial),
                _config_applied_ack_json(hello_id),
                ConfigUpdate(
                    id=update_id,
                    device_name="device",
                    config_revision=2,
                    config=updated,
                    mcp_catalog=_EMPTY_MCP_CATALOG,
                ).model_dump_json(),
                _config_applied_ack_json(update_id, revision=2),
                None,
            ]
        )
        runtime = ClientRuntime(
            _configuration(),
            hello_factory=lambda: _hello_with_id(hello_id, "0.0.1", "linux"),
        )
        assert await runtime.run_connection(socket) is CloseDisposition.RETRY
        return runtime, socket

    runtime, socket = asyncio.run(exercise())

    applied = [
        json.loads(frame) for frame in socket.sent if json.loads(frame)["type"] == "config_applied"
    ]
    assert [(frame["id"], frame["config_revision"]) for frame in applied] == [
        ("0190d5a7-0000-7000-8000-000000000001", 1),
        ("0190d5a7-0000-7000-8000-000000000002", 2),
    ]
    assert runtime._config_revision == 2
    assert runtime._active_config is not None
    assert runtime._active_config.workspace_path == str(tmp_path / "updated")


def test_runtime_validates_promotes_registers_and_dispatches_mcp(tmp_path: Path) -> None:
    class CandidateRuntime:
        def __init__(self, config: McpServerConfig) -> None:
            self.config = config
            self.generation = UUID("0190d5a7-0000-7000-8000-000000000030")
            self.state = McpRuntimeState.AWAITING_ACK
            self.code: str | None = None
            self.permanent_failure = False
            self.source_catalog = SourceMcpServerCatalog(
                name="corp",
                tools=[
                    SourceMcpTool(
                        raw_name="echo",
                        description="Echo",
                        input_schema={"type": "object", "properties": {}},
                    )
                ],
            )
            self.routes: Mapping[UUID, object] = {}
            self.closed = False

        def bind_persisted(
            self, persisted: PersistedMcpServerCatalog
        ) -> Mapping[UUID, object]:
            self.routes = {entry.entry_id: object() for entry in persisted.entries}
            return self.routes

        def mark_ready(self, generation: UUID) -> None:
            assert generation == self.generation
            self.state = McpRuntimeState.READY

        async def invoke(
            self,
            entry_id: UUID,
            arguments: Mapping[str, Any],
            *,
            runtime_generation: UUID,
            request_id: UUID,
            max_result_bytes: int,
        ) -> ToolOutput:
            assert entry_id == expected_entry_id
            assert arguments == {"value": "hello"}
            assert runtime_generation == self.generation
            assert request_id == UUID("0190d5a7-0000-7000-8000-000000000004")
            assert max_result_bytes == 4096
            return ToolOutput("mcp-ok")

        async def close(self) -> None:
            self.closed = True

    async def exercise() -> tuple[list[dict[str, Any]], CloseDisposition, CandidateRuntime]:
        hello_id = UUID("0190d5a7-0000-7000-8000-000000000001")
        validation_id = UUID("0190d5a7-0000-7000-8000-000000000002")
        server_config = StdioMcpServerConfig(
            name="corp",
            transport="stdio",
            command="mcp",
            args=[],
            cwd=None,
            env={},
        )
        candidate_config = _device_config(
            workspace_path=str(tmp_path),
            restrict_to_workspace=True,
            ssrf_denylist=[],
            mcp_servers=[server_config],
        )
        persisted_server = PersistedMcpServerCatalog(
            name="corp",
            entries=[
                PersistedMcpCatalogEntry(
                    entry_id=expected_entry_id,
                    server="corp",
                    surface="tool",
                    raw_name="echo",
                    invocation_identity="echo",
                    final_name="mcp_corp_echo",
                    provider_description="Echo",
                    input_schema={"type": "object", "properties": {}},
                    enabled=True,
                )
            ],
        )
        persisted = PersistedMcpCatalog(
            version=1,
            digest="a" * 64,
            servers=[persisted_server],
        )
        candidate_runtime = CandidateRuntime(server_config)

        async def validator(
            configs: Sequence[McpServerConfig], **_kwargs: object
        ) -> CandidateValidation:
            assert list(configs) == [server_config]
            return CandidateValidation(
                source_catalog=SourceMcpCatalog(
                    version=1,
                    servers=[candidate_runtime.source_catalog],
                ),
                failures=(),
                runtimes={"corp": cast(McpServerRuntime, candidate_runtime)},
            )

        def unexpected_runtime(_config: McpServerConfig) -> McpServerRuntime:
            raise AssertionError("matching candidate must be promoted")

        supervisor = McpSupervisor(
            runtime_factory=unexpected_runtime,
            candidate_validator=cast(
                Callable[..., Awaitable[CandidateValidation]], validator
            ),
        )

        class Socket:
            def __init__(self) -> None:
                self.sent: list[str] = []
                self.received: asyncio.Queue[str | None] = asyncio.Queue()
                self.received.put_nowait(
                    _hello_ack_json(
                        hello_id,
                        _device_config(
                            workspace_path=str(tmp_path),
                            restrict_to_workspace=True,
                            ssrf_denylist=[],
                        ),
                    )
                )
                self.register_count = 0

            async def send(self, payload: str | bytes) -> None:
                assert isinstance(payload, str)
                self.sent.append(payload)
                frame = json.loads(payload)
                if frame["type"] == "config_applied":
                    self.received.put_nowait(
                        ConfigAppliedAck(
                            id=UUID(frame["id"]),
                            config_revision=frame["config_revision"],
                        ).model_dump_json()
                    )
                elif frame["type"] == "register_mcp":
                    self.register_count += 1
                    results: list[Any] = []
                    if frame["servers"]:
                        snapshot = frame["servers"][0]
                        results = [
                            AcceptedMcpRegistration(
                                name="corp",
                                runtime_generation=UUID(snapshot["runtime_generation"]),
                                accepted=True,
                                code=None,
                            )
                        ]
                    self.received.put_nowait(
                        RegisterMcpAck(
                            id=UUID(frame["id"]),
                            config_revision=frame["config_revision"],
                            catalog_digest=frame["catalog_digest"],
                            results=results,
                        ).model_dump_json()
                    )
                    if self.register_count == 1:
                        self.received.put_nowait(
                            ConfigValidate(
                                id=validation_id,
                                base_config_revision=1,
                                candidate_config=candidate_config,
                                validate_servers=["corp"],
                                deadline_ms=300000,
                            ).model_dump_json()
                        )
                    else:
                        self.received.put_nowait(
                            ToolCall(
                                id=UUID("0190d5a7-0000-7000-8000-000000000004"),
                                name="mcp_corp_echo",
                                args={"value": "hello"},
                                max_result_bytes=4096,
                                mcp_route=McpRoute(
                                    entry_id=expected_entry_id,
                                    config_revision=2,
                                    catalog_digest="a" * 64,
                                    runtime_generation=candidate_runtime.generation,
                                ),
                            ).model_dump_json()
                        )
                elif frame["type"] == "config_validate_result":
                    assert frame["ok"] is True
                    self.received.put_nowait(
                        ConfigUpdate(
                            id=validation_id,
                            device_name="device",
                            config_revision=2,
                            config=candidate_config,
                            mcp_catalog=persisted,
                        ).model_dump_json()
                    )
                elif frame["type"] == "tool_result":
                    self.received.put_nowait(None)

            async def recv(self) -> str | None:
                return await self.received.get()

            async def close(self, code: int, reason: str) -> None:
                del code, reason

        socket = Socket()
        runtime = ClientRuntime(
            _configuration(),
            hello_factory=lambda: _hello_with_id(hello_id, "0.0.1", "linux"),
            mcp_supervisor=supervisor,
        )
        disposition = await asyncio.wait_for(runtime.run_connection(socket), timeout=2)
        return [json.loads(frame) for frame in socket.sent], disposition, candidate_runtime

    expected_entry_id = UUID("0190d5a7-0000-7000-8000-000000000003")
    sent, disposition, candidate_runtime = asyncio.run(exercise())
    assert [frame["type"] for frame in sent] == [
        "hello",
        "config_applied",
        "register_mcp",
        "config_validate_result",
        "config_applied",
        "register_mcp",
        "tool_result",
    ]
    assert sent[-1]["content"] == "mcp-ok"
    assert candidate_runtime.state is McpRuntimeState.AWAITING_ACK
    assert not candidate_runtime.closed
    assert disposition is CloseDisposition.RETRY


def test_mcp_call_may_converge_after_its_connection_worker_stops() -> None:
    async def exercise() -> None:
        class Supervisor:
            def __init__(self) -> None:
                self.started = asyncio.Event()
                self.release = asyncio.Event()

            class Lease:
                def __init__(self, supervisor: Supervisor, call: ToolCall) -> None:
                    self.supervisor = supervisor
                    self.call = call

                async def invoke(self) -> ToolOutput:
                    return await self.supervisor.invoke(self.call)

                def release(self) -> None:
                    return None

            def reserve_invocation(self, call: ToolCall) -> Lease:
                return self.Lease(self, call)

            async def invoke(self, call: ToolCall) -> ToolOutput:
                del call
                self.started.set()
                await self.release.wait()
                return ToolOutput("late")

            async def shutdown(self) -> None:
                return None

        supervisor = Supervisor()
        runtime = ClientRuntime(
            _configuration(),
            mcp_supervisor=cast(McpSupervisor, supervisor),
        )
        writer = SerializedWriter()
        worker = _ToolWorker(runtime, writer)
        call = ToolCall(
            id=UUID("0190d5a7-0000-7000-8000-000000000005"),
            name="mcp_corp_echo",
            args={},
            max_result_bytes=4096,
            mcp_route=McpRoute(
                entry_id=UUID("0190d5a7-0000-7000-8000-000000000006"),
                config_revision=1,
                catalog_digest="a" * 64,
                runtime_generation=UUID("0190d5a7-0000-7000-8000-000000000007"),
            ),
        )
        assert worker.enqueue(call, runtime._mcp_dispatcher)
        await supervisor.started.wait()

        assert await worker.stop()
        pending = list(runtime._mcp_invocation_tasks)
        assert len(pending) == 1
        assert not pending[0].done()
        supervisor.release.set()
        await pending[0]
        await runtime._shutdown_mcp()

    asyncio.run(exercise())


def test_tool_worker_releases_a_queued_mcp_generation_lease_on_stop() -> None:
    async def exercise() -> None:
        started = asyncio.Event()

        class BlockingDispatcher:
            async def execute(self, name: str, args: dict[str, Any]) -> ToolOutput:
                del name, args
                started.set()
                await asyncio.Event().wait()
                raise AssertionError("unreachable")

        class Lease:
            def __init__(self) -> None:
                self.release_calls = 0

            async def invoke(self) -> ToolOutput:
                raise AssertionError("queued MCP call must not run")

            def release(self) -> None:
                self.release_calls += 1

        class Supervisor:
            def __init__(self) -> None:
                self.leases: list[Lease] = []

            def reserve_invocation(self, call: ToolCall) -> Lease:
                del call
                lease = Lease()
                self.leases.append(lease)
                return lease

            async def shutdown(self) -> None:
                return None

        supervisor = Supervisor()
        runtime = ClientRuntime(
            _configuration(),
            mcp_supervisor=cast(McpSupervisor, supervisor),
        )
        worker = _ToolWorker(runtime, SerializedWriter())
        regular = ToolCall(
            id=new_uuid7(),
            name="read_file",
            args={"path": "notes.txt"},
            max_result_bytes=4096,
        )
        mcp = ToolCall(
            id=new_uuid7(),
            name="mcp_corp_echo",
            args={},
            max_result_bytes=4096,
            mcp_route=McpRoute(
                entry_id=new_uuid7(),
                config_revision=1,
                catalog_digest="a" * 64,
                runtime_generation=new_uuid7(),
            ),
        )
        assert worker.enqueue(regular, BlockingDispatcher())
        await started.wait()
        assert worker.enqueue(mcp, runtime._mcp_dispatcher)
        assert len(supervisor.leases) == 1
        assert supervisor.leases[0].release_calls == 0

        assert await worker.stop()
        assert supervisor.leases[0].release_calls == 1
        await runtime._shutdown_mcp()

    asyncio.run(exercise())


def test_runtime_handles_repeated_validation_cancellation_without_stale_suppression(
    tmp_path: Path,
) -> None:
    async def exercise() -> tuple[list[dict[str, Any]], CloseDisposition]:
        hello_id = UUID("0190d5a7-0000-7000-8000-000000000041")
        ping_id = UUID("0190d5a7-0000-7000-8000-000000000042")
        server_config = StdioMcpServerConfig(
            name="corp",
            transport="stdio",
            command="mcp",
            args=[],
            cwd=None,
            env={},
        )
        candidate_config = _device_config(
            workspace_path=str(tmp_path),
            restrict_to_workspace=True,
            ssrf_denylist=[],
            mcp_servers=[server_config],
        )
        started = [asyncio.Event() for _index in range(8)]
        cancelled = [asyncio.Event() for _index in range(8)]
        validation_calls = 0

        async def validator(
            _configs: Sequence[McpServerConfig], **_kwargs: object
        ) -> CandidateValidation:
            nonlocal validation_calls
            index = validation_calls
            validation_calls += 1
            started[index].set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled[index].set()
                raise
            raise AssertionError("validation fixture must be cancelled")

        supervisor = McpSupervisor(
            candidate_validator=cast(
                Callable[..., Awaitable[CandidateValidation]], validator
            )
        )

        class Socket:
            def __init__(self) -> None:
                self.sent: list[str] = []
                self.received: asyncio.Queue[str | None | asyncio.Event] = asyncio.Queue()
                self.received.put_nowait(
                    _hello_ack_json(
                        hello_id,
                        _device_config(
                            workspace_path=str(tmp_path),
                            restrict_to_workspace=True,
                            ssrf_denylist=[],
                        ),
                    )
                )
                self.seeded = False

            async def send(self, payload: str | bytes) -> None:
                assert isinstance(payload, str)
                self.sent.append(payload)
                frame = json.loads(payload)
                if frame["type"] == "config_applied":
                    self.received.put_nowait(
                        ConfigAppliedAck(
                            id=UUID(frame["id"]),
                            config_revision=frame["config_revision"],
                        ).model_dump_json()
                    )
                elif frame["type"] == "register_mcp":
                    self.received.put_nowait(
                        RegisterMcpAck(
                            id=UUID(frame["id"]),
                            config_revision=frame["config_revision"],
                            catalog_digest=frame["catalog_digest"],
                            results=[],
                        ).model_dump_json()
                    )
                    if not self.seeded:
                        self.seeded = True
                        for index in range(8):
                            validation_id = UUID(
                                f"0190d5a7-0000-7000-8000-{50 + index:012d}"
                            )
                            self.received.put_nowait(
                                ConfigValidate(
                                    id=validation_id,
                                    base_config_revision=1,
                                    candidate_config=candidate_config,
                                    validate_servers=["corp"],
                                    deadline_ms=300000,
                                ).model_dump_json()
                            )
                            self.received.put_nowait(started[index])
                            self.received.put_nowait(
                                ConfigValidateCancel(id=validation_id).model_dump_json()
                            )
                            self.received.put_nowait(cancelled[index])
                        self.received.put_nowait(Ping(id=ping_id).model_dump_json())
                elif frame["type"] == "pong":
                    self.received.put_nowait(None)

            async def recv(self) -> str | None:
                while True:
                    item = await self.received.get()
                    if isinstance(item, asyncio.Event):
                        await item.wait()
                        continue
                    return item

            async def close(self, code: int, reason: str) -> None:
                del code, reason

        socket = Socket()
        runtime = ClientRuntime(
            _configuration(),
            hello_factory=lambda: _hello_with_id(hello_id, "0.0.1", "linux"),
            mcp_supervisor=supervisor,
        )
        disposition = await asyncio.wait_for(runtime.run_connection(socket), timeout=2)
        await runtime._shutdown_mcp()
        return [json.loads(frame) for frame in socket.sent], disposition

    sent, disposition = asyncio.run(exercise())
    assert sum(frame["type"] == "config_validate_result" for frame in sent) == 0
    assert any(frame["type"] == "pong" for frame in sent)
    assert disposition is CloseDisposition.RETRY


def test_runtime_shutdown_wakes_recv_and_closes_with_1001(tmp_path: Path) -> None:
    async def exercise() -> tuple[CloseDisposition, list[tuple[int, str]]]:
        class BlockingSocket:
            def __init__(self) -> None:
                self.sent: list[str] = []
                self.closed: list[tuple[int, str]] = []
                self.release = asyncio.Event()

            async def send(self, payload: str | bytes) -> None:
                assert isinstance(payload, str)
                self.sent.append(payload)

            async def recv(self) -> str | None:
                await self.release.wait()
                return None

            async def close(self, code: int, reason: str) -> None:
                self.closed.append((code, reason))

        socket = BlockingSocket()
        runtime = ClientRuntime(_configuration())
        task = asyncio.create_task(runtime.run_connection(socket))
        await asyncio.sleep(0.01)
        runtime.request_shutdown()
        result = await asyncio.wait_for(task, timeout=1)
        return result, socket.closed

    disposition, closed = asyncio.run(exercise())
    assert disposition == CloseDisposition.SHUTDOWN
    assert closed == [(1001, "shutdown")]


def test_runtime_shutdown_cancels_a_writer_stuck_sending_hello(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def exercise() -> list[tuple[int, str]]:
        class StuckSocket:
            def __init__(self) -> None:
                self.send_started = asyncio.Event()
                self.closed: list[tuple[int, str]] = []

            async def send(self, payload: str | bytes) -> None:
                del payload
                self.send_started.set()
                await asyncio.Event().wait()

            async def recv(self) -> str | bytes | None:
                await asyncio.Event().wait()
                return None

            async def close(self, code: int, reason: str) -> None:
                self.closed.append((code, reason))

        socket = StuckSocket()
        runtime = ClientRuntime(_configuration(), hard_exit=lambda _code: None)
        task = asyncio.create_task(runtime.run_connection(socket))
        await asyncio.wait_for(socket.send_started.wait(), timeout=1)
        runtime.request_shutdown()
        assert await asyncio.wait_for(task, timeout=0.5) is CloseDisposition.SHUTDOWN
        return socket.closed

    monkeypatch.setattr("openoctopus_client.connection._SHUTDOWN_GRACE_SECONDS", 0.01)
    assert asyncio.run(exercise()) == [(1001, "shutdown")]


def test_remote_eof_cancels_a_writer_stuck_sending_control(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    async def exercise() -> CloseDisposition:
        hello_id = UUID("0190d5a7-0000-7000-8000-000000000001")
        ping_id = UUID("0190d5a7-0000-7000-8000-000000000002")

        class StuckSocket:
            def __init__(self) -> None:
                self.config_applied_sent = asyncio.Event()
                self.control_send_started = asyncio.Event()
                self.received = 0

            async def send(self, payload: str | bytes) -> None:
                assert isinstance(payload, str)
                frame = json.loads(payload)
                if frame["type"] == "hello":
                    return
                if frame["type"] == "config_applied":
                    assert frame["id"] == str(hello_id)
                    assert frame["config_revision"] == 1
                    self.config_applied_sent.set()
                    return
                self.control_send_started.set()
                await asyncio.Event().wait()

            async def recv(self) -> str | None:
                self.received += 1
                if self.received == 1:
                    return json.dumps(
                        {
                            "type": "hello_ack",
                            "id": str(hello_id),
                            "device_name": "device",
                            "config_revision": 1,
                            "config": {
                                "workspace_path": str(tmp_path),
                                "restrict_to_workspace": True,
                                "ssrf_denylist": [],
                                "shell_timeout_max": 600,
                                "env_allowlist": ["PATH", "HOME"],
                            },
                            "mcp_catalog": _EMPTY_MCP_CATALOG_JSON,
                        }
                    )
                if self.received == 2:
                    await self.config_applied_sent.wait()
                    return _config_applied_ack_json(hello_id)
                if self.received == 3:
                    return json.dumps({"type": "ping", "id": str(ping_id)})
                await self.control_send_started.wait()
                return None

            async def close(self, code: int, reason: str) -> None:
                del code, reason

        runtime = ClientRuntime(
            _configuration(),
            hello_factory=lambda: _hello_with_id(hello_id, "0.0.1", "linux"),
        )
        return await runtime.run_connection(StuckSocket())

    monkeypatch.setattr("openoctopus_client.connection._SHUTDOWN_GRACE_SECONDS", 0.01)
    assert asyncio.run(asyncio.wait_for(exercise(), timeout=0.5)) is CloseDisposition.RETRY


def test_dispatcher_failure_still_completes_connection_cleanup(tmp_path: Path) -> None:
    async def exercise() -> None:
        hello_id = UUID("0190d5a7-0000-7000-8000-000000000001")
        call_id = UUID("0190d5a7-0000-7000-8000-000000000002")
        blocked = asyncio.Event()

        class FailingDispatcher:
            async def execute(self, name: str, args: dict[str, object]) -> ToolOutput:
                del name, args
                raise RuntimeError("dispatcher failed")

        class Socket:
            def __init__(self) -> None:
                self.sent: list[str] = []
                self.config_applied_gate = _ConfigAppliedGate()
                self.frames: list[str] = [
                    json.dumps(
                        {
                            "type": "hello_ack",
                            "id": str(hello_id),
                            "device_name": "device",
                            "config_revision": 1,
                            "config": {
                                "workspace_path": str(tmp_path),
                                "restrict_to_workspace": True,
                                "ssrf_denylist": [],
                                "shell_timeout_max": 600,
                                "env_allowlist": ["PATH", "HOME"],
                            },
                            "mcp_catalog": _EMPTY_MCP_CATALOG_JSON,
                        }
                    ),
                    _config_applied_ack_json(hello_id),
                    json.dumps(
                        {
                            "type": "tool_call",
                            "id": str(call_id),
                            "name": "read_file",
                            "args": {"path": "notes.txt"},
                            "max_result_bytes": 128,
                        }
                    ),
                ]

            async def send(self, payload: str | bytes) -> None:
                assert isinstance(payload, str)
                self.sent.append(payload)
                await self.config_applied_gate.observe_send(payload)

            async def recv(self) -> str | None:
                if self.frames:
                    frame = self.frames.pop(0)
                    await self.config_applied_gate.before_recv(frame)
                    return frame
                await blocked.wait()
                return None

            async def close(self, code: int, reason: str) -> None:
                del code, reason

        socket = Socket()
        runtime = ClientRuntime(
            _configuration(),
            hello_factory=lambda: _hello_with_id(hello_id, "0.0.1", "linux"),
            tool_dispatcher_factory=lambda workspace,
            restrict_to_workspace,
            denylist: FailingDispatcher(),
        )
        with pytest.raises(RuntimeError, match="dispatcher failed"):
            await asyncio.wait_for(runtime.run_connection(socket), timeout=1)
        assert runtime._transfer_manager is None

    asyncio.run(exercise())


def test_remote_disconnect_bounds_cleanup_when_http_transfer_blocks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr("openoctopus_client.connection._SHUTDOWN_GRACE_SECONDS", 0.01)
    (tmp_path / "source.txt").write_bytes(b"source contents")

    async def exercise() -> tuple[CloseDisposition, bool]:
        hello_id = UUID("0190d5a7-0000-7000-8000-000000000001")
        slot_id = UUID("0190d5a7-0000-7000-8000-000000000002")
        upload_started = asyncio.Event()

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "PUT":
                upload_started.set()
                await asyncio.Event().wait()
            return httpx.Response(200, json={"ok": True})

        http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            base_url="https://example.test",
        )

        class Socket:
            def __init__(self) -> None:
                self.sent: list[str | bytes] = []
                self.config_applied_gate = _ConfigAppliedGate()
                self.frames: list[str] = [
                    json.dumps(
                        {
                            "type": "hello_ack",
                            "id": str(hello_id),
                            "device_name": "device",
                            "config_revision": 1,
                            "config": {
                                "workspace_path": str(tmp_path),
                                "restrict_to_workspace": True,
                                "ssrf_denylist": [],
                                "shell_timeout_max": 600,
                                "env_allowlist": ["PATH", "HOME"],
                            },
                            "mcp_catalog": _EMPTY_MCP_CATALOG_JSON,
                        }
                    ),
                    _config_applied_ack_json(hello_id),
                    TransferTicket(
                        id=slot_id,
                        direction="client_to_server",
                        purpose="file_transfer",
                        ticket="ticket_0123456789abcdef_ABCDEF0123456789",
                        src_path="source.txt",
                        dst_path="remote.txt",
                    ).model_dump_json(),
                ]

            async def send(self, payload: str | bytes) -> None:
                self.sent.append(payload)
                await self.config_applied_gate.observe_send(payload)

            async def recv(self) -> str | None:
                if self.frames:
                    frame = self.frames.pop(0)
                    await self.config_applied_gate.before_recv(frame)
                    return frame
                await upload_started.wait()
                return None

            async def close(self, code: int, reason: str) -> None:
                del code, reason

        socket = Socket()
        runtime = ClientRuntime(
            _configuration(),
            hello_factory=lambda: _hello_with_id(hello_id, "0.0.1", "linux"),
            http_client=http_client,
        )
        try:
            disposition = await asyncio.wait_for(runtime.run_connection(socket), timeout=0.5)
        finally:
            await http_client.aclose()
        return disposition, upload_started.is_set()

    disposition, upload_started = asyncio.run(exercise())
    assert disposition is CloseDisposition.RETRY
    assert upload_started


async def _writer_order() -> list[str]:
    socket = _RecordingSocket([])
    writer = SerializedWriter()
    task = asyncio.create_task(writer.run(socket))
    writer.enqueue_normal('{"type":"normal"}')
    writer.enqueue_critical('{"type":"critical"}')
    await writer.drain()
    await writer.stop()
    await task
    return socket.sent


def test_writer_is_serialized_prioritized_and_bounded() -> None:
    assert asyncio.run(_writer_order()) == ['{"type":"critical"}', '{"type":"normal"}']

    writer = SerializedWriter()
    for _ in range(16):
        writer.enqueue_critical("{}")
    with pytest.raises(WriterOverflowError):
        writer.enqueue_critical("{}")


async def _writer_send_failure_does_not_leave_drain_waiting() -> None:
    class FailingSocket:
        async def send(self, payload: str | bytes) -> None:
            raise OSError("synthetic disconnect")

    writer = SerializedWriter()
    writer.enqueue_normal("{}")
    task = asyncio.create_task(writer.run(FailingSocket()))
    await asyncio.wait_for(writer.drain(), timeout=1)
    with pytest.raises(OSError, match="synthetic disconnect"):
        await task


def test_writer_send_failure_releases_waiters() -> None:
    asyncio.run(_writer_send_failure_does_not_leave_drain_waiting())


async def _run_fake_lifecycle(workspace: Path) -> tuple[_RecordingSocket, CloseDisposition]:
    hello_id = UUID("0190d5a7-0000-7000-8000-000000000001")
    workspace.mkdir(parents=True)
    (workspace / "notes.txt").write_text("hello\n")
    socket = _RecordingSocket(
        [
            json.dumps(
                {
                    "type": "hello_ack",
                    "id": str(hello_id),
                    "device_name": "alice-laptop",
                    "config_revision": 1,
                    "config": {
                        "workspace_path": str(workspace),
                        "restrict_to_workspace": True,
                        "ssrf_denylist": [],
                        "shell_timeout_max": 600,
                        "env_allowlist": ["PATH", "HOME"],
                    },
                    "mcp_catalog": _EMPTY_MCP_CATALOG_JSON,
                }
            ),
            _config_applied_ack_json(hello_id),
            json.dumps({"type": "ping", "id": str(hello_id)}),
            json.dumps(
                {
                    "type": "tool_call",
                    "id": str(UUID("0190d5a7-0000-7000-8000-000000000002")),
                    "name": "read_file",
                    "args": {"path": "notes.txt"},
                    "max_result_bytes": 16_000,
                }
            ),
            None,
        ]
    )
    config = _configuration()
    runtime = ClientRuntime(
        config,
        hello_factory=lambda: _hello_with_id(hello_id, "0.0.1", "linux"),
    )
    disposition = await runtime.run_connection(socket)
    return socket, disposition


def test_fake_websocket_lifecycle_acks_pings_and_dispatches_tool(tmp_path: Path) -> None:
    socket, disposition = asyncio.run(_run_fake_lifecycle(tmp_path / "workspace"))

    sent = [json.loads(frame) for frame in socket.sent]
    assert sent[0]["type"] == "hello"
    assert {frame["type"] for frame in sent} == {
        "hello",
        "config_applied",
        "register_mcp",
        "pong",
        "tool_result",
    }
    assert next(frame for frame in sent if frame["type"] == "pong")["id"] == sent[0]["id"]
    result = next(frame for frame in sent if frame["type"] == "tool_result")
    assert result["is_error"] is False
    assert result["content"] == "1|hello"
    assert disposition == CloseDisposition.RETRY
    assert (tmp_path / "workspace").is_dir()


def test_runtime_answers_ping_while_receiver_reservation_is_slow(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import openoctopus_client.transfer as transfer_module

    hello_id = UUID("0190d5a7-0000-7000-8000-000000000001")
    slot_id = UUID("0190d5a7-0000-7000-8000-000000000002")
    ping_id = UUID("0190d5a7-0000-7000-8000-000000000003")
    started = threading.Event()
    release = threading.Event()
    original_create_temp = transfer_module._create_temp

    def blocked_create_temp(parent: Path, name: str) -> Path:
        started.set()
        release.wait(timeout=1)
        return original_create_temp(parent, name)

    monkeypatch.setattr(transfer_module, "_create_temp", blocked_create_temp)

    class Socket:
        def __init__(self) -> None:
            self.sent: list[str | bytes] = []
            self.config_applied_gate = _ConfigAppliedGate()
            self.frames: list[str | bytes | None] = [
                json.dumps(
                    {
                        "type": "hello_ack",
                        "id": str(hello_id),
                        "device_name": "device",
                        "config_revision": 1,
                        "config": {
                            "workspace_path": str(tmp_path),
                            "restrict_to_workspace": True,
                            "ssrf_denylist": [],
                            "shell_timeout_max": 600,
                            "env_allowlist": ["PATH", "HOME"],
                        },
                        "mcp_catalog": _EMPTY_MCP_CATALOG_JSON,
                    }
                ),
                _config_applied_ack_json(hello_id),
                TransferTicket(
                    id=slot_id,
                    direction="server_to_client",
                    purpose="file_transfer",
                    ticket="ticket_0123456789abcdef_ABCDEF0123456789",
                    src_path="source.txt",
                    dst_path="result.txt",
                    total_bytes=0,
                ).model_dump_json(),
                Ping(id=ping_id).model_dump_json(),
                None,
            ]

        async def send(self, payload: str | bytes) -> None:
            self.sent.append(payload)
            await self.config_applied_gate.observe_send(payload)
            if isinstance(payload, str) and json.loads(payload).get("type") == "pong":
                release.set()

        async def recv(self) -> str | bytes | None:
            frame = self.frames.pop(0)
            await self.config_applied_gate.before_recv(frame)
            if isinstance(frame, str) and json.loads(frame).get("type") == "ping":
                assert await asyncio.to_thread(started.wait, 1)
            await asyncio.sleep(0)
            return frame

        async def close(self, code: int, reason: str) -> None:
            del code, reason

    async def exercise() -> tuple[list[str | bytes], CloseDisposition]:
        socket = Socket()
        http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _req: httpx.Response(200, content=b"")),
            base_url="https://example.test",
        )
        runtime = ClientRuntime(
            _configuration(),
            hello_factory=lambda: _hello_with_id(hello_id, "0.0.1", "linux"),
            http_client=http_client,
        )
        try:
            disposition = await asyncio.wait_for(runtime.run_connection(socket), timeout=1)
        finally:
            release.set()
            await http_client.aclose()
        return socket.sent, disposition

    sent, disposition = asyncio.run(exercise())
    assert any(
        isinstance(frame, str)
        and json.loads(frame)["type"] == "pong"
        and json.loads(frame)["id"] == str(ping_id)
        for frame in sent
    )
    assert disposition is CloseDisposition.RETRY


def test_runtime_routes_http_transfer_tickets_and_rejects_binary_frames(tmp_path: Path) -> None:
    async def exercise() -> tuple[list[dict[str, Any]], CloseDisposition]:
        hello_id = UUID("0190d5a7-0000-7000-8000-000000000001")
        slot_id = UUID("0190d5a7-0000-7000-8000-000000000002")
        ticket_token = "ticket_0123456789abcdef_ABCDEF0123456789"
        commits: list[dict[str, Any]] = []
        commit_done = asyncio.Event()

        async def handler(request: httpx.Request) -> httpx.Response:
            if (
                request.method == "GET"
                and request.url.path == f"/api/device-transfers/{ticket_token}"
            ):
                return httpx.Response(200, content=b"abc")
            if (
                request.method == "POST"
                and request.url.path == f"/api/device-transfers/{ticket_token}/commit"
            ):
                commits.append(json.loads(request.content.decode("utf-8")))
                commit_done.set()
                return httpx.Response(200, json={"ok": True})
            return httpx.Response(404)

        http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            base_url="https://example.test",
        )

        class Socket:
            def __init__(self) -> None:
                self.sent: list[str | bytes] = []
                self.config_applied_gate = _ConfigAppliedGate()
                self.frames: list[str | bytes | None] = [
                    json.dumps(
                        {
                            "type": "hello_ack",
                            "id": str(hello_id),
                            "device_name": "device",
                            "config_revision": 1,
                            "config": {
                                "workspace_path": str(tmp_path),
                                "restrict_to_workspace": True,
                                "ssrf_denylist": [],
                                "shell_timeout_max": 600,
                                "env_allowlist": ["PATH", "HOME"],
                            },
                            "mcp_catalog": _EMPTY_MCP_CATALOG_JSON,
                        }
                    ),
                    _config_applied_ack_json(hello_id),
                    TransferTicket(
                        id=slot_id,
                        direction="server_to_client",
                        purpose="workspace_upload",
                        ticket=ticket_token,
                        dst_path="result.txt",
                        total_bytes=3,
                        sha256="ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
                    ).model_dump_json(),
                    None,
                ]

            async def send(self, payload: str | bytes) -> None:
                self.sent.append(payload)
                await self.config_applied_gate.observe_send(payload)
                if isinstance(payload, str):
                    frame = json.loads(payload)
                    if frame["type"] == "register_mcp":
                        self.frames.insert(
                            -1,
                            RegisterMcpAck(
                                id=UUID(frame["id"]),
                                config_revision=frame["config_revision"],
                                catalog_digest=frame["catalog_digest"],
                                results=[],
                            ).model_dump_json(),
                        )

            async def recv(self) -> str | bytes | None:
                await asyncio.sleep(0)
                frame = self.frames.pop(0)
                await self.config_applied_gate.before_recv(frame)
                if frame is None:
                    await asyncio.wait_for(commit_done.wait(), timeout=5)
                return frame

            async def close(self, code: int, reason: str) -> None:
                return None

        socket = Socket()
        runtime = ClientRuntime(
            _configuration(),
            hello_factory=lambda: _hello_with_id(hello_id, "0.0.1", "linux"),
            http_client=http_client,
        )
        try:
            disposition = await runtime.run_connection(socket)
        finally:
            await http_client.aclose()
        return commits, disposition

    commits, disposition = asyncio.run(exercise())
    result_path = tmp_path / "result.txt"
    assert result_path.is_file()
    assert result_path.read_bytes() == b"abc"
    assert len(commits) == 1
    assert commits[0]["bytes_transferred"] == 3
    assert commits[0]["created"] is True
    assert isinstance(commits[0]["etag"], str) and commits[0]["etag"]
    assert disposition == CloseDisposition.RETRY


def test_runtime_rejects_tool_output_that_exceeds_result_credit(tmp_path: Path) -> None:
    runtime = ClientRuntime(_configuration())
    asyncio.run(
        runtime._install_config(
            "device",
            _device_config(
                workspace_path=str(tmp_path),
                restrict_to_workspace=True,
                ssrf_denylist=[],
            ),
        )
    )
    (tmp_path / "large.txt").write_text("x" * 1_000)
    call = ToolCall(
        id=UUID("0190d5a7-0000-7000-8000-000000000002"),
        name="read_file",
        args={"path": "large.txt"},
        max_result_bytes=220,
    )
    result = asyncio.run(runtime._run_tool(call))
    assert result.code == "tool_result_too_large"


def test_tool_worker_keeps_control_frames_live_and_captures_config_snapshot(tmp_path: Path) -> None:
    async def exercise() -> None:
        hello_id = UUID("0190d5a7-0000-7000-8000-000000000001")
        call_id = UUID("0190d5a7-0000-7000-8000-000000000002")
        ping_id = UUID("0190d5a7-0000-7000-8000-000000000003")
        update_id = UUID("0190d5a7-0000-7000-8000-000000000004")
        started = asyncio.Event()
        release = asyncio.Event()
        closed = asyncio.Event()

        class BlockingDispatcher:
            def __init__(self, label: str) -> None:
                self._label = label

            async def execute(self, name: str, args: dict[str, object]) -> ToolOutput:
                started.set()
                await release.wait()
                return ToolOutput(content=self._label)

        class Socket:
            def __init__(self) -> None:
                self.sent: list[str] = []
                self.config_applied_gate = _ConfigAppliedGate()
                self._frames = iter(
                    [
                        json.dumps(
                            {
                                "type": "hello_ack",
                                "id": str(hello_id),
                                "device_name": "device",
                                "config_revision": 1,
                                "config": {
                                    "workspace_path": str(tmp_path / "old"),
                                    "restrict_to_workspace": True,
                                    "ssrf_denylist": [],
                                    "shell_timeout_max": 600,
                                    "env_allowlist": ["PATH", "HOME"],
                                },
                                "mcp_catalog": _EMPTY_MCP_CATALOG_JSON,
                            }
                        ),
                        _config_applied_ack_json(hello_id),
                        json.dumps(
                            {
                                "type": "tool_call",
                                "id": str(call_id),
                                "name": "read_file",
                                "args": {"path": "notes.txt"},
                                "max_result_bytes": 4_096,
                            }
                        ),
                        json.dumps({"type": "ping", "id": str(ping_id)}),
                        json.dumps(
                            {
                                "type": "config_update",
                                "id": str(update_id),
                                "device_name": "device",
                                "config_revision": 2,
                                "config": {
                                    "workspace_path": str(tmp_path / "new"),
                                    "restrict_to_workspace": True,
                                    "ssrf_denylist": [],
                                    "shell_timeout_max": 600,
                                    "env_allowlist": ["PATH", "HOME"],
                                },
                                "mcp_catalog": _EMPTY_MCP_CATALOG_JSON,
                            }
                        ),
                        _config_applied_ack_json(update_id, revision=2),
                    ]
                )

            async def send(self, payload: str | bytes) -> None:
                assert isinstance(payload, str)
                self.sent.append(payload)
                await self.config_applied_gate.observe_send(payload)

            async def recv(self) -> str | None:
                try:
                    frame = next(self._frames)
                    await self.config_applied_gate.before_recv(frame)
                    return frame
                except StopIteration:
                    await closed.wait()
                    return None

            async def close(self, code: int, reason: str) -> None:
                return None

        socket = Socket()
        runtime = ClientRuntime(
            _configuration(),
            hello_factory=lambda: _hello_with_id(hello_id, "0.0.1", "linux"),
            tool_dispatcher_factory=(
                lambda workspace, restrict_to_workspace, denylist: BlockingDispatcher(
                    workspace.name
                )
            ),
        )
        task = asyncio.create_task(runtime.run_connection(socket))
        await asyncio.wait_for(started.wait(), timeout=1)
        for _ in range(100):
            sent = [json.loads(frame) for frame in socket.sent]
            if any(frame["type"] == "pong" for frame in sent) and (
                runtime._active_config is not None
                and runtime._active_config.workspace_path == str(tmp_path / "new")
            ):
                break
            await asyncio.sleep(0.01)
        assert any(json.loads(frame)["type"] == "pong" for frame in socket.sent)
        assert runtime._active_config is not None
        assert runtime._active_config.workspace_path == str(tmp_path / "new")
        release.set()
        for _ in range(20):
            if any(json.loads(frame)["type"] == "tool_result" for frame in socket.sent):
                break
            await asyncio.sleep(0)
        result = next(
            json.loads(frame) for frame in socket.sent if json.loads(frame)["type"] == "tool_result"
        )
        assert result["content"] == "old"
        closed.set()
        assert await asyncio.wait_for(task, timeout=1) == CloseDisposition.RETRY

    asyncio.run(exercise())


def test_config_update_preparation_does_not_block_ping_or_bind_later_tool_to_old_config(
    tmp_path: Path,
) -> None:
    async def exercise() -> None:
        hello_id = UUID("0190d5a7-0000-7000-8000-000000000001")
        update_id = UUID("0190d5a7-0000-7000-8000-000000000002")
        ping_id = UUID("0190d5a7-0000-7000-8000-000000000003")
        call_id = UUID("0190d5a7-0000-7000-8000-000000000004")
        update_started = threading.Event()
        release_update = threading.Event()
        observed_while_preparing: list[tuple[bool, bool]] = []
        close_socket = asyncio.Event()

        class Dispatcher:
            def __init__(self, label: str) -> None:
                self.label = label

            async def execute(self, name: str, args: dict[str, object]) -> ToolOutput:
                del name, args
                return ToolOutput(self.label)

        def make_dispatcher(
            workspace: Path,
            restrict_to_workspace: bool,
            denylist: list[str],
        ) -> Dispatcher:
            del restrict_to_workspace, denylist
            if workspace.name == "new":
                update_started.set()
                release_update.wait(timeout=2)
            return Dispatcher(workspace.name)

        class Socket:
            def __init__(self) -> None:
                self.sent: list[str] = []
                self.config_applied_gate = _ConfigAppliedGate()
                self.frames = iter(
                    [
                        HelloAck(
                            id=hello_id,
                            device_name="device",
                            config_revision=1,
                            config=_device_config(
                                workspace_path=str(tmp_path / "old"),
                                restrict_to_workspace=True,
                                ssrf_denylist=[],
                            ),
                            mcp_catalog=_EMPTY_MCP_CATALOG,
                        ).model_dump_json(),
                        _config_applied_ack_json(hello_id),
                        ConfigUpdate(
                            id=update_id,
                            device_name="device",
                            config_revision=2,
                            config=_device_config(
                                workspace_path=str(tmp_path / "new"),
                                restrict_to_workspace=True,
                                ssrf_denylist=[],
                            ),
                            mcp_catalog=_EMPTY_MCP_CATALOG,
                        ).model_dump_json(),
                        Ping(id=ping_id).model_dump_json(),
                        ToolCall(
                            id=call_id,
                            name="read_file",
                            args={"path": "notes.txt"},
                            max_result_bytes=4096,
                        ).model_dump_json(),
                        _config_applied_ack_json(update_id, revision=2),
                    ]
                )

            async def send(self, payload: str | bytes) -> None:
                assert isinstance(payload, str)
                self.sent.append(payload)
                await self.config_applied_gate.observe_send(payload)

            async def recv(self) -> str | None:
                try:
                    frame = next(self.frames)
                    await self.config_applied_gate.before_recv(frame)
                    return frame
                except StopIteration:
                    await close_socket.wait()
                    return None

            async def close(self, code: int, reason: str) -> None:
                del code, reason

        (tmp_path / "old").mkdir()
        (tmp_path / "new").mkdir()
        socket = Socket()
        runtime = ClientRuntime(
            _configuration(),
            hello_factory=lambda: _hello_with_id(hello_id, "0.0.1", "linux"),
            tool_dispatcher_factory=make_dispatcher,
        )
        task = asyncio.create_task(runtime.run_connection(socket))

        def observe_and_release() -> None:
            assert update_started.wait(timeout=1)
            time.sleep(0.05)
            frame_types = [json.loads(item)["type"] for item in socket.sent]
            observed_while_preparing.append(("pong" in frame_types, "tool_result" in frame_types))
            release_update.set()

        observer = threading.Thread(target=observe_and_release)
        observer.start()
        try:
            assert await asyncio.to_thread(update_started.wait, 1)
            await asyncio.to_thread(observer.join, 1)
            assert observed_while_preparing == [(True, False)]
            for _ in range(100):
                if any(json.loads(item)["type"] == "tool_result" for item in socket.sent):
                    break
                await asyncio.sleep(0.001)
            result = next(
                json.loads(item)
                for item in socket.sent
                if json.loads(item)["type"] == "tool_result"
            )
            assert result["content"] == "new"
        finally:
            release_update.set()
            close_socket.set()
            assert await asyncio.wait_for(task, timeout=1) == CloseDisposition.RETRY

    asyncio.run(exercise())


def test_concurrent_config_update_is_rejected_and_retryable(tmp_path: Path) -> None:
    async def exercise() -> CloseDisposition:
        hello_id = UUID("0190d5a7-0000-7000-8000-000000000101")
        first_update_id = UUID("0190d5a7-0000-7000-8000-000000000102")
        second_update_id = UUID("0190d5a7-0000-7000-8000-000000000103")
        release_preparation = threading.Event()
        preparation_started = threading.Event()

        class Dispatcher:
            async def execute(self, name: str, args: dict[str, object]) -> ToolOutput:
                del name, args
                return ToolOutput("unused")

        def make_dispatcher(
            workspace: Path,
            restrict_to_workspace: bool,
            denylist: list[str],
        ) -> Dispatcher:
            del restrict_to_workspace, denylist
            if workspace.name != "initial":
                preparation_started.set()
                release_preparation.wait(timeout=2)
            return Dispatcher()

        frames = [
            *_handshake_frames(
                hello_id,
                _device_config(
                    workspace_path=str(tmp_path / "initial"),
                    restrict_to_workspace=True,
                    ssrf_denylist=[],
                ),
            ),
            ConfigUpdate(
                id=first_update_id,
                device_name="device",
                config_revision=2,
                config=_device_config(
                    workspace_path=str(tmp_path / "first"),
                    restrict_to_workspace=True,
                    ssrf_denylist=[],
                ),
                mcp_catalog=_EMPTY_MCP_CATALOG,
            ).model_dump_json(),
            ConfigUpdate(
                id=second_update_id,
                device_name="device",
                config_revision=3,
                config=_device_config(
                    workspace_path=str(tmp_path / "second"),
                    restrict_to_workspace=True,
                    ssrf_denylist=[],
                ),
                mcp_catalog=_EMPTY_MCP_CATALOG,
            ).model_dump_json(),
        ]

        class Socket:
            def __init__(self) -> None:
                self.index = 0
                self.config_applied_gate = _ConfigAppliedGate()

            async def send(self, payload: str | bytes) -> None:
                await self.config_applied_gate.observe_send(payload)

            async def recv(self) -> str:
                if self.index < len(frames):
                    frame = frames[self.index]
                    self.index += 1
                    await self.config_applied_gate.before_recv(frame)
                    return frame
                await asyncio.Future()
                raise AssertionError("unreachable")

            async def close(self, code: int, reason: str) -> None:
                del code, reason

        (tmp_path / "initial").mkdir()
        (tmp_path / "first").mkdir()
        (tmp_path / "second").mkdir()
        runtime = ClientRuntime(
            _configuration(),
            hello_factory=lambda: _hello_with_id(hello_id, "0.0.1", "linux"),
            tool_dispatcher_factory=make_dispatcher,
        )
        connection = asyncio.create_task(runtime.run_connection(Socket()))
        try:
            assert await asyncio.to_thread(preparation_started.wait, 1)
            await asyncio.sleep(0.05)
            release_preparation.set()
            return await asyncio.wait_for(connection, timeout=1)
        finally:
            release_preparation.set()
            if not connection.done():
                connection.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await connection

    assert asyncio.run(exercise()) is CloseDisposition.RETRY


def test_peer_disconnect_waits_for_residual_tool_thread_before_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def exercise() -> None:
        hello_id = UUID("0190d5a7-0000-7000-8000-000000000111")
        call_id = UUID("0190d5a7-0000-7000-8000-000000000112")
        incoming: asyncio.Queue[str | None] = asyncio.Queue()
        blocking_started = threading.Event()
        release_blocking = threading.Event()
        timeout_sent = asyncio.Event()

        def blocking_read(path: Path, limit: int) -> bytes:
            del path, limit
            blocking_started.set()
            release_blocking.wait(timeout=2)
            return b"content\n"

        class Socket:
            def __init__(self) -> None:
                self.config_applied: asyncio.Queue[tuple[str, int]] = asyncio.Queue()

            async def send(self, payload: str | bytes) -> None:
                if isinstance(payload, str):
                    frame = json.loads(payload)
                    if frame.get("type") == "config_applied":
                        await self.config_applied.put((frame["id"], frame["config_revision"]))
                    if frame.get("type") == "tool_result" and frame.get("id") == str(call_id):
                        timeout_sent.set()

            async def recv(self) -> str | None:
                return await incoming.get()

            async def close(self, code: int, reason: str) -> None:
                del code, reason

        monkeypatch.setattr(file_tools_module, "_read_regular", blocking_read)
        # On Windows, allow the thread-pool worker to start before exercising
        # the timeout path; the events below prove the residual thread exists.
        monkeypatch.setattr(dispatcher_module, "_timeout_for", lambda _name: 0.5)
        runtime = ClientRuntime(
            _configuration(),
            hello_factory=lambda: _hello_with_id(hello_id, "0.0.1", "linux"),
        )
        socket = Socket()
        connection = asyncio.create_task(runtime.run_connection(socket))
        await incoming.put(
            HelloAck(
                id=hello_id,
                device_name="device",
                config_revision=1,
                config=_device_config(
                    workspace_path=str(tmp_path),
                    restrict_to_workspace=True,
                    ssrf_denylist=[],
                ),
                mcp_catalog=_EMPTY_MCP_CATALOG,
            ).model_dump_json()
        )
        assert await asyncio.wait_for(socket.config_applied.get(), 1) == (str(hello_id), 1)
        await incoming.put(_config_applied_ack_json(hello_id))
        await incoming.put(
            ToolCall(
                id=call_id,
                name="read_file",
                args={"path": "notes.txt"},
                max_result_bytes=4096,
            ).model_dump_json()
        )
        try:
            assert await asyncio.to_thread(blocking_started.wait, 1)
            await asyncio.wait_for(timeout_sent.wait(), timeout=1)
            await incoming.put(None)
            await asyncio.sleep(0.05)
            assert connection.done() is False

            release_blocking.set()
            assert await asyncio.wait_for(connection, timeout=1) is CloseDisposition.RETRY
        finally:
            release_blocking.set()
            if not connection.done():
                connection.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await connection

    asyncio.run(exercise())


def test_config_ack_wait_keeps_existing_transfers_live(tmp_path: Path) -> None:
    async def exercise() -> None:
        hello_id = UUID("0190d5a7-0000-7000-8000-000000000201")
        update_id = UUID("0190d5a7-0000-7000-8000-000000000202")
        sender_id = UUID("0190d5a7-0000-7000-8000-000000000203")
        receiver_id = UUID("0190d5a7-0000-7000-8000-000000000204")
        incoming: asyncio.Queue[str | None] = asyncio.Queue()

        class Socket:
            def __init__(self) -> None:
                self.sent: list[str] = []
                self.changed = asyncio.Condition()
                self.closed: list[tuple[int, str]] = []

            async def send(self, payload: str | bytes) -> None:
                assert isinstance(payload, str)
                async with self.changed:
                    self.sent.append(payload)
                    self.changed.notify_all()

            async def recv(self) -> str | None:
                return await incoming.get()

            async def close(self, code: int, reason: str) -> None:
                self.closed.append((code, reason))

            async def wait_for(self, frame_type: str, frame_id: UUID) -> dict[str, object]:
                def find() -> dict[str, object] | None:
                    for payload in self.sent:
                        frame = json.loads(payload)
                        if frame["type"] == frame_type and frame.get("id") == str(frame_id):
                            return cast(dict[str, object], frame)
                    return None

                async with self.changed:
                    await asyncio.wait_for(self.changed.wait_for(lambda: find() is not None), 1)
                    frame = find()
                assert frame is not None
                return frame

        old_workspace = tmp_path / "old"
        new_workspace = tmp_path / "new"
        old_workspace.mkdir()
        new_workspace.mkdir()
        (old_workspace / "source.txt").write_bytes(b"")
        empty_digest = hashlib.sha256(b"").hexdigest()
        sender_ticket = "sender_ticket_0123456789abcdef_ABCDEF0123456789"
        receiver_ticket = "receiver_ticket_0123456789abcdef_ABCDEF0123456789"
        sender_started = asyncio.Event()
        receiver_started = asyncio.Event()
        release_http = asyncio.Event()
        receiver_committed = asyncio.Event()

        async def handler(request: httpx.Request) -> httpx.Response:
            if (
                request.method == "PUT"
                and request.url.path == f"/api/device-transfers/{sender_ticket}"
            ):
                sender_started.set()
                await release_http.wait()
                return httpx.Response(
                    200, json={"bytes_transferred": 0, "sha256": empty_digest}
                )
            if (
                request.method == "GET"
                and request.url.path == f"/api/device-transfers/{receiver_ticket}"
            ):
                receiver_started.set()
                await release_http.wait()
                return httpx.Response(200, content=b"")
            if (
                request.method == "POST"
                and request.url.path == f"/api/device-transfers/{receiver_ticket}/commit"
            ):
                receiver_committed.set()
                return httpx.Response(200, json={"ok": True})
            return httpx.Response(200, json={"ok": True})

        http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            base_url="https://example.test",
        )
        socket = Socket()
        runtime = ClientRuntime(
            _configuration(),
            hello_factory=lambda: _hello_with_id(hello_id, "0.0.1", "linux"),
            http_client=http_client,
        )
        connection = asyncio.create_task(runtime.run_connection(socket))

        await incoming.put(
            _hello_ack_json(
                hello_id,
                _device_config(
                    workspace_path=str(old_workspace),
                    restrict_to_workspace=True,
                    ssrf_denylist=[],
                ),
            )
        )
        await socket.wait_for("config_applied", hello_id)
        await incoming.put(_config_applied_ack_json(hello_id))
        await incoming.put(
            TransferTicket(
                id=sender_id,
                direction="client_to_server",
                purpose="file_transfer",
                ticket=sender_ticket,
                src_path="source.txt",
                dst_path="copied.txt",
            ).model_dump_json()
        )
        await asyncio.wait_for(sender_started.wait(), timeout=2)
        await incoming.put(
            TransferTicket(
                id=receiver_id,
                direction="server_to_client",
                purpose="file_transfer",
                ticket=receiver_ticket,
                src_path="source.txt",
                dst_path="received.txt",
                total_bytes=0,
            ).model_dump_json()
        )
        await asyncio.wait_for(receiver_started.wait(), timeout=2)
        await incoming.put(
            ConfigUpdate(
                id=update_id,
                device_name="device",
                config_revision=2,
                config=_device_config(
                    workspace_path=str(new_workspace),
                    restrict_to_workspace=True,
                    ssrf_denylist=[],
                ),
                mcp_catalog=_EMPTY_MCP_CATALOG,
            ).model_dump_json()
        )
        await socket.wait_for("config_applied", update_id)

        release_http.set()
        await asyncio.wait_for(receiver_committed.wait(), timeout=2)
        await incoming.put(_config_applied_ack_json(update_id, revision=2))
        await incoming.put(None)

        try:
            assert await asyncio.wait_for(connection, timeout=1) is CloseDisposition.RETRY
        finally:
            await http_client.aclose()
        assert socket.closed == []
        assert (old_workspace / "received.txt").read_bytes() == b""
        assert not (new_workspace / "received.txt").exists()

    asyncio.run(exercise())


def test_config_update_orders_following_transfer_request_without_blocking_ping(
    tmp_path: Path,
) -> None:
    async def exercise() -> None:
        hello_id = UUID("0190d5a7-0000-7000-8000-000000000011")
        update_id = UUID("0190d5a7-0000-7000-8000-000000000012")
        ping_id = UUID("0190d5a7-0000-7000-8000-000000000013")
        transfer_id = UUID("0190d5a7-0000-7000-8000-000000000014")
        ticket_token = "ticket_order_req_0123456789abcdef_ABCDEF0123456789"
        update_started = threading.Event()
        release_update = threading.Event()
        incoming: asyncio.Queue[str | None] = asyncio.Queue()
        uploads: list[tuple[int, bytes]] = []
        upload_done = asyncio.Event()

        async def handler(request: httpx.Request) -> httpx.Response:
            if (
                request.method == "PUT"
                and request.url.path == f"/api/device-transfers/{ticket_token}"
            ):
                body = await request.aread()
                uploads.append((int(request.headers["X-Transfer-Size"]), body))
                upload_done.set()
                return httpx.Response(
                    200,
                    json={
                        "bytes_transferred": len(body),
                        "sha256": hashlib.sha256(body).hexdigest(),
                    },
                )
            return httpx.Response(200, json={"ok": True})

        http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            base_url="https://example.test",
        )

        class Dispatcher:
            async def execute(self, name: str, args: dict[str, object]) -> ToolOutput:
                del name, args
                return ToolOutput("unused")

        def make_dispatcher(
            workspace: Path,
            restrict_to_workspace: bool,
            denylist: list[str],
        ) -> Dispatcher:
            del restrict_to_workspace, denylist
            if workspace.name == "new":
                update_started.set()
                release_update.wait(timeout=2)
            return Dispatcher()

        class Socket:
            def __init__(self) -> None:
                self.sent: list[str] = []
                self.config_applied: asyncio.Queue[tuple[str, int]] = asyncio.Queue()

            async def send(self, payload: str | bytes) -> None:
                assert isinstance(payload, str)
                self.sent.append(payload)
                frame = json.loads(payload)
                if frame["type"] == "config_applied":
                    await self.config_applied.put((frame["id"], frame["config_revision"]))

            async def recv(self) -> str | None:
                return await incoming.get()

            async def close(self, code: int, reason: str) -> None:
                del code, reason

        old_workspace = tmp_path / "old"
        new_workspace = tmp_path / "new"
        old_workspace.mkdir()
        new_workspace.mkdir()
        (new_workspace / "source.txt").write_text("new source", encoding="utf-8")
        socket = Socket()
        runtime = ClientRuntime(
            _configuration(),
            hello_factory=lambda: _hello_with_id(hello_id, "0.0.1", "linux"),
            tool_dispatcher_factory=make_dispatcher,
            http_client=http_client,
        )
        connection = asyncio.create_task(runtime.run_connection(socket))
        await incoming.put(
            HelloAck(
                id=hello_id,
                device_name="device",
                config_revision=1,
                config=_device_config(
                    workspace_path=str(old_workspace),
                    restrict_to_workspace=True,
                    ssrf_denylist=[],
                ),
                mcp_catalog=_EMPTY_MCP_CATALOG,
            ).model_dump_json()
        )
        assert await asyncio.wait_for(socket.config_applied.get(), 1) == (str(hello_id), 1)
        await incoming.put(_config_applied_ack_json(hello_id))
        await incoming.put(
            ConfigUpdate(
                id=update_id,
                device_name="device",
                config_revision=2,
                config=_device_config(
                    workspace_path=str(new_workspace),
                    restrict_to_workspace=True,
                    ssrf_denylist=[],
                ),
                mcp_catalog=_EMPTY_MCP_CATALOG,
            ).model_dump_json()
        )
        await incoming.put(Ping(id=ping_id).model_dump_json())
        await incoming.put(
            TransferTicket(
                id=transfer_id,
                direction="client_to_server",
                purpose="file_transfer",
                ticket=ticket_token,
                src_path="source.txt",
                dst_path="copied.txt",
            ).model_dump_json()
        )

        try:
            assert await asyncio.to_thread(update_started.wait, 1)
            for _ in range(100):
                if any(json.loads(item)["type"] == "pong" for item in socket.sent):
                    break
                await asyncio.sleep(0.001)
            frame_types = [json.loads(item)["type"] for item in socket.sent]
            assert "pong" in frame_types
            assert uploads == []

            release_update.set()
            assert await asyncio.wait_for(socket.config_applied.get(), 1) == (str(update_id), 2)
            await incoming.put(_config_applied_ack_json(update_id, revision=2))
            await asyncio.wait_for(upload_done.wait(), timeout=2)
            assert uploads == [(len(b"new source"), b"new source")]
        finally:
            release_update.set()
            await incoming.put(None)
            assert await asyncio.wait_for(connection, timeout=1) == CloseDisposition.RETRY
            await http_client.aclose()

    asyncio.run(exercise())


def test_config_update_orders_following_transfer_begin_to_new_workspace(
    tmp_path: Path,
) -> None:
    async def exercise() -> None:
        hello_id = UUID("0190d5a7-0000-7000-8000-000000000021")
        update_id = UUID("0190d5a7-0000-7000-8000-000000000022")
        ping_id = UUID("0190d5a7-0000-7000-8000-000000000023")
        transfer_id = UUID("0190d5a7-0000-7000-8000-000000000024")
        ticket_token = "ticket_order_dl_0123456789abcdef_ABCDEF0123456789"
        update_started = threading.Event()
        release_update = threading.Event()
        incoming: asyncio.Queue[str | None] = asyncio.Queue()
        downloads = 0
        commit_done = asyncio.Event()

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal downloads
            if (
                request.method == "GET"
                and request.url.path == f"/api/device-transfers/{ticket_token}"
            ):
                downloads += 1
                return httpx.Response(200, content=b"")
            if (
                request.method == "POST"
                and request.url.path == f"/api/device-transfers/{ticket_token}/commit"
            ):
                commit_done.set()
                return httpx.Response(200, json={"ok": True})
            return httpx.Response(200, json={"ok": True})

        http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            base_url="https://example.test",
        )

        class Dispatcher:
            async def execute(self, name: str, args: dict[str, object]) -> ToolOutput:
                del name, args
                return ToolOutput("unused")

        def make_dispatcher(
            workspace: Path,
            restrict_to_workspace: bool,
            denylist: list[str],
        ) -> Dispatcher:
            del restrict_to_workspace, denylist
            if workspace.name == "new":
                update_started.set()
                release_update.wait(timeout=2)
            return Dispatcher()

        class Socket:
            def __init__(self) -> None:
                self.sent: list[str] = []
                self.config_applied: asyncio.Queue[tuple[str, int]] = asyncio.Queue()

            async def send(self, payload: str | bytes) -> None:
                assert isinstance(payload, str)
                self.sent.append(payload)
                frame = json.loads(payload)
                if frame["type"] == "config_applied":
                    await self.config_applied.put((frame["id"], frame["config_revision"]))

            async def recv(self) -> str | None:
                return await incoming.get()

            async def close(self, code: int, reason: str) -> None:
                del code, reason

        old_workspace = tmp_path / "old"
        new_workspace = tmp_path / "new"
        old_workspace.mkdir()
        new_workspace.mkdir()
        socket = Socket()
        runtime = ClientRuntime(
            _configuration(),
            hello_factory=lambda: _hello_with_id(hello_id, "0.0.1", "linux"),
            tool_dispatcher_factory=make_dispatcher,
            http_client=http_client,
        )
        connection = asyncio.create_task(runtime.run_connection(socket))
        await incoming.put(
            HelloAck(
                id=hello_id,
                device_name="device",
                config_revision=1,
                config=_device_config(
                    workspace_path=str(old_workspace),
                    restrict_to_workspace=True,
                    ssrf_denylist=[],
                ),
                mcp_catalog=_EMPTY_MCP_CATALOG,
            ).model_dump_json()
        )
        assert await asyncio.wait_for(socket.config_applied.get(), 1) == (str(hello_id), 1)
        await incoming.put(_config_applied_ack_json(hello_id))
        await incoming.put(
            ConfigUpdate(
                id=update_id,
                device_name="device",
                config_revision=2,
                config=_device_config(
                    workspace_path=str(new_workspace),
                    restrict_to_workspace=True,
                    ssrf_denylist=[],
                ),
                mcp_catalog=_EMPTY_MCP_CATALOG,
            ).model_dump_json()
        )
        await incoming.put(Ping(id=ping_id).model_dump_json())
        await incoming.put(
            TransferTicket(
                id=transfer_id,
                direction="server_to_client",
                purpose="file_transfer",
                ticket=ticket_token,
                src_path="source.txt",
                dst_path="received.txt",
                total_bytes=0,
            ).model_dump_json()
        )

        try:
            assert await asyncio.to_thread(update_started.wait, 1)
            for _ in range(100):
                if any(json.loads(item)["type"] == "pong" for item in socket.sent):
                    break
                await asyncio.sleep(0.001)
            frame_types = [json.loads(item)["type"] for item in socket.sent]
            assert "pong" in frame_types
            assert downloads == 0

            release_update.set()
            assert await asyncio.wait_for(socket.config_applied.get(), 1) == (str(update_id), 2)
            await incoming.put(_config_applied_ack_json(update_id, revision=2))
            await asyncio.wait_for(commit_done.wait(), timeout=2)
            assert (new_workspace / "received.txt").read_bytes() == b""
            assert not (old_workspace / "received.txt").exists()
        finally:
            release_update.set()
            await incoming.put(None)
            assert await asyncio.wait_for(connection, timeout=1) == CloseDisposition.RETRY
            await http_client.aclose()

    asyncio.run(exercise())


def test_config_preparation_failure_is_sanitized_and_retryable(tmp_path: Path) -> None:
    async def exercise() -> BaseException:
        hello_id = UUID("0190d5a7-0000-7000-8000-000000000001")

        def reject(workspace: Path, restrict_to_workspace: bool, denylist: list[str]) -> Any:
            del workspace, restrict_to_workspace, denylist
            raise ToolFailure(
                "workspace_permission_denied",
                f"cannot inspect {tmp_path / 'private-secret'}",
            )

        socket = _RecordingSocket(
            [
                HelloAck(
                    id=hello_id,
                    device_name="device",
                    config_revision=1,
                    config=_device_config(
                        workspace_path=str(tmp_path),
                        restrict_to_workspace=True,
                        ssrf_denylist=[],
                    ),
                    mcp_catalog=_EMPTY_MCP_CATALOG,
                ).model_dump_json()
            ]
        )
        runtime = ClientRuntime(
            _configuration(),
            hello_factory=lambda: _hello_with_id(hello_id, "0.0.1", "linux"),
            tool_dispatcher_factory=reject,
        )
        try:
            await runtime.run_connection(socket)
        except BaseException as exc:
            return exc
        raise AssertionError("configuration preparation unexpectedly succeeded")

    failure = asyncio.run(exercise())
    assert reconnect_disposition_from_exception(failure) is ReconnectDisposition.RETRY
    assert "private-secret" not in str(failure)


def test_tool_worker_waits_for_timed_out_thread_before_dequeuing_next_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def exercise() -> None:
        first_started = threading.Event()
        release_first = threading.Event()
        calls = 0
        sent = asyncio.Event()

        def blocking_read(path: Path, limit: int) -> bytes:
            nonlocal calls
            del path, limit
            calls += 1
            if calls == 1:
                first_started.set()
                release_first.wait(timeout=2)
            return b"content\n"

        class Writer:
            def __init__(self) -> None:
                self.frames: list[str] = []

            def enqueue_normal(self, payload: str) -> None:
                self.frames.append(payload)
                sent.set()

        monkeypatch.setattr(file_tools_module, "_read_regular", blocking_read)
        # On Windows, allow the thread-pool worker to start before exercising
        # the timeout path; the events below prove the residual thread exists.
        monkeypatch.setattr(dispatcher_module, "_timeout_for", lambda _name: 0.5)
        dispatcher = dispatcher_module.ClientToolDispatcher(
            tmp_path, restrict_to_workspace=True, ssrf_denylist=[]
        )
        runtime = ClientRuntime(_configuration())
        writer = Writer()
        worker = _ToolWorker(runtime, cast(Any, writer))
        first = ToolCall(
            id=UUID("0190d5a7-0000-7000-8000-000000000002"),
            name="read_file",
            args={"path": "first.txt"},
            max_result_bytes=4096,
        )
        second = ToolCall(
            id=UUID("0190d5a7-0000-7000-8000-000000000003"),
            name="read_file",
            args={"path": "second.txt"},
            max_result_bytes=4096,
        )
        assert worker.enqueue(first, dispatcher)
        assert worker.enqueue(second, dispatcher)
        try:
            assert await asyncio.to_thread(first_started.wait, 1)
            await asyncio.wait_for(sent.wait(), timeout=1)
            assert json.loads(writer.frames[0])["code"] == "tool_exec_timeout"
            await asyncio.sleep(0.05)
            assert calls == 1
            release_first.set()
            for _ in range(100):
                if len(writer.frames) == 2:
                    break
                await asyncio.sleep(0.001)
            assert len(writer.frames) == 2
            assert calls == 2
        finally:
            release_first.set()
            await worker.stop()

    asyncio.run(exercise())


def test_tool_worker_bounds_waiting_calls_and_releases_retained_bytes() -> None:
    async def exercise() -> None:
        started = asyncio.Event()

        class Runtime:
            async def _run_tool(self, call: ToolCall, dispatcher: object) -> ToolResult:
                started.set()
                await asyncio.Event().wait()
                raise AssertionError("unreachable")

        call = ToolCall(
            id=UUID("0190d5a7-0000-7000-8000-000000000002"),
            name="read_file",
            args={"path": "notes.txt"},
            max_result_bytes=1,
        )
        fake_dispatcher: Any = object()
        worker = _ToolWorker(cast(Any, Runtime()), SerializedWriter())
        assert worker.enqueue(call, fake_dispatcher)
        await asyncio.wait_for(started.wait(), timeout=1)
        assert all(worker.enqueue(call, fake_dispatcher) for _ in range(64))
        assert not worker.enqueue(call, fake_dispatcher)
        await worker.stop()
        assert worker._retained_bytes == 0

    asyncio.run(exercise())


def test_shutdown_watchdog_bounds_a_blocking_filesystem_mutation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("openoctopus_client.connection._SHUTDOWN_WATCHDOG_SECONDS", 0.05)

    async def exercise() -> None:
        started = threading.Event()
        released = threading.Event()
        forced = threading.Event()
        forced_codes: list[int] = []

        class BlockingDispatcher:
            async def execute(self, name: str, args: dict[str, Any]) -> ToolOutput:
                del name, args

                def blocked_mutation() -> None:
                    started.set()
                    released.wait()

                await blocking_module._run_mutation(blocked_mutation)
                return ToolOutput("finished")

        def hard_exit(code: int) -> None:
            forced_codes.append(code)
            forced.set()
            released.set()

        runtime = ClientRuntime(_configuration(), hard_exit=hard_exit)
        worker = _ToolWorker(runtime, SerializedWriter())
        call = ToolCall(
            id=UUID("0190d5a7-0000-7000-8000-000000000002"),
            name="write_file",
            args={"path": "notes.txt", "content": "new"},
            max_result_bytes=128,
        )
        assert worker.enqueue(call, BlockingDispatcher())
        assert await asyncio.to_thread(started.wait, 1)

        runtime.request_shutdown()
        began = time.monotonic()
        assert await worker.stop(timeout=0.01) is False
        assert time.monotonic() - began < 0.2
        assert not forced.is_set()

        assert await asyncio.to_thread(forced.wait, 1)
        assert forced_codes == [1]
        await asyncio.wait_for(worker.stop(timeout=0.2), timeout=1)
        runtime._cancel_shutdown_watchdog()

    asyncio.run(exercise())


def test_shutdown_watchdog_bounds_a_blocking_filesystem_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("openoctopus_client.connection._SHUTDOWN_WATCHDOG_SECONDS", 0.05)

    async def exercise() -> None:
        started = threading.Event()
        released = threading.Event()
        forced = threading.Event()
        forced_codes: list[int] = []

        def blocked_read(path: Path, limit: int) -> bytes:
            del path, limit
            started.set()
            released.wait()
            return b"finished\n"

        monkeypatch.setattr(file_tools_module, "_read_regular", blocked_read)
        dispatcher = dispatcher_module.ClientToolDispatcher(
            tmp_path, restrict_to_workspace=True, ssrf_denylist=[]
        )

        def hard_exit(code: int) -> None:
            forced_codes.append(code)
            forced.set()
            released.set()

        runtime = ClientRuntime(_configuration(), hard_exit=hard_exit)
        worker = _ToolWorker(runtime, SerializedWriter())
        call = ToolCall(
            id=UUID("0190d5a7-0000-7000-8000-000000000002"),
            name="read_file",
            args={"path": "notes.txt"},
            max_result_bytes=128,
        )
        assert worker.enqueue(call, dispatcher)
        assert await asyncio.to_thread(started.wait, 1)

        runtime.request_shutdown()
        began = time.monotonic()
        assert await worker.stop(timeout=0.01) is False
        assert time.monotonic() - began < 0.2
        assert not forced.is_set()

        assert await asyncio.to_thread(forced.wait, 1)
        assert forced_codes == [1]
        await asyncio.wait_for(worker.stop(timeout=0.2), timeout=1)
        runtime._cancel_shutdown_watchdog()

    asyncio.run(exercise())


def test_shutdown_watchdog_bounds_blocking_workspace_config_preparation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("openoctopus_client.connection._SHUTDOWN_WATCHDOG_SECONDS", 0.05)

    async def exercise() -> None:
        started = threading.Event()
        released = threading.Event()
        forced = threading.Event()
        forced_codes: list[int] = []
        hello_id = UUID("0190d5a7-0000-7000-8000-000000000001")

        def blocked_workspace(path: str) -> Path:
            del path
            started.set()
            released.wait()
            return Path("/tmp/workspace")

        monkeypatch.setattr("openoctopus_client.connection._prepare_workspace", blocked_workspace)

        def hard_exit(code: int) -> None:
            forced_codes.append(code)
            forced.set()

        socket = _RecordingSocket(
            [
                json.dumps(
                    {
                        "type": "hello_ack",
                        "id": str(hello_id),
                        "device_name": "device",
                        "config_revision": 1,
                        "config": {
                            "workspace_path": "/tmp/workspace",
                            "restrict_to_workspace": True,
                            "ssrf_denylist": [],
                            "shell_timeout_max": 600,
                            "env_allowlist": ["PATH", "HOME"],
                        },
                        "mcp_catalog": _EMPTY_MCP_CATALOG_JSON,
                    }
                ),
                _config_applied_ack_json(hello_id),
            ]
        )
        runtime = ClientRuntime(
            _configuration(),
            hello_factory=lambda: _hello_with_id(hello_id, "0.0.1", "linux"),
            hard_exit=hard_exit,
        )
        connection = asyncio.create_task(runtime.run_connection(socket))
        assert await asyncio.to_thread(started.wait, 1)

        runtime.request_shutdown()
        connection.cancel()
        with pytest.raises(asyncio.CancelledError):
            await connection
        assert runtime._shutdown_cleanup_incomplete is True
        assert await asyncio.to_thread(forced.wait, 1)
        assert forced_codes == [1]
        released.set()
        assert await runtime._wait_for_config_tasks(timeout=1)
        runtime._cancel_shutdown_watchdog()

    asyncio.run(exercise())


def test_incomplete_shutdown_keeps_the_hard_exit_watchdog_armed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("openoctopus_client.connection._SHUTDOWN_WATCHDOG_SECONDS", 1.0)

    async def exercise() -> bool:
        runtime = ClientRuntime(_configuration(), hard_exit=lambda _code: None)
        runtime._shutdown_cleanup_incomplete = True
        runtime.request_shutdown()

        assert await runtime.run() == 0
        armed = runtime._shutdown_watchdog is not None
        runtime._cancel_shutdown_watchdog()
        return armed

    assert asyncio.run(exercise()) is True


def test_runtime_starts_exec_and_mcp_shutdown_concurrently() -> None:
    async def exercise() -> None:
        exec_started = asyncio.Event()
        mcp_started = asyncio.Event()

        class Runtime(ClientRuntime):
            async def _shutdown_exec_sessions(self) -> None:
                exec_started.set()
                await mcp_started.wait()

            async def _shutdown_mcp(self) -> None:
                mcp_started.set()
                await exec_started.wait()

        runtime = Runtime(
            _configuration(),
            hard_exit=lambda _code: None,
        )
        runtime.request_shutdown()
        try:
            assert await asyncio.wait_for(runtime.run(), timeout=0.2) == 0
        finally:
            runtime._cancel_shutdown_watchdog()

    asyncio.run(exercise())


def test_workspace_expands_only_current_user_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)

    workspace = _prepare_workspace("~another-user/workspace")

    assert workspace == Path("~another-user/workspace")
    assert (tmp_path / workspace).is_dir()


def test_retryable_protocol_timeouts_keep_retrying_instead_of_exiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def exercise() -> tuple[int, int]:
        runtime = ClientRuntime(_configuration())
        attempts = 0

        async def fail() -> CloseDisposition:
            nonlocal attempts
            attempts += 1
            if attempts == 2:
                runtime.request_shutdown()
            raise _RetryableProtocolError("Timed out waiting for hello acknowledgement")

        monkeypatch.setattr(runtime, "_run_connection_attempt", fail)
        monkeypatch.setattr(connection_module, "reconnect_delay", lambda *a, **k: 0.001)
        return await asyncio.wait_for(runtime.run(), timeout=2), attempts

    assert asyncio.run(exercise()) == (0, 2)


def test_inbound_idle_watchdog_closes_and_raises_retryable(tmp_path: Path) -> None:
    async def exercise() -> list[tuple[int, str]]:
        hello_id = UUID("0190d5a7-0000-7000-8000-000000000001")

        class IdleSocket:
            def __init__(self, frames: list[str]) -> None:
                self.frames = list(frames)
                self.sent: list[str] = []
                self.closed: list[tuple[int, str]] = []

            async def send(self, payload: str | bytes) -> None:
                assert isinstance(payload, str)
                self.sent.append(payload)

            async def recv(self) -> str | None:
                if self.frames:
                    return self.frames.pop(0)
                await asyncio.Event().wait()
                return None

            async def close(self, code: int, reason: str) -> None:
                self.closed.append((code, reason))

        socket = IdleSocket(
            [
                _hello_ack_json(
                    hello_id,
                    _device_config(
                        workspace_path=str(tmp_path),
                        restrict_to_workspace=True,
                        ssrf_denylist=[],
                    ),
                    revision=1,
                ),
                _config_applied_ack_json(hello_id, revision=1),
            ]
        )
        runtime = ClientRuntime(
            _configuration(),
            hello_factory=lambda: _hello_with_id(hello_id, "0.0.1", "linux"),
            inbound_idle_timeout_seconds=0.05,
        )
        with pytest.raises(_RetryableProtocolError, match="idle"):
            await asyncio.wait_for(runtime.run_connection(socket), timeout=2)
        return socket.closed

    assert asyncio.run(exercise()) == [(1001, "retry")]


def test_inbound_ping_refreshes_idle_watchdog(tmp_path: Path) -> None:
    async def exercise() -> int:
        hello_id = UUID("0190d5a7-0000-7000-8000-000000000001")
        ping_id = UUID("0190d5a7-0000-7000-8000-000000000002")

        class PingSocket:
            def __init__(self) -> None:
                self.frames = [
                    _hello_ack_json(
                        hello_id,
                        _device_config(
                            workspace_path=str(tmp_path),
                            restrict_to_workspace=True,
                            ssrf_denylist=[],
                        ),
                        revision=1,
                    ),
                    _config_applied_ack_json(hello_id, revision=1),
                ]
                self.pings = 0
                self.sent: list[str] = []

            async def send(self, payload: str | bytes) -> None:
                assert isinstance(payload, str)
                self.sent.append(payload)

            async def recv(self) -> str | None:
                if self.frames:
                    return self.frames.pop(0)
                if self.pings < 3:
                    self.pings += 1
                    await asyncio.sleep(0.08)
                    return json.dumps({"type": "ping", "id": str(ping_id)})
                await asyncio.Event().wait()
                return None

            async def close(self, code: int, reason: str) -> None:
                del code, reason

        socket = PingSocket()
        runtime = ClientRuntime(
            _configuration(),
            hello_factory=lambda: _hello_with_id(hello_id, "0.0.1", "linux"),
            inbound_idle_timeout_seconds=0.2,
        )
        with pytest.raises(_RetryableProtocolError, match="idle"):
            await asyncio.wait_for(runtime.run_connection(socket), timeout=2)
        return socket.pings

    assert asyncio.run(exercise()) == 3


def test_connection_failure_diagnostics_redact_device_token() -> None:
    from openoctopus_client.connection import _connection_failure_diagnostics

    class ClosedError(Exception):
        code = 1012
        reason = "restarting with openoctopus_dev_secret-value"

    diagnostics = _connection_failure_diagnostics(
        ClosedError(), "openoctopus_dev_secret-value"
    )
    assert "exc_type=ClosedError" in diagnostics
    assert "close_code=1012" in diagnostics
    assert "openoctopus_dev_secret-value" not in diagnostics
    assert "<redacted>" in diagnostics


def test_reconnect_logs_do_not_leak_device_token(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class ClosedError(Exception):
        code = 1012
        reason = "restarting openoctopus_dev_secret-value"

    async def exercise() -> int:
        runtime = ClientRuntime(_configuration())
        attempts = 0

        async def fail() -> CloseDisposition:
            nonlocal attempts
            attempts += 1
            if attempts == 2:
                runtime.request_shutdown()
            raise ClosedError()

        monkeypatch.setattr(runtime, "_run_connection_attempt", fail)
        monkeypatch.setattr(connection_module, "reconnect_delay", lambda *a, **k: 0.001)
        return await asyncio.wait_for(runtime.run(), timeout=2)

    with caplog.at_level("WARNING"):
        assert asyncio.run(exercise()) == 0
    assert "openoctopus_dev_secret-value" not in caplog.text
    assert "close_code=1012" in caplog.text
